"""
Recent-fills table for /water (/api/fills).

A "fill" is one contiguous inflow episode: dosatron click bursts and/or bypass
flow-cycle records (FFT-detected), merged when the gap between them is under
FILL_MERGE_GAP_S. Per fill we report type (dosatron / bypass / filter / mixed), gallons
in, flowing time, clicks, tank before/after, ppm before/after, purge, and car
count, plus estimated house use (gallons in minus tank gain). Gallons are estimates: clicks x GALLONS_PER_CLICK, bypass flow seconds x
calibrated bypass GPM.
"""

import csv
import io
import time
from datetime import datetime

FILL_MERGE_GAP_S = 600      # inflow episodes closer than this are one fill
CLICK_BURST_GAP_S = 120     # clicks closer than this belong to one burst
CLICK_WINDOW_MARGIN_S = 5   # clicks this close outside a fill window still count
PURGE_MARGIN_S = 60        # a PURGE event this close to a fill counts as in it
SNAP_MAX_AGE_S = 1800       # snapshot must be this near a fill to supply cars/tank
BACKFLUSH_MIN_GAL = 100     # water leaving the tank in ~30 min overnight
BACKFLUSH_END_HOUR = 5      # carbon filter backflushes run between midnight and this
STEP_NOISE_GAL = 20         # changes under this are a single ~12.7 gal sensor step


def _snapshot_rows(start_unix: float, end_unix: float) -> 'list[dict]':
    from monitor.config import SNAPSHOTS_FILE
    from monitor.web_water2 import _tail_covering, _csv_ts
    with open(SNAPSHOTS_FILE, 'r') as f:
        header = f.readline().strip()
    data = _tail_covering(SNAPSHOTS_FILE, start_unix, _csv_ts, min_chunk=262144).decode(errors='replace')
    rows = []
    for r in csv.DictReader(io.StringIO(header + '\n' + data)):
        try:
            r['_ts'] = datetime.fromisoformat(r['timestamp'].strip()).timestamp()
        except Exception:
            continue
        if start_unix <= r['_ts'] <= end_unix:
            rows.append(r)
    rows.sort(key=lambda r: r['_ts'])
    return rows


def _purge_times(start_unix: float, end_unix: float) -> 'list[float]':
    from monitor.web_water2 import _read_events_tail_raw
    out = []
    for line in _read_events_tail_raw(524288).splitlines():
        parts = line.split(',', 2)
        if len(parts) < 2 or parts[1].strip() != 'PURGE':
            continue
        try:
            t = datetime.fromisoformat(parts[0].strip()).timestamp()
        except Exception:
            continue
        if start_unix <= t <= end_unix:
            out.append(t)
    return out


def _episodes(clicks: 'list[float]', bypass: 'list[dict]', windows) -> 'list[dict]':
    """Click bursts + bypass flow records as (start, end, kind, clicks).

    A dosatron burst is stretched to the pressure-HIGH window(s) it falls in, so
    its duration runs from pressure going high to pressure going low (not just
    first click to last click). Bypass episodes keep their FFT flow bounds."""
    eps = []
    # Only clicks inside a fill window are fill water (same rule as the snapshots).
    # Without this, a burst that merely touches a window drags in the idle-noise
    # clicks after a shutoff and bridges separate fills into one row.
    if windows is not None:
        clicks = [t for t in clicks
                  if any(w[0] - CLICK_WINDOW_MARGIN_S <= t <= w[1] + CLICK_WINDOW_MARGIN_S for w in windows)]
    if clicks:
        s = prev = clicks[0]
        n = 1
        for t in clicks[1:]:
            if t - prev > CLICK_BURST_GAP_S:
                eps.append({'start': s, 'end': prev, 'kind': 'dosatron', 'clicks': n})
                s, n = t, 0
            prev = t
            n += 1
        eps.append({'start': s, 'end': prev, 'kind': 'dosatron', 'clicks': n})
        for e in eps:
            wins = [w for w in windows if w[0] <= e['end'] and w[1] >= e['start']]
            e['wins'] = wins
            if wins:
                e['start'] = min(e['start'], min(w[0] for w in wins))
                e['end'] = max(e['end'], max(w[1] for w in wins))
    for r in bypass:
        eps.append({'start': r['start'], 'end': r['end'], 'kind': 'bypass', 'clicks': 0,
                    'gal_s': (r['end'] - r['start']) * r.get('weight', 1.0)})
    eps.sort(key=lambda e: e['start'])
    return eps


def _audio_index(start_unix: float) -> 'tuple[list, list]':
    """([(high_unix, filename)], [(start_unix, filename)]) for pump-cycle and
    bypass-flow recordings that start at/after start_unix (and still exist)."""
    import json
    from monitor.web_water2 import _tail_covering, _jsonl_ts
    from monitor.dosatron import CYCLES_JSONL, FLOW_CYCLES_JSONL, CYCLES_DIR, FLOW_CYCLES_DIR
    from monitor.web_dosatron import _resolve_audio

    def load(path, key, directory):
        out = []
        try:
            for line in _tail_covering(path, start_unix, _jsonl_ts(key), min_chunk=262144).split(b'\n'):
                try:
                    rec = json.loads(line)
                    name = rec.get('audio_file')
                    t = datetime.fromisoformat(rec[key]).timestamp()
                    if name and t >= start_unix - 60 and _resolve_audio(directory, name)[0]:
                        out.append((t, name, rec.get('peak_hz'), rec.get('duration_s') or 0))
                except Exception:
                    pass
        except Exception:
            pass
        return sorted(out, key=lambda x: x[0])

    return (load(CYCLES_JSONL, 'high_ts', CYCLES_DIR),
            load(FLOW_CYCLES_JSONL, 'start_ts', FLOW_CYCLES_DIR))


def _manual_use() -> 'list[tuple[float, float]]':
    """(unix, gallons) of water the owner knows was used but the tank balance
    missed: it came in and went out, so it is added to both gal in and gal out.
    One JSON object per line: {"ts": ..., "gallons": ..., "note": ...}."""
    import json
    from monitor.config import DATA_DIR
    out = []
    try:
        with open(DATA_DIR / 'water_adjustments.jsonl') as f:
            for line in f:
                try:
                    r = json.loads(line)
                    out.append((datetime.fromisoformat(r['ts']).timestamp(), float(r['gallons'])))
                except Exception:
                    pass
    except OSError:
        pass
    return out


def _blip_times(snaps: 'list[dict]') -> 'set[float]':
    """Snapshot times whose reading is suspect: up one sensor step, then back."""
    runs = []       # [gallons, [times]] for each stretch of equal readings
    for r in snaps:
        v = (r.get('tank_gallons') or '').strip()
        if not v:
            continue
        v = float(v)
        if runs and runs[-1][0] == v:
            runs[-1][1].append(r['_ts'])
        else:
            runs.append([v, [r['_ts']]])
    return {t for a, b, c in zip(runs, runs[1:], runs[2:])
            if 0 < b[0] - a[0] < STEP_NOISE_GAL and c[0] <= a[0] for t in b[1]}


def _nearest(rows, ts, before: bool):
    best = None
    for r in rows:
        if before and r['_ts'] <= ts:
            best = r
        elif not before and r['_ts'] >= ts:
            return r
    return best if before else None


def _ppm_at(points, ts, before: bool):
    cand = [p for p in points if (p[0] <= ts if before else p[0] >= ts)]
    if not cand:
        return None
    return (cand[-1] if before else cand[0])[1]


def recent_fills(hours: float = 24.0) -> 'list[dict]':
    """Fills in the last `hours`, newest first."""
    from monitor.web_water2 import _click_times, _bypass_flow_records
    from monitor.dosatron import GALLONS_PER_CLICK
    from monitor.filter_flow import flow_gpm, flow_windows, removed_unix
    from monitor.chlorine import read_ppm_history

    now = time.time()
    start = now - hours * 3600
    gpm = flow_gpm()

    from monitor.dosatron import _fill_pressure_windows
    records = _bypass_flow_records(start, now)
    # Also list pressure cycles that don't count as water (0 gal), so every
    # filter-mode cycle has a row and a recording to listen to.
    removed = removed_unix()
    if removed is not None:
        counted = [(r['start'], r['end']) for r in records]
        records += [{'start': a, 'end': b, 'duration_s': b - a, 'weight': 0.0}
                    for a, b in flow_windows(max(start, removed), now, False)
                    if not any(a < ce and b > cs for cs, ce in counted)]
    eps = _episodes(_click_times(start, now), records,
                    _fill_pressure_windows(start - 3600, now))
    # Dosatron clicks outside any fill window are idle noise (pump not filling), not a fill.
    eps = [e for e in eps if e['kind'] != 'dosatron' or e.get('wins')]
    fills = []
    for e in eps:
        if fills and e['start'] - fills[-1]['end'] < FILL_MERGE_GAP_S:
            f = fills[-1]
            f['end'] = max(f['end'], e['end'])
            f['eps'].append(e)
        else:
            fills.append({'start': e['start'], 'end': e['end'], 'eps': [e]})

    snaps = _snapshot_rows(start - 3600, now)
    purges = _purge_times(start - 600, now)
    ppm_pts = read_ppm_history(start - 3600, now)
    blips = _blip_times(snaps)

    cycle_audio, flow_audio = _audio_index(start - 3600)

    from monitor.config import EVENTS_FILE
    from monitor.fill_rate import _read_csv, _removed_since
    removed_ts = _removed_since(_read_csv(EVENTS_FILE))

    out = []
    for f in fills:
        audio, peaks = [], []   # peaks: (recording seconds, Hz)
        for e in f['eps']:
            if e['kind'] == 'dosatron':
                for ws, _we in e.get('wins', []):
                    hits = [c for c in cycle_audio if abs(c[0] - ws) <= 5]
                    audio += ['/api/dosatron/cycles/' + c[1] for c in hits]
                    peaks += [(c[3], c[2]) for c in hits if c[2]]
            else:
                # Pressure-cycle recording if there is one, else the detector's.
                url = '/api/dosatron/cycles/'
                hits = [c for c in cycle_audio if e['start'] - 15 <= c[0] <= e['end']]
                if not hits:
                    url = '/api/dosatron/flow_cycles/'
                    hits = [c for c in flow_audio if e['start'] - 60 <= c[0] <= e['end']]
                audio += [url + c[1] for c in hits]
                peaks += [(c[3], c[2]) for c in hits if c[2]]
        audio = list(dict.fromkeys(audio))
        clicks = sum(e['clicks'] for e in f['eps'])
        dos_wins = {w for e in f['eps'] if e['kind'] == 'dosatron' for w in e.get('wins', [])}
        dos_s = sum(e - s for s, e in dos_wins)
        byp_s = sum(e['end'] - e['start'] for e in f['eps'] if e['kind'] == 'bypass')
        dos_gal = clicks * GALLONS_PER_CLICK
        byp_gal = sum(e.get('gal_s', e['end'] - e['start']) for e in f['eps']
                      if e['kind'] == 'bypass') / 60.0 * gpm
        kinds = {e['kind'] for e in f['eps']}
        kind = 'mixed' if len(kinds) > 1 else kinds.pop()

        # Audio-detected flow is only 'bypass' if the relay was actually ON;
        # with the dosatron removed and relay OFF it is filter-only water.
        if kind == 'bypass' and removed_ts and f['start'] >= removed_ts:
            snap = _nearest(snaps, f['start'], False) or _nearest(snaps, f['start'], True)
            if not snap or (snap.get('relay_bypass') or '').upper() != 'ON':
                kind = 'filter'

        before = _nearest(snaps, f['start'], True)
        after = _nearest(snaps, f['end'], False)

        def _tank(r):
            try:
                return float(r['tank_gallons']) if r and r.get('tank_gallons') else None
            except Exception:
                return None
        tank_before = _tank(before) if before and f['start'] - before['_ts'] <= SNAP_MAX_AGE_S else None
        tank_after = _tank(after) if after and after['_ts'] - f['end'] <= 2 * SNAP_MAX_AGE_S else None
        tank_guess = None
        if tank_after is None and tank_before is not None:
            tank_guess = round(tank_before + dos_gal + byp_gal)

        # House use during the fill (water balance): gallons in minus tank gain.
        # Needs real sensor readings on both sides; a guessed 'after' says nothing.
        house_gal, flat, suspect = None, False, False
        if tank_before is not None and tank_after is not None:
            gain = tank_after - tank_before
            out_gal = dos_gal + byp_gal - gain
            # A backflush can dip the tank and refill it to where it started.
            levels = [tank_before, tank_after] + [
                v for r in snaps if f['start'] <= r['_ts'] <= f['end']
                for v in [_tank(r)] if v is not None]
            flat = max(levels) - min(levels) < 1
            if flat or (gain > 0 and out_gal < 2 * STEP_NOISE_GAL):
                house_gal = 0       # needle didn't move, or a rise within noise
            else:
                house_gal = round(max(0.0, out_gal), 1)
            suspect = before['_ts'] in blips or after['_ts'] in blips

        # Cars: nearest non-blank vehicle_count to the fill (camera is daytime-only).
        cars = None
        best = None
        for r in snaps:
            v = (r.get('vehicle_count') or '').strip()
            if not v:
                continue
            d = 0 if f['start'] <= r['_ts'] <= f['end'] else min(abs(r['_ts'] - f['start']), abs(r['_ts'] - f['end']))
            if d <= SNAP_MAX_AGE_S and (best is None or d < best):
                best, cars = d, int(float(v))

        ppm_b = _ppm_at(ppm_pts, f['start'], True)
        ppm_a = _ppm_at(ppm_pts, f['end'], False)

        out.append({
            'start_ts': datetime.fromtimestamp(f['start']).isoformat(timespec='seconds'),
            'end_ts': datetime.fromtimestamp(f['end']).isoformat(timespec='seconds'),
            'kind': kind,
            'gallons_in': round(dos_gal + byp_gal, 1),
            'dosatron_gallons': round(dos_gal, 1),
            'bypass_gallons': round(byp_gal, 1),
            'flow_seconds': round(dos_s + byp_s),
            'gpm': round((dos_gal + byp_gal) / ((dos_s + byp_s) / 60.0), 2) if (dos_s + byp_s) >= 10 else None,
            'clicks': clicks,
            'tank_before': None if tank_before is None else round(tank_before),
            'tank_after': None if tank_after is None else round(tank_after),
            'tank_guess': tank_guess,
            'house_gallons': house_gal,
            'tank_flat': flat,
            'tank_suspect': suspect,
            'ppm_before': None if ppm_b is None else round(ppm_b, 1),
            'ppm_after': None if ppm_a is None else round(ppm_a, 1),
            'purge': any(f['start'] - PURGE_MARGIN_S <= p <= f['end'] + PURGE_MARGIN_S for p in purges),
            'cars': cars,
            'audio': audio,
            'peak_hz': max(peaks)[1] if peaks else None,   # from the longest recording
        })
    # Manual corrections go on the fill nearest in time (GPM is left as measured).
    for t, gal in _manual_use():
        if out and t >= start:
            i = min(range(len(fills)), key=lambda k: abs(fills[k]['start'] - t))
            out[i]['gallons_in'] = round(out[i]['gallons_in'] + gal, 1)
            out[i]['house_gallons'] = round((out[i]['house_gallons'] or 0) + gal, 1)
            out[i]['adjusted'] = True
    out.reverse()
    return out


def daily_fills(days: int = 30) -> 'list[dict]':
    """One row per calendar day, newest first, in the same shape as recent_fills.

    Gallons come from the snapshot log while the dosatron was installed, and from
    the counted pressure windows since (same rules as the per-fill rows)."""
    from datetime import timedelta
    from monitor.filter_flow import flow_gpm, flow_windows, weighted_windows, removed_unix
    from monitor.dosatron import _fill_pressure_windows
    from monitor.chlorine import read_ppm_history
    from monitor.config import EVENTS_FILE

    now = time.time()
    first = (datetime.now() - timedelta(days=days - 1)).date()
    start = datetime.combine(first, datetime.min.time()).timestamp()
    removed = removed_unix()
    split = now if removed is None else max(start, min(removed, now))

    out = {}
    def day(t):
        d = datetime.fromtimestamp(t).date()
        return out.setdefault(d, {
            'date': d.isoformat(), 'occupied': False, 'kinds': set(), 'gal': 0.0,
            'dos': 0.0, 'secs': 0.0, 'tanks': [], 'cars': None, 'purge': False,
            'ppm': [], 'audio': [], 'night': [], 'backflush': False})

    def per_day(a, b):
        """Split [a, b] at midnights: (piece start, fraction of the whole)."""
        lo = a
        while lo < b:
            nxt = datetime.combine(datetime.fromtimestamp(lo).date() + timedelta(days=1),
                                   datetime.min.time()).timestamp()
            hi = min(b, nxt)
            yield lo, (hi - lo) / (b - a)
            lo = hi

    for r in _snapshot_rows(start, now):
        d = day(r['_ts'])
        num = lambda k: float(r.get(k) or 0)
        d['occupied'] |= (r.get('occupied') or '').upper() == 'YES'
        if r.get('tank_gallons'):
            d['tanks'].append(num('tank_gallons'))
            if datetime.fromtimestamp(r['_ts']).hour < BACKFLUSH_END_HOUR:
                # Water out over the last two snapshots = tank drop + inflow.
                night = d['night']
                night.append((r['_ts'], num('tank_gallons'), num('gallons_in')))
                if (len(night) >= 3 and r['_ts'] - night[-3][0] <= 2000
                        and night[-3][1] - night[-1][1] + night[-2][2] + night[-1][2]
                        >= BACKFLUSH_MIN_GAL):
                    d['backflush'] = True
        if (r.get('vehicle_count') or '').strip():
            d['cars'] = max(d['cars'] or 0, int(num('vehicle_count')))
        if r['_ts'] <= split:
            d['gal'] += num('gallons_in')
            d['dos'] += num('dosatron_gallons')
            if num('dosatron_gallons') > 0:
                d['kinds'].add('dosatron')
            if num('bypass_gallons') > 0:
                d['kinds'].add('bypass')
        elif (r.get('relay_bypass') or '').upper() == 'ON':
            d['kinds'].add('bypass')
        else:
            d['kinds'].add('filter')

    for a, b in _fill_pressure_windows(start, split) if split > start else []:
        for t, frac in per_day(a, b):
            day(t)['secs'] += (b - a) * frac
    if removed is not None:
        for a, b in flow_windows(split, now, False):
            for t, frac in per_day(a, b):
                day(t)['secs'] += (b - a) * frac
        gpm = flow_gpm()
        for a, b, w in weighted_windows(split, now):
            for t, frac in per_day(a, b):
                day(t)['gal'] += (b - a) * frac / 60.0 * gpm * w

    for t, ppm in read_ppm_history(start, now):
        day(t)['ppm'].append(ppm)
    with open(EVENTS_FILE) as f:
        for line in f:
            if ',PURGE,' in line:
                try:
                    t = datetime.fromisoformat(line.split(',', 1)[0]).timestamp()
                except ValueError:
                    continue
                if t >= start:
                    day(t)['purge'] = True

    for url, recs in zip(('/api/dosatron/cycles/', '/api/dosatron/flow_cycles/'), _audio_index(start)):
        for t, name, peak, secs in recs:
            if t >= start:
                day(t)['audio'].append((secs, url + name, peak))

    rows = []
    for d in sorted(out, reverse=True):
        x = out[d]
        tanks, ppm = x['tanks'], x['ppm']
        best = max(x['audio'], default=None, key=lambda a: a[0])   # longest recording
        kinds = x['kinds'] or {'filter' if removed and d >= datetime.fromtimestamp(removed).date() else 'dosatron'}
        rows.append({
            'date': x['date'], 'occupied': x['occupied'], 'backflush': x['backflush'],
            'kind': 'mixed' if len(kinds) > 1 else next(iter(kinds)),
            'kind_label': '+'.join(sorted(kinds)),
            'gallons_in': round(x['gal'], 1),
            'flow_seconds': round(x['secs']),
            'gpm': round(x['gal'] / (x['secs'] / 60.0), 2) if x['secs'] >= 60 else None,
            'clicks': 0,
            'audio': [best[1]] if best else [],
            'peak_hz': best[2] if best else None,
            'tank_before': round(tanks[0]) if tanks else None,
            'tank_after': round(tanks[-1]) if tanks else None,
            'tank_guess': None,
            'house_gallons': round(max(0.0, x['gal'] - (tanks[-1] - tanks[0])), 1) if tanks else None,
            'ppm_before': round(ppm[0], 1) if ppm else None,
            'ppm_after': round(ppm[-1], 1) if ppm else None,
            'purge': x['purge'], 'cars': x['cars'],
        })
    for t, gal in _manual_use():
        for row in rows:
            if row['date'] == datetime.fromtimestamp(t).date().isoformat():
                row['gallons_in'] = round(row['gallons_in'] + gal, 1)
                row['house_gallons'] = round((row['house_gallons'] or 0) + gal, 1)
                row['adjusted'] = True
    return rows
