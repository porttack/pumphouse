"""
Chlorine ppm estimate — persistent, continuously updated across both bypass
and dosatron modes.

Model: well-mixed, constant-volume tank. Each water source blends the current
estimate toward its own assumed inflow concentration, proportional to gallons
delivered relative to tank volume:

    ppm_new = c_in + (ppm_old - c_in) * exp(-gallons / tank_gallons)

Dosatron-treated water is assumed to enter at CHLORINE_STEADY_STATE_PPM (so
ppm recovers back toward steady-state once bypass ends and the dosatron
resumes); untreated bypass water is assumed to enter at 0 ppm (so ppm
declines while bypassing). Same mixing math both directions — confirmed with
owner 2026-07-29. See config.py for the full owner-pushback caveat: this is
UNVALIDATED (raw water likely carries its own chlorine demand beyond simple
dilution) — treat as a rough guide, not a precise reading.

State persists in CHLORINE_PPM_STATE_FILE so the estimate keeps evolving
across service restarts and mode switches, rather than resetting each time
bypass toggles.
"""
import json
import math
import os
from contextlib import closing
from datetime import datetime

from monitor.config import (
    CHLORINE_STEADY_STATE_PPM,
    CHLORINE_BYPASS_DEMAND_MULTIPLIER,
    CHLORINE_DOSE_PERCENT,
    CHLORINE_DOSE_TARGET_PPM,
    CHLORINE_DOSE_TARGET_PPM_ALT,
    CHLORINE_ANCHOR_PPM,
    CHLORINE_ANCHOR_TS,
    CHLORINE_DECAY_PER_DAY,
    CHLORINE_DECAY_START_TS,
    DATA_DIR,
)
from monitor.bypass_calibration import get_calibrated_bypass_gpm
from monitor.history import iter_history
from monitor.filter_flow import flow_gpm, weighted_windows, removed_unix

CHLORINE_PPM_STATE_FILE = DATA_DIR / 'chlorine_ppm_state.json'
CHLORINE_PPM_HISTORY_FILE = DATA_DIR / 'chlorine_ppm_history.jsonl'


def read_chlorine_ppm_state() -> 'tuple[float, float]':
    """Return (ppm, unix_ts) of the last persisted estimate. Defaults to
    steady-state ppm / now if no state has been written yet."""
    try:
        with open(CHLORINE_PPM_STATE_FILE) as f:
            state = json.load(f)
        return float(state['ppm']), datetime.fromisoformat(state['ts']).timestamp()
    except Exception:
        return CHLORINE_STEADY_STATE_PPM, datetime.now().timestamp()


def blend_ppm(ppm: float, gallons: float, tank_gallons: float, c_in: float) -> float:
    """Blend `ppm` toward `c_in` as `gallons` of water (at concentration c_in)
    mix into a well-mixed tank holding `tank_gallons`."""
    if gallons <= 0 or tank_gallons <= 0:
        return ppm
    return c_in + (ppm - c_in) * math.exp(-gallons / tank_gallons)


def time_decay(ppm: float, start_unix: float, end_unix: float) -> float:
    """Apply the flow-independent daily loss over (start, end]."""
    start_unix = max(start_unix, datetime.fromisoformat(CHLORINE_DECAY_START_TS).timestamp())
    days = max(0.0, end_unix - start_unix) / 86400.0
    return ppm * (1.0 - CHLORINE_DECAY_PER_DAY) ** days


def update_chlorine_ppm_estimate(dosatron_gallons: float, bypass_flowing_seconds: float,
                                  tank_gallons: 'float | None') -> None:
    """Advance and persist the ppm estimate by one snapshot's worth of
    dosatron + bypass delivery. Called once per ~15-min snapshot from
    monitor/poll.py, using that window's ground-truth dosatron gallons
    (click-based) and real FFT-detected bypass flow seconds (converted here
    via get_calibrated_bypass_gpm(), see monitor.bypass_calibration).

    bypass_flowing_seconds must be actual detected flow time (monitor.dosatron
    .sum_flow_seconds), NOT how long the bypass relay was open — the valve can
    sit open for a long stretch with no float-calling demand while no water
    actually moves, which overstated delivered gallons by ~15x when this used
    relay-on time instead (caught 2026-07-29 comparing against real tank-level
    change during a day with zero house usage)."""
    if not tank_gallons:
        return
    ppm, state_ts = read_chlorine_ppm_state()
    ppm = time_decay(ppm, state_ts, datetime.now().timestamp())
    ppm = blend_ppm(ppm, dosatron_gallons, tank_gallons, CHLORINE_STEADY_STATE_PPM)
    bypass_gallons = bypass_flowing_seconds / 60.0 * flow_gpm() if bypass_flowing_seconds else 0.0
    ppm = blend_ppm(ppm, bypass_gallons * CHLORINE_BYPASS_DEMAND_MULTIPLIER, tank_gallons, 0.0)
    _write_state(ppm)


def _write_state(ppm: float) -> None:
    now_iso = datetime.now().isoformat()
    try:
        tmp = str(CHLORINE_PPM_STATE_FILE) + '.tmp'
        with open(tmp, 'w') as f:
            json.dump({'ppm': round(ppm, 3), 'ts': now_iso}, f)
        os.replace(tmp, CHLORINE_PPM_STATE_FILE)
    except Exception:
        pass
    # Append-only history so /water's fill table can show ppm before/after a fill.
    try:
        with open(CHLORINE_PPM_HISTORY_FILE, 'a') as f:
            f.write(json.dumps({'ts': now_iso, 'ppm': round(ppm, 3)}) + '\n')
    except Exception:
        pass


def read_ppm_history(start_unix: float, end_unix: float) -> 'list[tuple[float, float]]':
    """(unix_ts, ppm) points from the history log within [start, end], sorted.
    Reads only the file tail, so cost is independent of log length."""
    out = []
    try:
        with open(CHLORINE_PPM_HISTORY_FILE, 'rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            chunk = 65536
            while True:
                f.seek(max(0, size - chunk))
                data = f.read()
                first = data.split(b'\n', 1)[0]
                try:
                    first_ts = datetime.fromisoformat(json.loads(first)['ts']).timestamp()
                except Exception:
                    first_ts = None
                if size <= chunk or (first_ts is not None and first_ts <= start_unix):
                    break
                chunk *= 4
        for line in data.split(b'\n'):
            try:
                rec = json.loads(line)
                t = datetime.fromisoformat(rec['ts']).timestamp()
                if start_unix <= t <= end_unix:
                    out.append((t, float(rec['ppm'])))
            except Exception:
                pass
    except Exception:
        pass
    out.sort()
    return out


# ── shock-dose calculator ─────────────────────────────────────────────────────
# Available chlorine (as Cl2) per litre of product, from the trade percent:
# 12% trade = 12 g per 100 mL = 120 g/L. See config.py for the trade-vs-weight
# caveat and why erring high is intentional.
_G_CL2_PER_L = CHLORINE_DOSE_PERCENT * 10.0
_L_PER_GAL   = 3.785411784
_FLOZ_PER_L  = 33.814022702


def dose_floz(current_ppm: 'float | None', tank_gallons: 'float | None',
              target_ppm: float = CHLORINE_DOSE_TARGET_PPM) -> 'float | None':
    """Fluid ounces of CHLORINE_DOSE_PERCENT hypochlorite needed to raise a
    well-mixed tank of `tank_gallons` from `current_ppm` to `target_ppm`.

    Returns 0.0 if the tank is already at/above target, None if either input is
    unavailable. Assumes the whole dose stays in the tank (no immediate demand
    satisfied on contact) — the same optimistic assumption the ppm estimate
    itself makes, so a real pour may land slightly under target.
    """
    if current_ppm is None or not tank_gallons or tank_gallons <= 0:
        return None
    delta = target_ppm - current_ppm
    if delta <= 0:
        return 0.0
    grams = delta * tank_gallons * _L_PER_GAL / 1000.0   # mg/L × L → mg → g
    return grams / _G_CL2_PER_L * _FLOZ_PER_L


def dose_summary(current_ppm: 'float | None', tank_gallons: 'float | None') -> dict:
    """Both dose targets at once, for the web/email/daily-table callers."""
    return {
        'target_high': CHLORINE_DOSE_TARGET_PPM,
        'target_low':  CHLORINE_DOSE_TARGET_PPM_ALT,
        'floz_high':   dose_floz(current_ppm, tank_gallons, CHLORINE_DOSE_TARGET_PPM),
        'floz_low':    dose_floz(current_ppm, tank_gallons, CHLORINE_DOSE_TARGET_PPM_ALT),
        'percent':     CHLORINE_DOSE_PERCENT,
    }


# ── historical replay (for the per-day column in daily.csv) ───────────────────
_ppm_series_cache: 'dict | None' = None
_ppm_points_cache: 'list | None' = None   # [(unix, ppm)] per snapshot, from the same replay
_ppm_steps_cache: 'list | None' = None    # [(unix, dos_gal, bypass_gal_effective, tank)] per snapshot


def ppm_series_by_day(snapshots_csv: 'str | None' = None) -> dict:
    """Replay the ppm model from CHLORINE_ANCHOR_PPM/_TS forward over every
    snapshot, returning {'YYYY-MM-DD': end_of_day_ppm}.

    The live model only persists one current value, so historical daily rows
    need this replay. Uses the same blend math and the same inputs as the live
    path: per-snapshot click-based dosatron gallons, and real FFT-detected
    bypass flow seconds × the calibrated bypass GPM. Computed once per process
    and cached — build_daily.py --rebuild would otherwise re-walk it per day.
    """
    global _ppm_series_cache, _ppm_points_cache, _ppm_steps_cache
    if _ppm_series_cache is not None:
        return _ppm_series_cache

    import csv as _csv
    series: dict = {}
    points: list = []
    steps: list = []
    try:
        from monitor.dosatron import FLOW_CYCLES_JSONL
        path = snapshots_csv or str(DATA_DIR / 'snapshots.csv')
        anchor_unix = datetime.fromisoformat(CHLORINE_ANCHOR_TS).timestamp()

        # Load flow episodes once, sorted, so lookups are a linear sweep.
        episodes = []
        try:
            with open(FLOW_CYCLES_JSONL) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        episodes.append((datetime.fromisoformat(rec['start_ts']).timestamp(),
                                         datetime.fromisoformat(rec['end_ts']).timestamp()))
                    except Exception:
                        pass
        except Exception:
            pass
        episodes.sort()
        removed = removed_unix()
        if removed is not None:   # filter era: pressure windows replace audio
            episodes = [e for e in episodes if e[0] < removed]
            episodes += weighted_windows(removed, datetime.now().timestamp())

        # Manual pours, as (unix, raw_ppm_bump) — re-applied at their own place in
        # the timeline so the replayed series matches the live state.
        additions = []
        for rec in read_additions():
            try:
                a_unix = datetime.fromisoformat(rec['ts']).timestamp()
                a_bump = rec.get('ppm_bump_raw')
                if a_bump is None:
                    a_bump = ppm_from_floz(rec.get('floz'), rec.get('tank_gallons'),
                                           rec.get('percent'))
                if a_bump:
                    additions.append((a_unix, float(a_bump)))
            except Exception:
                pass
        additions.sort()
        a_i = 0

        gpm = get_calibrated_bypass_gpm()
        ppm = CHLORINE_ANCHOR_PPM
        prev_unix = anchor_unix
        idx = 0

        with closing(iter_history(path, 'snapshots')) as _history:
            for row in _history:
                ts_raw = row.get('timestamp', '')
                if not ts_raw:
                    continue
                try:
                    ts = datetime.fromisoformat(ts_raw)
                except Exception:
                    continue
                unix = ts.timestamp()
                if unix < anchor_unix:
                    continue
                try:
                    tank = float(row.get('tank_gallons') or 0)
                except Exception:
                    tank = 0.0
                if tank > 0:
                    try:
                        dos = float(row.get('dosatron_gallons') or 0)
                    except Exception:
                        dos = 0.0
                    # bypass flow seconds overlapping (prev_unix, unix]
                    byp_s = 0.0
                    while idx < len(episodes) and episodes[idx][1] < prev_unix:
                        idx += 1
                    for s, e, *w in episodes[idx:]:
                        if s > unix:
                            break
                        byp_s += max(0.0, min(e, unix) - max(s, prev_unix)) * (w[0] if w else 1.0)
                    ppm = time_decay(ppm, prev_unix, unix)
                    # Pours land before this window's mixing, so the water that
                    # moved during the window dilutes them like anything else.
                    while a_i < len(additions) and additions[a_i][0] <= unix:
                        if additions[a_i][0] >= anchor_unix:  # pre-anchor pours are already baked into the anchor
                            ppm += additions[a_i][1]
                        a_i += 1
                    ppm = blend_ppm(ppm, dos, tank, CHLORINE_STEADY_STATE_PPM)
                    byp_eff = byp_s / 60.0 * (flow_gpm() if removed and unix > removed else gpm) * CHLORINE_BYPASS_DEMAND_MULTIPLIER
                    ppm = blend_ppm(ppm, byp_eff, tank, 0.0)
                    steps.append((unix, dos, byp_eff, tank))
                    series[ts.strftime('%Y-%m-%d')] = round(ppm, 2)
                    points.append((unix, round(ppm, 3)))
                prev_unix = unix
    except Exception:
        pass

    _ppm_series_cache = series
    _ppm_points_cache = points
    _ppm_steps_cache = steps
    return series


def ppm_steps_replay() -> 'list[tuple[float, float, float, float]]':
    """Per-snapshot model inputs (unix, dosatron_gal, effective_bypass_gal, tank_gal)
    from the same replay, so history can be reconstructed backward from the live
    state instead of forward from the (drifted) config anchor."""
    ppm_series_by_day()
    return list(_ppm_steps_cache or [])


def ppm_points_replay() -> 'list[tuple[float, float]]':
    """Per-snapshot (unix, ppm) points from the replay in ppm_series_by_day —
    used once by bin/backfill_ppm_history.py to seed the history log."""
    ppm_series_by_day()
    return list(_ppm_points_cache or [])


# ── manual chlorine additions ─────────────────────────────────────────────────
# When a person physically pours hypochlorite into the main tank, the model has no
# way to see it — clicks and FFT flow only describe water movement. Recording the
# pour here steps the persisted estimate up and leaves an auditable trail, so the
# running math survives a manual intervention instead of being silently wrong from
# that point on.
CHLORINE_ADDITIONS_FILE = DATA_DIR / 'chlorine_additions.jsonl'


def ppm_from_floz(floz: float, tank_gallons: float,
                  percent: 'float | None' = None) -> 'float | None':
    """ppm rise from pouring `floz` fl oz of `percent`-strength hypochlorite into
    a well-mixed tank of `tank_gallons`. Inverse of dose_floz()."""
    if not floz or not tank_gallons or tank_gallons <= 0:
        return None
    gpl = (percent if percent is not None else CHLORINE_DOSE_PERCENT) * 10.0
    if gpl <= 0:
        return None
    grams = floz / _FLOZ_PER_L * gpl
    return grams * 1000.0 / (tank_gallons * _L_PER_GAL)


def read_additions(limit: 'int | None' = None) -> list:
    """Return recorded additions, oldest first. Empty list if none/unreadable."""
    out = []
    try:
        with open(CHLORINE_ADDITIONS_FILE) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    except Exception:
        return []
    out.sort(key=lambda r: r.get('ts', ''))
    return out[-limit:] if limit else out


def _throughput_gallons_since(start_unix: float, end_unix: float) -> float:
    """Total gallons through the tank between two times — dosatron (click-based)
    plus bypass (FFT flow seconds × calibrated GPM). Used to decay a retroactively
    recorded pour by the water that has moved through since it actually happened."""
    total = 0.0
    try:
        from monitor.dosatron import count_clicks, sum_flow_seconds, GALLONS_PER_CLICK
        total += count_clicks(start_unix, end_unix) * GALLONS_PER_CLICK
        total += sum_flow_seconds(start_unix, end_unix) / 60.0 * flow_gpm()
    except Exception:
        pass
    return total


def record_addition(floz: float, percent: 'float | None' = None,
                    ts: 'datetime | None' = None,
                    tank_gallons: 'float | None' = None,
                    note: str = '', source: str = 'manual') -> dict:
    """Record that someone poured `floz` fl oz of hypochlorite into the main tank,
    step the persisted ppm estimate up accordingly, and log a CHLORINE_ADDED event.

    `ts` may be in the past (maintenance reports a pour after the fact); the ppm
    bump is then decayed by the water that has moved through the tank since, using
    the same mixing math as the rest of the model. `tank_gallons` defaults to the
    current live tank reading.

    Returns a dict describing what was applied. Raises ValueError on bad input.
    """
    if floz is None or float(floz) <= 0:
        raise ValueError('floz must be greater than 0')
    floz = float(floz)
    percent = float(percent) if percent is not None else CHLORINE_DOSE_PERCENT
    if percent <= 0 or percent > 100:
        raise ValueError('percent must be between 0 and 100')
    when = ts or datetime.now()
    if when.timestamp() > datetime.now().timestamp() + 60:
        raise ValueError('addition timestamp is in the future')

    if tank_gallons is None:
        try:
            from monitor.tank import get_tank_data
            from monitor.config import TANK_URL
            _td = get_tank_data(TANK_URL) or {}
            if _td.get('status') == 'success':
                tank_gallons = _td.get('gallons')
        except Exception:
            tank_gallons = None
    if not tank_gallons or tank_gallons <= 0:
        raise ValueError('tank volume unavailable — pass tank_gallons explicitly')
    tank_gallons = float(tank_gallons)

    bump_raw = ppm_from_floz(floz, tank_gallons, percent)
    if bump_raw is None:
        raise ValueError('could not compute ppm rise')
    bump = bump_raw

    # Decay the bump by throughput since the pour actually happened (0 gallons for
    # a pour being recorded right now, so the common case is an undamped step).
    now = datetime.now()
    elapsed_gal = 0.0
    if when < now:
        elapsed_gal = _throughput_gallons_since(when.timestamp(), now.timestamp())
        bump *= math.exp(-elapsed_gal / tank_gallons)
        bump = time_decay(bump, when.timestamp(), now.timestamp())

    # Re-read immediately before mutating: the snapshot updater owns this same
    # file and a stale in-memory copy is exactly how the relay_state bug happened.
    ppm_before, _ = read_chlorine_ppm_state()
    ppm_after = ppm_before + bump
    _write_state(ppm_after)

    record = {
        'ts':            when.isoformat(),
        'recorded_ts':   now.isoformat(),
        'floz':          round(floz, 2),
        'percent':       percent,
        'tank_gallons':  round(tank_gallons, 1),
        'ppm_bump':      round(bump, 2),
        'ppm_bump_raw':  round(bump_raw, 2),
        'ppm_before':    round(ppm_before, 2),
        'ppm_after':     round(ppm_after, 2),
        'decay_gallons': round(elapsed_gal, 1),
        'source':        source,
        'note':          note or '',
    }
    try:
        with open(CHLORINE_ADDITIONS_FILE, 'a') as f:
            f.write(json.dumps(record) + '\n')
    except Exception:
        pass

    try:
        from monitor.logger import log_event
        from monitor.config import EVENTS_FILE
        log_event(str(EVENTS_FILE), 'CHLORINE_ADDED', None, None, tank_gallons,
                  None, None, None, None,
                  notes=(f"{floz:.0f} fl oz of {percent:.0f}% "
                         f"(+{bump:.1f} ppm: {ppm_before:.1f} -> {ppm_after:.1f})"
                         + (f" — {note}" if note else '')))
    except Exception:
        pass

    return record


# ── strip / titration readings log ────────────────────────────────────────────
# Ground-truth ppm measurements, kept alongside the model's estimate at the same
# moment so a seasonal correction can be fitted later (see docs/chlorine-estimate.md).
CHLORINE_READINGS_FILE = DATA_DIR / 'chlorine_readings.jsonl'


def read_readings(limit: 'int | None' = None) -> list:
    """Recorded readings, oldest first. Empty list if none/unreadable."""
    out = []
    try:
        with open(CHLORINE_READINGS_FILE) as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    except Exception:
        return []
    out.sort(key=lambda r: r.get('ts', ''))
    return out[-limit:] if limit else out


def _model_ppm_at(when: datetime) -> 'float | None':
    """Model estimate nearest at-or-before `when` (history log), else current state."""
    t = when.timestamp()
    pts = read_ppm_history(t - 6 * 3600, t)
    if pts:
        return pts[-1][1]
    if t >= datetime.now().timestamp() - 1800:
        return read_chlorine_ppm_state()[0]
    return None


def record_reading(strip_ppm_low: float, strip_ppm_high: 'float | None' = None,
                   dilution: float = 1.0, method: str = 'strip',
                   location: str = '', ts: 'datetime | None' = None,
                   note: str = '', anchor: bool = False) -> dict:
    """Log a measured chlorine reading.

    strip_ppm_low/high: what the strip showed (a range, or one value if high is None).
    dilution: multiplier to undo sample dilution (1 part tank + 3 parts water = 4).
    anchor: also overwrite the live ppm estimate with the measured midpoint. Off by
    default — a single noisy strip reading shouldn't silently replace the model.
    Raises ValueError on bad input.
    """
    low = float(strip_ppm_low)
    high = float(strip_ppm_high) if strip_ppm_high is not None else low
    if low < 0 or high < low:
        raise ValueError('need 0 <= low <= high')
    if dilution < 1:
        raise ValueError('dilution multiplier must be >= 1')
    when = ts or datetime.now()
    if when.timestamp() > datetime.now().timestamp() + 60:
        raise ValueError('reading timestamp is in the future')

    mid = (low + high) / 2.0 * dilution
    tank = None
    try:
        from monitor.tank import get_tank_data
        from monitor.config import TANK_URL
        _td = get_tank_data(TANK_URL) or {}
        if _td.get('status') == 'success':
            tank = _td.get('gallons')
    except Exception:
        pass
    model = _model_ppm_at(when)

    record = {
        'ts':          when.isoformat(),
        'recorded_ts': datetime.now().isoformat(),
        'method':      method,
        'strip_low':   low,
        'strip_high':  high,
        'dilution':    dilution,
        'ppm_low':     round(low * dilution, 2),
        'ppm_high':    round(high * dilution, 2),
        'ppm_mid':     round(mid, 2),
        'model_ppm':   round(model, 2) if model is not None else None,
        'residual':    round(mid - model, 2) if model is not None else None,
        'tank_gallons': round(tank, 1) if tank else None,
        'month':       when.month,
        'day_of_year': when.timetuple().tm_yday,
        'location':    location or '',
        'anchored':    bool(anchor),
        'note':        note or '',
    }
    if anchor:
        _write_state(mid)
    try:
        with open(CHLORINE_READINGS_FILE, 'a') as f:
            f.write(json.dumps(record) + '\n')
    except Exception as e:
        raise ValueError(f'could not write readings log: {e}')

    try:
        from monitor.logger import log_event
        from monitor.config import EVENTS_FILE
        log_event(str(EVENTS_FILE), 'CHLORINE_READING', None, None, tank,
                  None, None, None, None,
                  notes=(f"{method} ~{mid:.1f} ppm ({low*dilution:.1f}-{high*dilution:.1f})"
                         + (f", model {model:.1f}" if model is not None else '')
                         + (' [anchored]' if anchor else '')
                         + (f" — {note}" if note else '')))
    except Exception:
        pass
    return record


# ── fill-log reconciliation (filter-only mode) ────────────────────────────────
# The real-time path counts untreated inflow from FFT-detected flow time x GPM. If the
# detector misses a fill (as on 2026-12-22, when the listener was deaf/in click mode),
# the estimate never falls. Each finalized filter-only fill in fill_rates.csv carries the
# MEASURED tank rise, so any shortfall vs what FFT already applied is blended in as
# untreated water (same 0 ppm + demand multiplier as the FFT path). Rise is net of house
# use, so the correction is conservative (never negative).
CHLORINE_FILLS_APPLIED_FILE = DATA_DIR / 'chlorine_fills_applied.json'


def _read_fills_applied() -> dict:
    try:
        with open(CHLORINE_FILLS_APPLIED_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _write_fills_applied(d: dict) -> None:
    tmp = str(CHLORINE_FILLS_APPLIED_FILE) + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(d, f, indent=1, sort_keys=True)
    os.replace(tmp, CHLORINE_FILLS_APPLIED_FILE)


def mark_fill_applied(start_ts: str, note: str) -> None:
    """Record that a fill's inflow is already reflected in the ppm state (manual fix)."""
    d = _read_fills_applied()
    d[start_ts] = {'applied_ts': datetime.now().isoformat(), 'extra_gal': 0.0, 'note': note}
    _write_fills_applied(d)


def reconcile_fills_ppm(rows: 'list | None' = None) -> list:
    """Apply the measured-vs-FFT inflow shortfall of each newly finalized filter-only
    fill to the ppm estimate. Idempotent via chlorine_fills_applied.json. Returns the
    list of (start_ts, extra_gal, ppm_before, ppm_after) applied this call."""
    from monitor.config import DOSATRON_INSTALLED, CHLORINE_BYPASS_DEMAND_MULTIPLIER as MULT
    if DOSATRON_INSTALLED:
        return []
    if rows is None:
        from monitor.fill_rate import compute_fill_rates
        rows = compute_fill_rates()
    applied = _read_fills_applied()
    done = []
    gpm = flow_gpm()
    for r in rows:
        if r.get('status') != 'final' or r.get('mode') != 'filter_only' or r['start_ts'] in applied:
            continue
        try:
            if r.get('quality') != 'ok':
                applied[r['start_ts']] = {'applied_ts': datetime.now().isoformat(), 'extra_gal': 0.0,
                                          'note': f"skipped (quality: {r.get('quality')})"}
                continue
            delta = float(r['delta_gal'])
            fft_gal = float(r.get('fft_flow_s') or 0) / 60.0 * gpm
            extra = max(0.0, delta - fft_gal)
            tank = float(r['gal_after'])
            ppm_before, _ = read_chlorine_ppm_state()
            ppm_after = blend_ppm(ppm_before, extra * MULT, tank, 0.0)
            if extra > 0:
                _write_state(ppm_after)
            applied[r['start_ts']] = {
                'applied_ts': datetime.now().isoformat(), 'delta_gal': delta,
                'fft_gal': round(fft_gal, 1), 'extra_gal': round(extra, 1),
                'ppm_before': round(ppm_before, 3), 'ppm_after': round(ppm_after, 3),
                'note': 'tank rise exceeded FFT-counted inflow' if extra > 0 else 'FFT already covered it'}
            done.append((r['start_ts'], round(extra, 1), ppm_before, ppm_after))
        except Exception:
            continue
    _write_fills_applied(applied)
    return done
