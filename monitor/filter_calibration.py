"""
Measured fill rate for filter-only mode (bypass has its own, in
bypass_calibration.py).

While the property is empty, nothing should be drawing water, so the tank rise
between two sensor readings is what the fill runs in between delivered:

    gpm = total tank rise / total pumping minutes

A stretch is skipped or cut short when that assumption is shaky: occupied, bypass
on, before CLEANING_END_HOUR on a checkout day, or a sharp tank drop (backflush,
heavy use). Recomputed from the logs each time, so it is safe to re-run.
"""
import csv
import json
import os
from datetime import datetime, timedelta

from monitor import config

STATE_FILE = config.DATA_DIR / 'filter_gpm_calibration.json'


def _rows(path, since):
    with open(path) as f:
        for row in csv.DictReader(f):
            if (row.get('timestamp') or '') >= since:
                yield row


def _empty_stretches(since: str) -> 'list[tuple[float, float]]':
    out, start, last, was_occupied, not_before = [], None, None, False, 0.0
    for r in _rows(config.SNAPSHOTS_FILE, since):
        try:
            d = datetime.fromisoformat(r['timestamp'])
        except ValueError:
            continue
        t = d.timestamp()
        occupied = r.get('occupied') != 'NO'
        if was_occupied and not occupied:      # checkout: allow time for cleaners
            not_before = d.replace(hour=config.FILTER_CAL_CLEANING_END_HOUR,
                                   minute=0, second=0, microsecond=0).timestamp()
        was_occupied = occupied
        if not occupied and r.get('relay_bypass') != 'ON' and t >= not_before:
            start = t if start is None else start
            last = t
        elif start is not None:
            out.append((start, last))
            start = None
    if start is not None:
        out.append((start, last))
    return out


def _tank_readings(since: str) -> 'list[tuple[float, float]]':
    out = []
    for r in _rows(config.EVENTS_FILE, since):
        if r.get('event_type') == 'TANK_LEVEL':
            try:
                out.append((datetime.fromisoformat(r['timestamp']).timestamp(),
                            float(r['tank_gallons'])))
            except (ValueError, TypeError):
                pass
    return out


def measure() -> dict:
    """Total rise and pumping time over the usable empty-house stretches."""
    from monitor.filter_flow import weighted_windows, removed_unix

    removed = removed_unix()
    gallons = seconds = 0.0
    used = 0
    if removed is not None:
        first = max(datetime.fromtimestamp(removed),
                    datetime.now() - timedelta(days=config.FILTER_CAL_DAYS))
        since = first.isoformat(sep=' ')
        readings = _tank_readings(since)
        for a, b in _empty_stretches(since):
            pts = [p for p in readings if a <= p[0] <= b]
            # Cut at sharp drops: that water left, so the balance doesn't hold.
            parts, part = [], []
            for p in pts:
                if part and part[-1][1] - p[1] >= config.FILTER_CAL_DROP_GAL:
                    parts.append(part)
                    part = []
                part.append(p)
            parts.append(part)
            for part in parts:
                if len(part) < 2:
                    continue
                (t0, g0), (t1, g1) = part[0], part[-1]
                # Full-weight windows only; short cycles deliver next to nothing.
                run = sum(e - s for s, e, w in weighted_windows(t0, t1) if w == 1.0)
                if g1 - g0 >= config.FILTER_CAL_MIN_RISE_GAL and run > 0:
                    gallons += g1 - g0
                    seconds += run
                    used += 1
    return {'total_gallons': round(gallons, 1), 'total_flow_seconds': round(seconds),
            'stretch_count': used}


def update_filter_calibration() -> None:
    state = measure()
    tmp = str(STATE_FILE) + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def status() -> dict:
    """{'gpm', 'calibrated', 'minutes'}; the config rate until there is enough data."""
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
        minutes = s['total_flow_seconds'] / 60.0
        gpm = s['total_gallons'] / minutes if minutes else 0.0
    except Exception:
        minutes, gpm = 0.0, 0.0
    ok = (minutes >= config.FILTER_CAL_MIN_MINUTES
          and config.FILTER_CAL_GPM_RANGE[0] <= gpm <= config.FILTER_CAL_GPM_RANGE[1])
    return {'gpm': gpm if ok else config.FILTER_FLOW_GPM, 'calibrated': ok,
            'minutes': round(minutes)}
