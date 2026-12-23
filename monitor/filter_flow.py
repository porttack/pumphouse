"""
Flow detection for filter-only mode (dosatron removed): no clicks exist, so
water is "flowing" while pressure is HIGH with the fill valve open.

A flow window starts at a PRESSURE_HIGH event logged while the supply override
is ON or the float is CALLING, and ends at PRESSURE_LOW, override OFF, or float
FULL. Requiring a fresh PRESSURE_HIGH matters: pressure sits HIGH for hours
with the valve closed. Gallons = window time x FILTER_FLOW_GPM.
"""
import csv
import os
from datetime import datetime

from monitor import config

_cache = (None, [])   # ((mtime_ns, size), [(start, end|None)])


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
    if start is not None:
        out.append((start, None))
    _cache = (key, out)
    return out


def flow_windows(start_unix: float, end_unix: float) -> list:
    """(start, end) flow windows clipped to the range; an open one ends at end_unix."""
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
    try:
        wins = _all_windows()
    except Exception:
        return False
    return bool(wins) and wins[-1][1] is None


def flow_gpm() -> float:
    """Rate to apply to flow time in the current mode."""
    if not config.DOSATRON_INSTALLED:
        return config.FILTER_FLOW_GPM
    from monitor.bypass_calibration import get_calibrated_bypass_gpm
    return get_calibrated_bypass_gpm()
