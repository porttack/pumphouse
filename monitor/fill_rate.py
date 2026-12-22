"""
Per-fill flow-rate log for filter-only mode (dosatron removed).

A "fill" is one supply-override ON -> OFF window (the valve-open time). The tank
sensor only posts a reading every ~16 min, so the rate is measured between the last
reading taken at/before the valve opened and the first reading taken after it closed:

    gpm_window = (gal_after - gal_before) / (override_off - override_on)
    gpm_flow   = same gallons / (override_off - first PRESSURE_HIGH after ON)

gpm_flow is the better rate when there's a lag between the valve opening and water
actually moving (2026-12-22: override ON 10:25:13, pressure HIGH 10:29:25). Rates are
net of house use, so a fill with occupants/appliances running is a lower bound; mark
fills with no usage as clean (bin/fill_rates.py --mark) and take the max/median of those.

Rebuilt from events.csv + snapshots.csv, so it survives restarts and is idempotent.
Output: ~/.local/share/pumphouse/fill_rates.csv; manual flags in fill_rate_flags.json.
"""
import csv
import json
import os
from datetime import datetime

from monitor.config import DATA_DIR, EVENTS_FILE, SNAPSHOTS_FILE

FILL_RATES_FILE = DATA_DIR / 'fill_rates.csv'
FILL_FLAGS_FILE = DATA_DIR / 'fill_rate_flags.json'

MIN_WINDOW_S    = 300     # shorter valve-open windows are noise (auto on/off chatter)
MIN_DELTA_GAL   = 25.0    # ~2 sensor steps (steps are ~6-13 gal)
SETTLE_S        = 30      # a reading must be taken this long after OFF to count as settled

FIELDS = ['start_ts', 'end_ts', 'mode', 'trigger_on', 'trigger_off', 'window_s',
          'flow_start_ts', 'lag_s', 'flow_s', 'gal_before', 'before_reading_ts',
          'gal_after', 'after_reading_ts', 'delta_gal', 'gpm_window', 'gpm_flow',
          'fft_flow_s', 'mid_readings', 'occupied', 'clean', 'quality', 'note', 'status']


def _ts(s):
    return datetime.fromisoformat(s.replace(' ', 'T')).timestamp()


def _iso(t):
    return datetime.fromtimestamp(t).isoformat(timespec='seconds')


def _read_csv(path):
    try:
        with open(path, newline='') as f:
            return list(csv.DictReader(f))
    except Exception:
        return []


def _load_flags():
    try:
        with open(FILL_FLAGS_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_flag(start_ts: str, clean: 'bool | None' = None, note: 'str | None' = None) -> None:
    flags = _load_flags()
    d = flags.get(start_ts, {})
    if clean is not None:
        d['clean'] = clean
    if note is not None:
        d['note'] = note
    flags[start_ts] = d
    tmp = str(FILL_FLAGS_FILE) + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(flags, f, indent=1, sort_keys=True)
    os.replace(tmp, FILL_FLAGS_FILE)


def _readings(snap_rows):
    """Distinct tank sensor readings as (reading_unix_ts, gallons), oldest first.
    A snapshot repeats the latest reading with its age, so reading time = ts - age."""
    seen, out = set(), []
    for r in snap_rows:
        try:
            gal = float(r['tank_gallons'])
            age = float(r['tank_data_age_seconds'])
            t = _ts(r['timestamp']) - age
        except Exception:
            continue
        if gal <= 0:
            continue
        key = round(t / 5)
        if key in seen:
            continue
        seen.add(key)
        out.append((t, gal))
    out.sort()
    return out


def _windows(events):
    """(on_ts, off_ts|None, on_trigger, off_trigger, bypass_on) for override ON->OFF."""
    out, cur = [], None
    for e in events:
        et, notes = e['event_type'], e.get('notes', '') or ''
        try:
            t = _ts(e['timestamp'])
        except Exception:
            continue
        is_on = et == 'OVERRIDE_AUTO_ON' or (et == 'REMOTE_CONTROL' and 'Supply Override turned ON' in notes)
        is_off = et == 'OVERRIDE_SHUTOFF' or (et == 'REMOTE_CONTROL' and 'Supply Override turned OFF' in notes)
        if is_on and cur is None:
            cur = {'on': t, 'on_trig': et, 'bypass': (e.get('relay_bypass') or '') == 'ON'}
        elif is_off and cur is not None:
            out.append((cur['on'], t, cur['on_trig'], et, cur['bypass']))
            cur = None
    if cur is not None:
        out.append((cur['on'], None, cur['on_trig'], '', cur['bypass']))
    return out


def _removed_since(events):
    """Unix ts when the dosatron was last removed (None if currently installed)."""
    state = None
    for e in events:
        if e['event_type'] == 'DOSATRON_REMOVED':
            state = _ts(e['timestamp'])
        elif e['event_type'] == 'DOSATRON_INSTALLED':
            state = None
    return state


def compute_fill_rates(events=None, snaps=None, include_all_modes=False) -> list:
    events = events if events is not None else _read_csv(EVENTS_FILE)
    snaps = snaps if snaps is not None else _read_csv(SNAPSHOTS_FILE)
    flags = _load_flags()
    readings = _readings(snaps)
    removed_ts = _removed_since(events)
    press_high = []
    for e in events:
        if e['event_type'] == 'PRESSURE_HIGH':
            try:
                press_high.append(_ts(e['timestamp']))
            except Exception:
                pass
    snap_t = []
    for r in snaps:
        try:
            snap_t.append((_ts(r['timestamp']), (r.get('occupied') or '').upper()))
        except Exception:
            pass

    rows = []
    for on, off, on_trig, off_trig, bypass in _windows(events):
        mode = 'bypass' if bypass else ('filter_only' if removed_ts and on >= removed_ts else 'dosatron')
        if mode != 'filter_only' and not include_all_modes:
            continue
        key = _iso(on)
        fl = flags.get(key, {})
        row = {k: '' for k in FIELDS}
        row.update(start_ts=key, mode=mode, trigger_on=on_trig, trigger_off=off_trig,
                   note=fl.get('note', ''), clean=('yes' if fl.get('clean') else
                                                   'no' if fl.get('clean') is False else ''))
        if off is None:
            row['status'] = 'in_progress'
            rows.append(row)
            continue
        row.update(end_ts=_iso(off), window_s=round(off - on))
        before = [r for r in readings if r[0] <= on]
        after = [r for r in readings if r[0] >= off + SETTLE_S]
        mid = [r for r in readings if on < r[0] < off + SETTLE_S]
        row['mid_readings'] = len(mid)
        if before:
            row.update(gal_before=before[-1][1], before_reading_ts=_iso(before[-1][0]))
        starts = [t for t in press_high if on <= t < off]
        fs = starts[0] if starts else on
        row.update(flow_start_ts=_iso(fs), lag_s=round(fs - on), flow_s=round(off - fs))
        try:
            from monitor.dosatron import sum_flow_seconds
            row['fft_flow_s'] = round(sum_flow_seconds(on, off))
        except Exception:
            pass
        occ = [o for t, o in snap_t if on - 900 <= t <= off + 900]
        row['occupied'] = ('yes' if 'YES' in occ else 'no') if occ else ''
        if not after or not before:
            row['status'] = 'pending'
            rows.append(row)
            continue
        gal_after = after[0][1]
        delta = gal_after - before[-1][1]
        row.update(gal_after=gal_after, after_reading_ts=_iso(after[0][0]),
                   delta_gal=round(delta, 1), status='final')
        if off - on >= MIN_WINDOW_S:   # on/off chatter windows give meaningless rates
            row['gpm_window'] = round(delta / ((off - on) / 60.0), 2)
            if off - fs >= MIN_WINDOW_S / 2:
                row['gpm_flow'] = round(delta / ((off - fs) / 60.0), 2)
        bad = []
        if off - on < MIN_WINDOW_S:
            bad.append('short')
        if delta < MIN_DELTA_GAL:
            bad.append('small_delta')
        if after[0][0] - off > 1800:
            bad.append('late_reading')
        row['quality'] = ','.join(bad) if bad else 'ok'
        rows.append(row)
    return rows


def update_fill_rates() -> int:
    """Rewrite fill_rates.csv from the logs (final + pending + in-progress rows).
    Returns the number of final rows. Safe to call every snapshot."""
    rows = compute_fill_rates()
    tmp = str(FILL_RATES_FILE) + '.tmp'
    with open(tmp, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, FILL_RATES_FILE)
    return sum(1 for r in rows if r['status'] == 'final')


def summary(rows=None) -> dict:
    """Max / median gpm over final, quality-ok fills, clean-marked ones separately."""
    rows = rows if rows is not None else compute_fill_rates()
    ok = [r for r in rows if r['status'] == 'final' and r['quality'] == 'ok' and r['mode'] == 'filter_only']

    def stats(rs, col):
        v = sorted(float(r[col]) for r in rs if r[col] not in ('', None))
        return {'n': len(v), 'max': v[-1] if v else None, 'median': v[len(v) // 2] if v else None}
    clean = [r for r in ok if r['clean'] == 'yes']
    return {'ok_window': stats(ok, 'gpm_window'), 'ok_flow': stats(ok, 'gpm_flow'),
            'clean_window': stats(clean, 'gpm_window'), 'clean_flow': stats(clean, 'gpm_flow')}
