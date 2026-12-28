"""
Flow detection for filter-only mode (dosatron removed): no clicks exist, so
water is "flowing" while pressure is HIGH with the fill valve open.

A flow window starts at a PRESSURE_HIGH event logged while the supply override
is ON or the float is CALLING, and ends at PRESSURE_LOW, override OFF, or float
FULL. Requiring a fresh PRESSURE_HIGH matters: pressure sits HIGH for hours
with the valve closed. Gallons = window time x FILTER_FLOW_GPM.

A window alone is not proof of water: the pump can cycle and deliver nothing.
It is "confirmed" only if the audio detector heard flow during it or the tank
reading rose afterwards. Everything counts confirmed windows only, except the
overflow shutoff, which uses raw windows (errs toward stopping early).
"""
import csv
import json
import os
from datetime import datetime

from monitor import config

_cache = (None, [])   # ((mtime_ns, size), [(start, end|None)])
_file_cache = {}      # path -> ((mtime_ns, size), parsed)
_bypass_starts = set()   # window starts logged with the bypass relay ON


def removed_unix() -> 'float | None':
    """When the dosatron came out, or None while it is installed."""
    if config.DOSATRON_INSTALLED:
        return None
    return datetime.fromisoformat(config.DOSATRON_REMOVED_TS).timestamp()


def _all_windows() -> list:
    global _cache
    st = os.stat(config.EVENTS_FILE)
    key = (st.st_mtime_ns, st.st_size)
    if _cache[0] == key:
        return _cache[1]
    since = config.DOSATRON_REMOVED_TS.replace('T', ' ')
    out, start, ovr, flt = [], None, '', ''
    _bypass_starts.clear()
    with open(config.EVENTS_FILE) as f:
        for row in csv.DictReader(f):
            raw = row.get('timestamp') or ''
            if raw < since:
                continue
            try:
                t = datetime.fromisoformat(raw).timestamp()
            except ValueError:
                continue
            ev = row.get('event_type')
            new_ovr = row.get('relay_supply_override') or ''
            new_flt = row.get('float_state') or ''
            closed = (new_ovr == 'OFF' and ovr == 'ON') or (new_flt == 'FULL' and flt != 'FULL')
            ovr, flt = new_ovr or ovr, new_flt or flt
            if start is not None and (ev == 'PRESSURE_LOW' or closed):
                out.append((start, t))
                start = None
            elif start is None and ev == 'PRESSURE_HIGH' and (ovr == 'ON' or flt == 'CALLING'):
                start = t
                if row.get('relay_bypass') == 'ON':
                    _bypass_starts.add(t)
    if start is not None:
        out.append((start, None))
    _cache = (key, out)
    return out


def _cached(path, loader, default):
    try:
        st = os.stat(path)
        key = (st.st_mtime_ns, st.st_size)
        hit = _file_cache.get(str(path))
        if not hit or hit[0] != key:
            hit = _file_cache[str(path)] = (key, loader(path))
        return hit[1]
    except Exception:
        return default


def _load_episodes(path):
    out = []
    with open(path) as f:
        for line in f:
            try:
                r = json.loads(line)
                if r['start_ts'] >= config.DOSATRON_REMOVED_TS:
                    out.append((datetime.fromisoformat(r['start_ts']).timestamp(),
                                datetime.fromisoformat(r['end_ts']).timestamp()))
            except Exception:
                pass
    return out


def _load_readings(path):
    """(reading_unix, gallons) since removal; reading time = snapshot time - age."""
    since = config.DOSATRON_REMOVED_TS.replace('T', ' ')
    out = []
    with open(path) as f:
        cols = f.readline().strip().split(',')
        g, a = cols.index('tank_gallons'), cols.index('tank_data_age_seconds')
        for line in f:
            if line < since:
                continue
            p = line.split(',')
            try:
                t = datetime.fromisoformat(p[0]).timestamp() - float(p[a])
                out.append((t, float(p[g])))
            except (ValueError, IndexError):
                pass
    return sorted(out)


def _episodes() -> list:
    """Audio flow episodes, including one still in progress."""
    d = config.DATA_DIR / 'dosatron'
    out = list(_cached(d / 'flow_cycles.jsonl', _load_episodes, []))
    try:
        with open(d / 'flow_state.json') as f:
            st = json.load(f)
        now = datetime.now().timestamp()
        if st.get('state') == 'flowing' and now - float(st['ts']) < 3600:
            out.append((datetime.fromisoformat(st['start_ts']).timestamp(), now))
    except Exception:
        pass
    return out


def _is_confirmed(s, e, next_start, episodes, readings) -> bool:
    heard = sum(max(0.0, min(b, e) - max(a, s)) for a, b in episodes)
    if heard >= max(15.0, config.FLOW_CONFIRM_AUDIO_FRAC * (e - s)):
        return True
    # Audio can miss (listener down): accept a real tank rise instead. Stop at
    # the next window so a later fill doesn't vouch for an earlier dry cycle.
    before = [g for t, g in readings if t <= s]
    until = min(e + 1800, next_start)
    after = [g for t, g in readings if s < t <= until]
    return bool(before and after) and max(after) - before[-1] >= config.FLOW_CONFIRM_RISE_GAL


def weighted_windows(start_unix: float, end_unix: float) -> list:
    """(start, end, weight) for every window that counts as water, clipped to the
    range. Gallons = (end - start) / 60 x flow_gpm() x weight: short filter-mode
    cycles always count at the reduced rate; longer ones count in full if confirmed."""
    try:
        wins = _all_windows()
    except Exception:
        return []
    episodes = _episodes()
    readings = _cached(config.SNAPSHOTS_FILE, _load_readings, [])
    now = datetime.now().timestamp()
    out = []
    for i, (s, e) in enumerate(wins):
        cs, ce = max(s, start_unix), min(end_unix if e is None else e, end_unix)
        if cs >= ce:
            continue
        full_end = now if e is None else e
        if full_end - s < config.FILTER_SHORT_CYCLE_SECS and s not in _bypass_starts:
            weight = config.FILTER_SHORT_CYCLE_GPM / flow_gpm()
        elif _is_confirmed(s, full_end, wins[i + 1][0] if i + 1 < len(wins) else float('inf'),
                           episodes, readings):
            weight = 1.0
        else:
            continue
        out.append((cs, ce, weight))
    return out


def flow_windows(start_unix: float, end_unix: float, confirmed: bool = True) -> list:
    """(start, end) flow windows clipped to the range; an open one ends at end_unix.
    confirmed=False returns every pressure window, whether or not water was seen."""
    if confirmed:
        return [(s, e) for s, e, _ in weighted_windows(start_unix, end_unix)]
    try:
        wins = _all_windows()
    except Exception:
        return []
    out = []
    for s, e in wins:
        cs, ce = max(s, start_unix), min(end_unix if e is None else e, end_unix)
        if cs < ce:
            out.append((cs, ce))
    return out


def is_flowing() -> bool:
    """True only while an open window has audio or a tank rise behind it."""
    try:
        wins = _all_windows()
        if not wins or wins[-1][1] is not None:
            return False
        return _is_confirmed(wins[-1][0], datetime.now().timestamp(), float('inf'),
                             _episodes(), _cached(config.SNAPSHOTS_FILE, _load_readings, []))
    except Exception:
        return False


def flow_gpm() -> float:
    """Rate to apply to flow time in the current mode."""
    if not config.DOSATRON_INSTALLED:
        from monitor.filter_calibration import status
        return status()['gpm']
    from monitor.bypass_calibration import get_calibrated_bypass_gpm
    return get_calibrated_bypass_gpm()
