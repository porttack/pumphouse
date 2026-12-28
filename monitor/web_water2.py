"""
Owner-facing water status page + live flow API — Flask blueprint.

Mounted at:
  (full owner view, rendered by /water when logged in or maintenance sharing is on)
  /api/flow_status  — JSON polled by that page every ~10s

Flow, GPM and duty cycle are derived from dosatron *clicks* (ground truth for
water moving through the injector), not the pressure signal — which can stick
HIGH for hours. The tank number comes from the monitor's running estimate
(dos_estimate.json): last successful sensor reading + clicks since.

Control-button links point at /control/<token> and the graph at /api/epaper.jpg,
both of which are served by monitor.web.
"""

import json
from datetime import datetime, timedelta

from flask import Blueprint, Response, request, jsonify
from monitor.passkeys import requires_full_access, full_access, is_authed, maint_state

from monitor.config import (
    EVENTS_FILE,
    SNAPSHOTS_FILE,
    DOS_ESTIMATE_FILE,
    TANK_HEIGHT_INCHES, TANK_CAPACITY_GALLONS, TANK_FULL_GALLONS,
    SECRET_BYPASS_ON_TOKEN, SECRET_BYPASS_OFF_TOKEN,
    SECRET_OVERRIDE_ON_TOKEN, SECRET_OVERRIDE_OFF_TOKEN,
    SECRET_PURGE_TOKEN, SECRET_PURGE_NEXT_TOKEN, SECRET_PURGE_CANCEL_NEXT_TOKEN,
    SECRET_TEST_FILTER_TOKEN, PURGE_PENDING_FILE,
    DOSATRON_INSTALLED as _DOSATRON_INSTALLED, water_mode as _water_mode,
)
from monitor.gpio_helpers import read_float_sensor, FLOAT_STATE_CALLING
from monitor.relay import get_all_relay_status
from monitor.chlorine import read_chlorine_ppm_state, blend_ppm, dose_summary
from monitor.bypass_calibration import get_calibration_status
from monitor.filter_flow import flow_gpm, weighted_windows, removed_unix, is_flowing as _pressure_flowing

water2_bp = Blueprint('water2', __name__)


def _depth_inches(gallons):
    """Convert gallons to tank depth in inches (linear; 1522 gal = 60")."""
    if gallons is None:
        return None
    return round(gallons * TANK_HEIGHT_INCHES / TANK_CAPACITY_GALLONS, 1)


def _puff_stats(click_ts, gpk, gap_threshold=120.0):
    """Segment clicks into 'puffs' (bursts split by gaps > gap_threshold seconds).

    Well-recovery mode: the pump delivers water in short bursts every 15-30 min.
    Returns per-puff cadence + the flow rate *during* the bursts (not diluted by
    the idle gaps). None if there are no clicks.
    """
    if not click_ts:
        return None
    ts = sorted(click_ts)
    puffs = []                       # (start_ts, end_ts, click_count)
    start = prev = ts[0]
    count = 1
    for t in ts[1:]:
        if t - prev > gap_threshold:
            puffs.append((start, prev, count))
            start = t
            count = 1
        else:
            count += 1
        prev = t
    puffs.append((start, prev, count))

    durations = [e - s for (s, e, _c) in puffs]                 # seconds (0 if 1 click)
    gaps      = [puffs[i + 1][0] - puffs[i][1] for i in range(len(puffs) - 1)]

    # GPM while actually flowing: total gallons / total on-time, over puffs long
    # enough to time (≥2s span). Short 1-click blips can't give a rate.
    tot_gal = tot_min = 0.0
    for (s, e, c) in puffs:
        if e - s >= 2:
            tot_gal += c * gpk
            tot_min += (e - s) / 60.0
    gpm = round(tot_gal / tot_min, 2) if tot_min > 0 else None

    last = puffs[-1]
    return {
        'n_puffs':      len(puffs),
        'on_avg_s':     round(sum(durations) / len(durations)),
        'gap_avg_s':    round(sum(gaps) / len(gaps)) if gaps else None,
        'gpm':          gpm,
        'last_gallons': round(last[2] * gpk, 1),
        'last_clicks':  last[2],
    }


def _read_events_tail_raw(chunk: int = 262144) -> str:
    """Read last `chunk` bytes of events.csv as a decoded string."""
    try:
        with open(EVENTS_FILE, 'rb') as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - chunk))
            return f.read().decode('utf-8', errors='replace')
    except Exception:
        return ''


def _tail_covering(path, start_unix: float, parse_ts, min_chunk: int = 262144) -> bytes:
    """Tail-read `path`, growing the read size until some complete line's
    timestamp (via `parse_ts(line_bytes) -> float | None`) is <= start_unix,
    or the whole file has been read.

    A fixed-size tail read silently truncates once a requested window (e.g. a
    multi-day "since calling" fill window, or an arbitrary lookback) outlives
    what that fixed byte count covers — the returned data then only reflects
    the most recent slice of the file, not the actual window, without any
    error or empty result to flag it. Growing the chunk guarantees the read
    reaches back to start_unix.
    """
    try:
        with open(path, 'rb') as f:
            f.seek(0, 2)
            file_size = f.tell()
            chunk = min_chunk
            while True:
                read_from = max(0, file_size - chunk)
                f.seek(read_from)
                data = f.read()
                if read_from == 0:
                    return data
                # The first line may be a partial fragment (read started
                # mid-line) — check the next complete line instead.
                nl1 = data.find(b'\n')
                if nl1 != -1:
                    nl2 = data.find(b'\n', nl1 + 1)
                    line = data[nl1 + 1:nl2] if nl2 != -1 else None
                    if line is not None:
                        ts = parse_ts(line)
                        if ts is not None and ts <= start_unix:
                            return data
                chunk = min(chunk * 4, file_size)
    except Exception:
        return b''


def _jsonl_ts(key: str):
    """Build a `parse_ts` callback for _tail_covering over a JSONL file."""
    def parse(line: bytes) -> 'float | None':
        try:
            rec = json.loads(line.strip())
            return datetime.fromisoformat(rec[key]).timestamp()
        except Exception:
            return None
    return parse


def _csv_ts(line: bytes) -> 'float | None':
    """parse_ts callback for a CSV file with the timestamp as the first field."""
    try:
        return datetime.fromisoformat(line.split(b',', 1)[0].decode().strip()).timestamp()
    except Exception:
        return None


def _tank_gallons_at(ts: float) -> 'float | None':
    """Return the tank sensor reading (gallons) from the snapshot nearest
    at-or-before `ts` — for water-balance calcs over an arbitrary rolling
    lookback window, which (unlike a fill window) has no FLOAT_CALLING event
    to anchor a starting level to. None if no snapshot at/before ts exists."""
    best_gal, best_ts = None, None
    data = _tail_covering(SNAPSHOTS_FILE, ts, _csv_ts, min_chunk=65536)
    for line in data.split(b'\n'):
        line = line.strip()
        if not line or line.startswith(b'timestamp,'):
            continue
        parts = line.split(b',')
        if len(parts) < 4:
            continue
        try:
            row_ts = datetime.fromisoformat(parts[0].decode().strip()).timestamp()
            if row_ts > ts:
                continue
            if best_ts is None or row_ts > best_ts:
                best_ts, best_gal = row_ts, float(parts[3])
        except Exception:
            continue
    return best_gal


def _click_times(start_unix: float, end_unix: float) -> 'list[float]':
    """Return sorted unix timestamps of dosatron clicks in [start,end] via tail read.

    Clicks are the ground truth for "water is moving through the dosatron" — far
    more reliable than the pressure signal, which can stick HIGH for hours.

    Restricted to PRESSURE_HIGH windows (mirrors dosatron.py::_sum_pressure_high_clicks,
    the official per-snapshot dosatron_gallons count) so idle-noise blips picked up
    while the pump is off don't show up as live "flow" here but not in the logged
    gallons — previously this read every raw detection unfiltered.
    """
    _r = removed_unix()
    if _r is not None:
        end_unix = min(end_unix, _r)
        if start_unix >= end_unix:
            return []
    from monitor.dosatron import JSONL_FILE, _pressure_high_windows
    out = []
    try:
        data = _tail_covering(JSONL_FILE, start_unix, _jsonl_ts('ts'), min_chunk=524288)
        for line in data.split(b'\n'):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                ts = datetime.fromisoformat(rec['ts']).timestamp()
                if start_unix <= ts <= end_unix:
                    out.append(ts)
            except Exception:
                pass
    except Exception:
        pass
    out.sort()

    windows = _pressure_high_windows(start_unix, end_unix)
    if not windows:
        return []
    filtered = []
    idx, n = 0, len(windows)
    for t in out:
        while idx < n and windows[idx][1] < t:
            idx += 1
        if idx < n and windows[idx][0] <= t <= windows[idx][1]:
            filtered.append(t)
    return filtered


def _bypass_flow_records(start_unix: float, end_unix: float,
                          chunk: int = 262144) -> 'list[dict]':
    """Return bypass flow-cycle records (start, end, duration_s) overlapping
    [start_unix, end_unix], read from flow_cycles.jsonl via tail read (mirrors
    _click_times). Each record is one continuous FFT-detected flow episode —
    the bypass-mode analog of a dosatron click burst."""
    _r = removed_unix()
    if _r is not None and end_unix > _r:   # filter-only: pressure windows
        older = _bypass_flow_records(start_unix, _r) if start_unix < _r else []
        return older + [{'start': a, 'end': b, 'duration_s': b - a, 'weight': w}
                        for a, b, w in weighted_windows(max(start_unix, _r), end_unix)]
    from monitor.dosatron import FLOW_CYCLES_JSONL as _FCJ
    out = []
    try:
        data = _tail_covering(_FCJ, start_unix, _jsonl_ts('start_ts'), min_chunk=chunk)
        for line in data.split(b'\n'):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                s = datetime.fromisoformat(rec['start_ts']).timestamp()
                e = datetime.fromisoformat(rec['end_ts']).timestamp()
                if e < start_unix or s > end_unix:
                    continue
                out.append({'start': s, 'end': e,
                            'duration_s': rec.get('duration_s', e - s)})
            except Exception:
                pass
    except Exception:
        pass
    out.sort(key=lambda r: r['start'])
    return out


def _last_tank_reading() -> 'tuple[float | None, float]':
    """Return (gallons, unix_ts) of the most recent real TANK_LEVEL sensor event."""
    raw = _read_events_tail_raw(262144)
    gal, ts = None, 0.0
    for line in raw.splitlines():
        parts = line.split(',')
        if len(parts) < 5 or parts[1].strip() != 'TANK_LEVEL':
            continue
        try:
            gal = float(parts[4])
            ts  = datetime.fromisoformat(parts[0].strip()).timestamp()
        except Exception:
            pass
    return gal, ts


def _fill_window(float_calling: bool, now: float) -> 'tuple[float | None, float, str | None, float | None]':
    """Return (win_start, win_end, label, start_gallons) for scoping, from float events.

    Calling  → this fill: last FLOAT_CALLING … now.
    Full     → last completed fill: last FLOAT_CALLING … following FLOAT_FULL.
    start_gallons is the tank sensor reading recorded on that FLOAT_CALLING event
    (the level when the fill window began), or None.
    """
    raw = _read_events_tail_raw(262144)
    calling_ts = calling_gal = None
    full_ts    = None
    for line in raw.splitlines():
        parts = line.split(',')
        if len(parts) < 2:
            continue
        et = parts[1].strip()
        if et not in ('FLOAT_CALLING', 'FLOAT_FULL'):
            continue
        try:
            ts = datetime.fromisoformat(parts[0].strip()).timestamp()
        except Exception:
            continue
        if et == 'FLOAT_CALLING':
            calling_ts, full_ts = ts, None
            try:
                calling_gal = float(parts[4])
            except Exception:
                calling_gal = None
        else:
            full_ts = ts

    if calling_ts is None:
        return None, now, None, None
    if float_calling:
        return calling_ts, now, 'since calling', calling_gal
    win_end = full_ts if full_ts else now
    return calling_ts, win_end, 'last fill', calling_gal


def _resolve_window(win_param: 'str | None', float_calling: bool, now: float):
    """Return (win_start, win_end, label, start_gallons) for the data panel's
    selected lookback window.

    'calling' (default) is the current float fill window — see _fill_window.
    '6h'/'12h' are simple rolling lookbacks from now. 'today' is local
    midnight to now. The non-calling windows have no FLOAT_CALLING event to
    anchor a starting tank level to, so start_gallons instead comes from the
    nearest logged snapshot at-or-before win_start.
    """
    if win_param == '6h':
        win_start = now - 6 * 3600
        return win_start, now, 'past 6h', _tank_gallons_at(win_start)
    if win_param == '12h':
        win_start = now - 12 * 3600
        return win_start, now, 'past 12h', _tank_gallons_at(win_start)
    if win_param == 'today':
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        win_start = midnight.timestamp()
        return win_start, now, 'today', _tank_gallons_at(win_start)
    return _fill_window(float_calling, now)


@water2_bp.route('/api/flow_status')
@requires_full_access
def api_flow_status():
    """Real-time flow status: is water flowing, GPM, duty cycle, live tank level.

    Flow/GPM/duty are derived from dosatron *clicks* (ground truth for water
    moving), not the pressure signal. The tank number is the real sensor reading
    when the tank is full; during a fill it's that reading plus clicks since,
    capped — so it can never show a physically impossible value.
    """
    import time as _t
    from monitor.dosatron import (
        FLOW_STATE_FILE as _FLOW_STATE_FILE,
        GALLONS_PER_CLICK as _GPK,
    )

    now           = _t.time()
    relay_status  = get_all_relay_status()
    bypass_on     = relay_status.get('bypass') == 'ON'
    override_on   = relay_status.get('supply_override') == 'ON'
    float_calling = read_float_sensor() == FLOAT_STATE_CALLING
    bypass_gpm    = flow_gpm()
    # Flow (FFT) accounting applies in bypass AND filter-only mode (no dosatron clicks).
    flow_mode     = bypass_on or not _DOSATRON_INSTALLED

    result: dict = {
        'mode':                 _water_mode(bypass_on),
        'bypass_on':            bypass_on,
        'override_on':          override_on,
        'purge_pending':        PURGE_PENDING_FILE.exists(),
        'float_calling':        float_calling,
        'is_flowing':           False,
        'gpm':                  None,
        'last_gpm':             None,
        'last_flow_gallons':    None,
        'last_click_age_s':     None,
        'duty_cycle_pct':       None,
        'duty_window_label':    None,
        'duty_window_start_ts': None,
        'duty_window_elapsed_s': None,
        'duty_window_gallons':  None,
        'duty_window_dosatron_gallons': None,
        'duty_window_dosatron_clicks':  None,
        'duty_window_dosatron_seconds': None,
        'duty_window_dosatron_cycles':  None,
        'duty_window_bypass_gallons':   None,
        'duty_window_bypass_seconds':   None,
        'duty_window_bypass_cycles':    None,
        'house_used_gallons':   None,
        'last_flow_clicks':     None,
        'puff_count':           None,
        'puff_on_avg_s':        None,
        'puff_gap_avg_s':       None,
        'puff_gpm':             None,
        'eta_full_ts':          None,
        'eta_full_gph':         None,
        'tank_gallons':         None,
        'tank_inches':          None,
        'tank_reading_age_min': None,
        'tank_is_estimate':     False,
        'tank_base_gallons':    None,
        'tank_base_inches':     None,
        'tank_base_age_min':    None,
        'chlorine_ppm_est':     None,
        'chlorine_est_age_min': None,
        'bypass_gallons_delivered': None,
        'bypass_gpm_calibrated': _DOSATRON_INSTALLED and get_calibration_status()['calibrated'],
    }

    # Current tank level — same live source the graph uses. dos_estimate.json is
    # written by the monitor every ~10s as (last successful sensor fetch + clicks
    # since), so when idle it equals the graph's live reading, and during a fill it's
    # the real-time estimate. Falls back to the last TANK_LEVEL event only if the
    # monitor's estimate is stale/unavailable (e.g. monitor down).
    est_gal = None
    base_gal = base_ts = None
    try:
        _e = json.loads(DOS_ESTIMATE_FILE.read_text())
        if (datetime.now() - datetime.fromisoformat(_e['timestamp'])).total_seconds() < 300:
            est_gal  = float(_e['gallons'])
            base_gal = _e.get('base_gallons')
            base_ts  = _e.get('base_time')
    except Exception:
        pass

    if est_gal is not None:
        result['tank_gallons']     = round(est_gal)
        result['tank_inches']      = _depth_inches(est_gal)
        result['tank_is_estimate'] = float_calling   # includes live clicks during a fill
        if base_gal is not None:
            result['tank_base_gallons'] = round(base_gal)
            result['tank_base_inches']  = _depth_inches(base_gal)
            if base_ts:
                # Age of the last real sensor reading (shown filling *and* stopped).
                result['tank_base_age_min'] = round((now - float(base_ts)) / 60)
    else:
        real_gal, real_ts = _last_tank_reading()
        if real_gal is not None:
            result['tank_gallons']         = round(real_gal)
            result['tank_inches']          = _depth_inches(real_gal)
            result['tank_reading_age_min'] = round((now - real_ts) / 60)

    # Chlorine ppm estimate — always shown, regardless of mode. Baseline is the
    # persisted estimate (monitor.chlorine), updated once per ~15-min snapshot
    # by monitor/poll.py from ground-truth dosatron/bypass gallons; it declines
    # toward 0ppm while bypassing and recovers toward CHLORINE_STEADY_STATE_PPM
    # once the dosatron resumes (same mixing math both directions). While bypass
    # is actively on, project the baseline forward using real FFT-detected flow
    # since the baseline was last updated (NOT elapsed wall-clock/relay-on time —
    # the valve can sit open with no water moving for long stretches; using raw
    # elapsed time there overstated delivered gallons by ~15x, caught 2026-07-29)
    # so the number keeps moving live between snapshot updates, not just every
    # 15 min. UNVALIDATED model overall — see config.py note; rough guide only.
    baseline_ppm, baseline_ts = read_chlorine_ppm_state()
    display_ppm = baseline_ppm
    tank_gal = result.get('tank_gallons')
    if flow_mode and tank_gal:
        live_records = _bypass_flow_records(baseline_ts, now)
        flowing_secs_since_baseline = sum(
            (min(r['end'], now) - max(r['start'], baseline_ts)) * r.get('weight', 1.0)
            for r in live_records
        )
        gallons_delivered = flowing_secs_since_baseline / 60.0 * bypass_gpm
        result['bypass_gallons_delivered'] = round(gallons_delivered, 1)
        display_ppm = blend_ppm(baseline_ppm, gallons_delivered, tank_gal, 0.0)
    result['chlorine_ppm_est'] = round(display_ppm, 1)
    result['chlorine_est_age_min'] = round((now - baseline_ts) / 60)
    # How much 12% hypochlorite to pour in to reach each dose target, sized
    # against the live tank volume. Same rough model as the ppm above, so treat
    # these as planning figures — deliberately aimed above steady state because
    # the house carbon filter strips the excess (see config.py CHLORINE_DOSE_*).
    _dose = dose_summary(display_ppm, tank_gal)
    result['chlorine_dose'] = {
        k: (round(v, 1) if isinstance(v, float) else v) for k, v in _dose.items()
    }

    win_param = request.args.get('win', 'calling')
    win_start, win_end, label, win_start_gal = _resolve_window(win_param, float_calling, now)
    result['duty_window_label'] = label

    # ── Window totals — combine both delivery sources, since a fill window can
    # span a mode switch (e.g. started on dosatron, dropped to bypass mid-fill,
    # or vice versa) and each source only sees its own water. Computed from
    # history regardless of the *current* relay state, unlike the live,
    # mode-specific stats below.
    win_clicks = []
    if win_start:
        result['duty_window_start_ts']  = datetime.fromtimestamp(win_start).isoformat()
        result['duty_window_elapsed_s'] = round(win_end - win_start)

        win_clicks = _click_times(win_start, win_end)
        dos_gallons = round(len(win_clicks) * _GPK, 1)
        result['duty_window_dosatron_gallons'] = dos_gallons if (_DOSATRON_INSTALLED or win_clicks) else None
        result['duty_window_dosatron_clicks']  = len(win_clicks)
        dos_active_buckets = len({int((t - win_start) // 30) for t in win_clicks})
        dos_active_s = dos_active_buckets * 30

        # Pump on/off cycles (pressure-HIGH windows, ground truth from events.csv —
        # same source _click_times uses to filter clicks) for the "N cycles, avg ~Ms"
        # display, mirroring the bypass flow-cycle breakdown below.
        from monitor.dosatron import _pressure_high_windows
        dos_cycle_windows = _pressure_high_windows(win_start, win_end)
        result['duty_window_dosatron_seconds'] = round(sum(e - s for s, e in dos_cycle_windows))
        result['duty_window_dosatron_cycles']  = len(dos_cycle_windows)

        bypass_records_win = _bypass_flow_records(win_start, win_end)
        bypass_active_s = sum(min(r['end'], win_end) - max(r['start'], win_start)
                              for r in bypass_records_win)
        bypass_gallons = round(sum(
            (min(r['end'], win_end) - max(r['start'], win_start)) * r.get('weight', 1.0)
            for r in bypass_records_win) / 60.0 * bypass_gpm, 1)
        result['duty_window_bypass_gallons'] = bypass_gallons
        result['duty_window_bypass_seconds'] = round(bypass_active_s)
        result['duty_window_bypass_cycles']  = len(bypass_records_win)

        received = round(dos_gallons + bypass_gallons, 1)
        result['duty_window_gallons'] = received

        win_len = win_end - win_start
        if win_len > 0:
            result['duty_cycle_pct'] = round(
                min(dos_active_s + bypass_active_s, win_len) / win_len * 100, 1)

        # House usage over the window by water balance: in − tank level change.
        # Uses sensor readings for the level change (start = FLOAT_CALLING event,
        # end = last sensor fetch / base of the estimate) so delivered water
        # isn't double-counted on both sides.
        tank_now_sensor = base_gal if base_gal is not None else result.get('tank_gallons')
        if win_start_gal is not None and tank_now_sensor is not None:
            used = received - (tank_now_sensor - win_start_gal)
            result['house_used_gallons'] = round(max(0.0, used), 1)

    if not flow_mode:
        # ── dosatron mode: live flow/rate stats from clicks ──────────────────
        # Fetch at least the last 6 h so puff-cadence + delivered-rate stats have
        # several well-recovery cycles to average, plus the whole fill window.
        puff_window = 6 * 3600
        span_start  = min(win_start if win_start else now, now - puff_window)
        clicks = _click_times(span_start, now)

        if clicks:
            result['last_click_age_s'] = round(now - clicks[-1])

        # Flowing = valve open AND a click within the last 20 s (real movement).
        is_flowing = (float_calling and result['last_click_age_s'] is not None
                      and result['last_click_age_s'] <= 20)
        result['is_flowing'] = is_flowing

        # GPM from clicks in the last 60 s (clicks/min × gal/click).
        if is_flowing:
            c60 = sum(1 for t in clicks if t >= now - 60)
            result['gpm'] = round(c60 * _GPK, 2)

        # Average GPM over the fill window's *active* (clicking) time — shown as
        # the "last fill" rate when we're not currently flowing. Active time is
        # counted from 30s buckets that contain a click (matches the duty calc);
        # win_clicks is the same window-scoped click list computed above.
        if win_start and win_clicks:
            active_buckets = len({int((t - win_start) // 30) for t in win_clicks})
            active_min = active_buckets * 30 / 60
            if active_min > 0:
                result['last_gpm'] = round(len(win_clicks) * _GPK / active_min, 2)

        # ── Puff (well-recovery) cadence over the last 6 h ───────────────────
        recent = [t for t in clicks if t >= now - puff_window]
        pstats = _puff_stats(recent, _GPK)
        if pstats:
            result['last_flow_gallons'] = pstats['last_gallons']
            result['last_flow_clicks']  = pstats['last_clicks']
            if pstats['n_puffs'] >= 2:
                result['puff_count']     = pstats['n_puffs']
                result['puff_on_avg_s']  = pstats['on_avg_s']
                result['puff_gap_avg_s'] = pstats['gap_avg_s']
                result['puff_gpm']       = pstats['gpm']

        # ── ETA to full (1450 gal) from the recent delivered rate ────────────
        cur = result.get('tank_gallons')
        if cur is not None and cur < TANK_FULL_GALLONS and recent:
            span_h = (now - recent[0]) / 3600.0
            if span_h >= 0.5:
                gph = (len(recent) * _GPK) / span_h
                if gph > 0:
                    eta_h = (TANK_FULL_GALLONS - cur) / gph
                    if 0 < eta_h < 168:
                        result['eta_full_ts']  = (datetime.now() + timedelta(hours=eta_h)).isoformat()
                        result['eta_full_gph'] = round(gph, 1)

    else:
        # ── bypass mode: flow from FFT detection (audio), no dosatron clicks ──
        # GPM isn't acoustically measurable (no volumetric metering) — bypass_gpm
        # is either the owner's original field guess or, once enough clean-session
        # data has accumulated, an empirical rate derived from real tank readings
        # (see monitor.bypass_calibration). Everything gallons-based below is that
        # rate applied to real, audio-detected flow *duration* — the timing is
        # measured, the rate is calibrated (or assumed, before enough data exists).
        try:
            with open(_FLOW_STATE_FILE) as f:
                result['is_flowing'] = json.load(f).get('state') == 'flowing'
        except Exception:
            pass
        if not _DOSATRON_INSTALLED:
            result['is_flowing'] = _pressure_flowing()
        if result['is_flowing']:
            result['gpm'] = bypass_gpm

        puff_window = 6 * 3600
        span_start  = min(win_start if win_start else now, now - puff_window)
        records = _bypass_flow_records(span_start, now)

        if records:
            last = records[-1]
            result['last_click_age_s']  = round(now - last['end'])
            result['last_flow_gallons'] = round(last['duration_s'] * last.get('weight', 1.0) / 60.0 * bypass_gpm, 1)

        # ── Flow-cycle cadence over the last 6 h (well recovery limits bypass
        # delivery the same way it limits dosatron delivery — same well) ──────
        recent = [r for r in records if r['start'] >= now - puff_window]
        if len(recent) >= 2:
            durations = [r['duration_s'] for r in recent]
            gaps = [recent[i + 1]['start'] - recent[i]['end'] for i in range(len(recent) - 1)]
            result['puff_count']     = len(recent)
            result['puff_on_avg_s']  = round(sum(durations) / len(durations))
            result['puff_gap_avg_s'] = round(sum(gaps) / len(gaps)) if gaps else None
            result['puff_gpm']       = bypass_gpm

        # ── ETA to full (1450 gal) from the recent delivered rate ────────────
        cur = result.get('tank_gallons')
        if cur is not None and cur < TANK_FULL_GALLONS and recent:
            span_h = (now - recent[0]['start']) / 3600.0
            if span_h >= 0.5:
                recent_flowing_secs = sum(r['duration_s'] for r in recent)
                gph = (recent_flowing_secs / 60.0 * bypass_gpm) / span_h
                if gph > 0:
                    eta_h = (TANK_FULL_GALLONS - cur) / gph
                    if 0 < eta_h < 168:
                        result['eta_full_ts']  = (datetime.now() + timedelta(hours=eta_h)).isoformat()
                        result['eta_full_gph'] = round(gph, 1)

    resp = jsonify(result)
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@water2_bp.route('/api/fills')
@requires_full_access
def api_fills():
    """Fills (contiguous inflow episodes) over the last `hours` (default 24)."""
    from monitor.fills import recent_fills, daily_fills
    hours = min(max(request.args.get('hours', 24, type=float), 1), 2880)
    if hours > 168:   # longer ranges are one row per day
        resp = jsonify({'hours': hours, 'daily': True, 'fills': daily_fills(120 if hours > 720 else 30)})
    else:
        resp = jsonify({'hours': hours, 'fills': recent_fills(hours)})
    from monitor.config import DOSATRON_INSTALLED
    if not DOSATRON_INSTALLED:
        from monitor.filter_calibration import status
        s = status()
        data = resp.get_json()
        data['rate_note'] = (
            f"Filter rate: {s['gpm']:.1f} GPM, measured over {s['minutes']} min of empty-house pumping."
            if s['calibrated'] else
            f"Filter rate: {s['gpm']:.1f} GPM, assumed ({s['minutes']} min measured so far).")
        resp = jsonify(data)
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@water2_bp.route('/api/record_chlorine', methods=['POST'])
@requires_full_access
def api_record_chlorine():
    """Record a manual chlorine pour and step the persisted ppm estimate up.

    Auth-gated (it mutates the running estimate). `hours_ago` supports logging a
    pour after the fact — the bump is then decayed by the water that has moved
    through the tank since. See docs/chlorine-estimate.md.
    """
    from flask import request, jsonify

    data = request.get_json(silent=True) or request.form
    try:
        amount = float(data.get('amount'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'amount is required'}), 400

    floz = amount * 8.0 if str(data.get('unit', 'floz')).lower() == 'cups' else amount
    percent = data.get('percent')
    try:
        percent = float(percent) if percent not in (None, '') else None
    except ValueError:
        return jsonify({'ok': False, 'error': 'percent must be a number'}), 400

    ts = None
    hours_ago = data.get('hours_ago')
    if hours_ago not in (None, '', '0'):
        try:
            from datetime import timedelta
            ts = datetime.now() - timedelta(hours=float(hours_ago))
        except ValueError:
            return jsonify({'ok': False, 'error': 'hours_ago must be a number'}), 400

    try:
        from monitor.chlorine import record_addition
        rec = record_addition(floz, percent=percent, ts=ts,
                              note=(data.get('note') or '').strip()[:200],
                              source='web')
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': f'could not record: {e}'}), 500

    return jsonify({'ok': True, 'record': rec})


@water2_bp.route('/api/chlorine_additions')
@requires_full_access
def api_chlorine_additions():
    """Recent manual chlorine pours, newest first."""
    from flask import jsonify
    try:
        from monitor.chlorine import read_additions
        return jsonify({'additions': read_additions(limit=20)[::-1]})
    except Exception:
        return jsonify({'additions': []})


def water2_status():
    """
    Owner-facing water status page with bypass controls.
    Same graph as /water; bypass buttons always shown (URL is obscure enough).
    Designed to work via Cloudflare — uses token-based /control/<token> links.
    Cache-Control is no-store so relay state is always fresh.
    """
    via_cloudflare = bool(request.headers.get('CF-Ray'))
    dashboard_url  = f'https://{request.host}/dashboard?hours=120'
    # /dosatron is login-only; show its links as plain text to logged-out viewers.
    from monitor.passkeys import is_authed as _is_authed
    dosatron_links_css = '' if _is_authed() else (
        'a[href^="/dosatron"]{pointer-events:none;color:inherit!important;'
        'text-decoration:none!important}')

    hours_arg = request.args.get('hours', type=int)
    days_arg  = request.args.get('days',  type=int)
    if hours_arg is None and days_arg is not None:
        hours_arg = days_arg * 24
    if hours_arg is None:
        hours_arg = 6   # default to a 6-hour view; 3-day toggle below

    import time as _time
    _ts = int(_time.time())
    img_param   = f'tenant=no&hours={hours_arg}&est=1&minrange=4&_t={_ts}'
    img_base    = f'/api/epaper.jpg?tenant=no&hours={hours_arg}&est=1&minrange=4'
    img_tag     = f'<img id="tank-img" src="/api/epaper.jpg?{img_param}" alt="Water tank level graph">'

    # Graph range toggle: 6 hours (default), 12 hours, 24 hours, or 3 days.
    def _range_link(text, qs, active):
        style = ('color:#cdd8f0;font-weight:600;' if active else 'color:#7aa4d8;')
        return f'<a href="/water?{qs}" style="text-decoration:none;{style}">{text}</a>'
    range_html = (
        '<div style="font-size:0.82rem;color:#6a82b0;display:flex;gap:14px;'
        'justify-content:center;margin-top:-8px;">'
        + _range_link('6 hours',  'hours=6',  hours_arg == 6)
        + '<span>&bull;</span>'
        + _range_link('12 hours', 'hours=12', hours_arg == 12)
        + '<span>&bull;</span>'
        + _range_link('24 hours', 'hours=24', hours_arg == 24)
        + '<span>&bull;</span>'
        + _range_link('3 days',   'days=3',   hours_arg == 72)
        + '</div>'
    )
    if is_authed():     # logged-in owner: link to the dashboard (works via Cloudflare too)
        img_inner   = f'<a href="{dashboard_url}">{img_tag}</a>'
        extra_links = (
            '\n    <span>&bull;</span>'
            '\n    <a href="/dashboard">Dashboard</a>'
        )
    else:
        img_inner   = img_tag
        extra_links = ''
    img_html = f'<div class="img-wrap">{img_inner}<div class="spinner" id="tank-spinner"></div></div>'

    back = '/water'

    controls_html = ''
    ctrl_cfg = None
    if SECRET_BYPASS_ON_TOKEN:
        relay_status = get_all_relay_status()
        bypass_on    = relay_status.get('bypass') == 'ON'
        override_on  = relay_status.get('supply_override') == 'ON'

        btn_active  = 'background:#f44336;border-color:#f44336;color:#fff;'
        btn_warning = 'background:#ff9800;border-color:#ff9800;color:#fff;'
        btn_base    = 'display:inline-block;padding:8px 16px;border:1px solid #7aa4d8;border-radius:6px;color:#7aa4d8;text-decoration:none;font-size:0.9rem;'

        if bypass_on:
            bypass_btn = f'<a id="btn-bypass" href="/control/{SECRET_BYPASS_OFF_TOKEN}?back={back}" style="{btn_base}{btn_active}">&#9679; Bypass Filters/Dosatron: ON</a>'
        else:
            bypass_btn = f'<a id="btn-bypass" href="/control/{SECRET_BYPASS_ON_TOKEN}?back={back}" style="{btn_base}">&#9675; Bypass Filters/Dosatron: OFF</a>'

        if override_on:
            override_btn = f'<a id="btn-override" href="/control/{SECRET_OVERRIDE_OFF_TOKEN}?back={back}" style="{btn_base}{btn_warning}">&#9679; Force Fill Tank Valve Open: ON</a>'
        else:
            override_btn = f'<a id="btn-override" href="/control/{SECRET_OVERRIDE_ON_TOKEN}?back={back}" style="{btn_base}">&#9675; Force Fill Tank Valve Open: OFF</a>'

        purge_btn       = f'<a href="/control/{SECRET_PURGE_TOKEN}?back={back}" style="{btn_base}" onclick="return confirm(\'Trigger a purge cycle?\')">&#9881; Purge now</a>'
        # Purge with pressure: schedule for the next pump cycle (+15s); toggles to
        # a cancel button while one is pending — same as the dashboard.
        if PURGE_PENDING_FILE.exists():
            purge_next_btn = f'<a id="btn-purgenext" href="/control/{SECRET_PURGE_CANCEL_NEXT_TOKEN}?back={back}" style="{btn_base}{btn_warning}">&#9881; Purge pending &mdash; cancel?</a>'
        else:
            purge_next_btn = f'<a id="btn-purgenext" href="/control/{SECRET_PURGE_NEXT_TOKEN}?back={back}" style="{btn_base}" onclick="return confirm(\'Schedule purge for next pump cycle (+15s)?\')">&#9881; Purge w/ pressure</a>'
        test_filter_btn = f'<a href="/control/{SECRET_TEST_FILTER_TOKEN}?back={back}" style="{btn_base}" title="Runs water through the filters + dosatron on demand (Override ON so the pump pushes water, Bypass OFF so it flows through the filter). For inspecting the filter/dosatron — turn Override off when done." onclick="return confirm(\'Start test filter mode? This turns Override ON and Bypass OFF.\')">&#128308; Test Filter</a>'

        float_state = read_float_sensor()
        if float_state == FLOAT_STATE_CALLING:
            tank_valve_html = '<div id="tank-valve" style="color:#ff9800;font-size:0.9rem;text-align:center;">&#9654; Fill Tank Valve: OPEN (tank calling for water)</div>'
        else:
            tank_valve_html = '<div id="tank-valve" style="color:#ff9800;font-size:0.9rem;text-align:center;">&#9679; Fill Tank Valve: CLOSED (tank full)</div>'

        controls_html = f'{tank_valve_html}<div style="display:flex;gap:10px;flex-wrap:wrap;justify-content:center;margin-top:8px;">{bypass_btn}{override_btn}{purge_btn}{purge_next_btn}{test_filter_btn}</div>'

        # Config for the client to re-sync button state on each poll (so a change
        # made from another device shows here within the poll interval).
        ctrl_cfg = {
            'base':       btn_base,
            'active':     btn_base + btn_active,
            'warning':    btn_base + btn_warning,
            'bypassOn':   f'/control/{SECRET_BYPASS_ON_TOKEN}?back={back}',
            'bypassOff':  f'/control/{SECRET_BYPASS_OFF_TOKEN}?back={back}',
            'ovrOn':      f'/control/{SECRET_OVERRIDE_ON_TOKEN}?back={back}',
            'ovrOff':     f'/control/{SECRET_OVERRIDE_OFF_TOKEN}?back={back}',
            'purgeNext':  f'/control/{SECRET_PURGE_NEXT_TOKEN}?back={back}',
            'purgeCancel': f'/control/{SECRET_PURGE_CANCEL_NEXT_TOKEN}?back={back}',
        }

    # Maintenance sharing: owner can let logged-out visitors see this full view.
    _m = maint_state()
    if is_authed():
        from datetime import datetime as _dt
        _since = (' since ' + _dt.fromtimestamp(_m['since']).strftime('%a %-I:%M %p')) if _m['enabled'] and _m['since'] else ''
        maint_html = (
            '<div class="card" style="font-size:0.88rem;text-align:center;">'
            + ('<div style="color:#ff9800;margin-bottom:8px;">&#9888; Maintenance access is ON' + _since
               + ' &mdash; anyone with this link can see everything here and use the controls.</div>'
               if _m['enabled'] else
               '<div style="color:#8fb3e8;margin-bottom:8px;">Maintenance access is off &mdash; logged-out visitors see the public view.</div>')
            + '<button id="maint-btn" style="padding:8px 16px;border-radius:6px;border:1px solid #7aa4d8;'
              'background:' + ('#ff9800' if _m['enabled'] else 'transparent') + ';color:' + ('#fff' if _m['enabled'] else '#7aa4d8') + ';font:inherit;cursor:pointer;">'
            + ('Turn off maintenance access' if _m['enabled'] else 'Share full view without login (maintenance)')
            + '</button> <a href="/logout" style="color:#6a82b0;margin-left:12px;">Sign out</a></div>'
            '<script>document.getElementById("maint-btn").onclick=async()=>{'
            'const on=' + ('false' if _m['enabled'] else 'true') + ';'
            'if(on&&!confirm("Anyone with this page link will be able to see all data and operate the valves until you turn this off. Continue?"))return;'
            'const r=await fetch("/api/maintenance_access",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({enabled:on})});'
            'if(r.ok)location.reload();else alert("Failed ("+r.status+")")};</script>')
    elif _m['enabled']:
        maint_html = '<div style="font-size:0.8rem;color:#ff9800;text-align:center;">Maintenance access is on.</div>'
    else:
        maint_html = ''

    # Ring camera: shown to anyone who can see this full view (login or maintenance).
    ring_html = (
        '<div class="card" style="text-align:center;">'
        '<div style="font-size:0.8rem;color:#8fb3e8;margin-bottom:6px;">Ring camera (snapshot, refreshes every minute)</div>'
        '<img id="ring-img" src="/api/ring.jpg?_t=' + str(_ts) + '" alt="Ring camera snapshot" '
        'style="width:100%;border-radius:6px;display:block;" '
        'onerror="this.alt=\'Ring snapshot unavailable\';this.style.minHeight=\'60px\'">'
        '</div>'
        '<script>setInterval(function(){document.getElementById("ring-img").src="/api/ring.jpg?_t="+Date.now()},60000);</script>')

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Water Status &mdash; onblackberryhill.com</title>
  <link rel="icon" type="image/svg+xml" href='data:image/svg+xml,<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><path d="M16 2C16 2 6 14 6 21a10 10 0 0 0 20 0C26 14 16 2 16 2z" fill="%231e90ff"/><path d="M11 20c0-3 2-5 4-7" stroke="white" stroke-width="1.5" fill="none" stroke-linecap="round" opacity="0.5"/></svg>'>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      background: #1a2440;
      color: #cdd8f0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      display: flex;
      flex-direction: column;
      align-items: center;
      min-height: 100vh;
      padding: 24px 16px;
      gap: 20px;
    }}
    h1 {{
      font-size: 1.2rem;
      font-weight: 600;
      letter-spacing: 0.04em;
      color: #8fb3e8;
      text-transform: uppercase;
    }}
    .card {{
      background: #243060;
      border-radius: 12px;
      padding: 12px;
      max-width: 640px;
      width: 100%;
      box-shadow: 0 4px 24px rgba(0,0,0,0.4);
    }}
    /* Reserve the graph's box before the JPEG loads so text below doesn't jump.
       The e-paper JPEG renders at a fixed 1000x488. */
    .img-wrap {{
      position: relative;
      width: 100%;
      aspect-ratio: 1000 / 488;
      border-radius: 6px;
      overflow: hidden;
    }}
    .card img {{
      width: 100%;
      height: 100%;
      object-fit: contain;
      border-radius: 6px;
      display: block;
    }}
    .img-wrap a {{ display: block; width: 100%; height: 100%; }}
    .spinner {{
      position: absolute;
      top: 50%;
      left: 50%;
      width: 40px;
      height: 40px;
      margin: -20px 0 0 -20px;
      border: 4px solid rgba(143,179,232,0.25);
      border-top-color: #8fb3e8;
      border-radius: 50%;
      animation: spin 0.8s linear infinite;
      pointer-events: none;
    }}
    .spinner.hidden {{ display: none; }}
    @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
    .flow-card {{
      background: #1e2d54;
      border-radius: 12px;
      padding: 14px 18px;
      max-width: 640px;
      width: 100%;
      box-shadow: 0 2px 12px rgba(0,0,0,0.3);
      font-size: 0.9rem;
    }}
    .flow-row {{
      display: grid;
      grid-template-columns: 14px 150px 1fr;
      align-items: center;
      column-gap: 10px;
      margin-bottom: 6px;
    }}
    .flow-row:last-child {{ margin-bottom: 0; }}
    .flow-dot {{
      width: 10px; height: 10px;
      border-radius: 50%;
      background: #444;
      justify-self: center;
    }}
    .flow-dot.on  {{ background: #1e90ff; box-shadow: 0 0 6px #1e90ff; }}
    .flow-dot.off {{ background: #4a5568; }}
    .flow-label {{ color: #8fb3e8; }}
    .flow-value {{ color: #cdd8f0; font-weight: 500; text-align: left; }}
    .flow-ts {{ font-size: 0.75rem; color: #4a6080; margin-top: 8px; }}
    .fills-card {{
      background: #1e2d54; border-radius: 12px; padding: 12px 14px;
      max-width: 900px; width: 100%; box-shadow: 0 2px 12px rgba(0,0,0,0.3);
      font-size: 0.8rem; overflow-x: auto;
    }}
    .fills-card h3 {{ margin: 0 0 8px; font-size: 0.9rem; color: #8fb3e8; font-weight: 600; }}
    .fills-card table {{ border-collapse: collapse; width: 100%; white-space: nowrap; }}
    .fills-card th {{ color: #8fb3e8; font-weight: 500; text-align: right; padding: 2px 8px; }}
    .fills-card td {{ color: #cdd8f0; text-align: right; padding: 2px 8px; border-top: 1px solid #2c3e6b; }}
    .fills-card th:first-child, .fills-card td:first-child {{ text-align: left; }}
    .fills-card .k-dosatron {{ color: #7fd4a0; }}
    .fills-card .k-bypass {{ color: #ffb74d; }}
    .fills-card .k-filter {{ color: #7aa4d8; }}
    .fills-card .k-mixed {{ color: #ce93d8; }}
    .fills-card .up   {{ color: #7fd4a0; }}
    .fills-card .down {{ color: #ef5350; }}
    .links {{
      font-size: 0.82rem;
      color: #6a82b0;
      text-align: center;
      display: flex;
      gap: 16px;
      flex-wrap: wrap;
      justify-content: center;
    }}
    .links a {{ color: #7aa4d8; text-decoration: none; }}
    .links a:hover {{ text-decoration: underline; }}
    .win-link {{ color: #7aa4d8; }}
    .win-link.active {{ color: #cdd8f0; font-weight: 600; }}
    {dosatron_links_css}
  </style>
</head>
<body>
  <h1>Water Tank &mdash; onblackberryhill.com</h1>
  <div class="card">
    {img_html}
  </div>
  {range_html}
  <div class="flow-card" id="flow-card">
    <div class="flow-row">
      <div class="flow-dot" id="flow-dot"></div>
      <span class="flow-label">Flow:</span>
      <span class="flow-value" id="flow-status-text">&mdash;</span>
    </div>
    <div class="flow-row" id="flow-gpm-row" style="display:none">
      <div style="width:10px"></div>
      <span class="flow-label" id="flow-gpm-label">Est. GPM (60s):</span>
      <span class="flow-value" id="flow-gpm-text">&mdash;</span>
    </div>
    <div class="flow-row" id="flow-puff-row" style="display:none">
      <div style="width:10px"></div>
      <span class="flow-label">Puffs:</span>
      <span class="flow-value" id="flow-puff-text">&mdash;</span>
    </div>
    <div class="flow-row" id="flow-since-row" style="display:none">
      <div style="width:10px"></div>
      <span class="flow-label" id="flow-since-label">Since calling:</span>
      <span class="flow-value" id="flow-since-text">&mdash;</span>
    </div>
    <div class="flow-row" style="font-size:0.78rem;">
      <div></div>
      <span class="flow-label">Window:</span>
      <span class="flow-value" style="display:flex;gap:12px;flex-wrap:wrap;">
        <a href="#" class="win-link active" data-win="calling" style="text-decoration:none;">Since calling</a>
        <a href="#" class="win-link" data-win="6h" style="text-decoration:none;">6h</a>
        <a href="#" class="win-link" data-win="12h" style="text-decoration:none;">12h</a>
        <a href="#" class="win-link" data-win="today" style="text-decoration:none;">Today</a>
      </span>
    </div>
    <div class="flow-row" id="flow-duty-row" style="display:none">
      <div style="width:10px"></div>
      <span class="flow-label" id="flow-duty-label">Receiving water:</span>
      <span class="flow-value" id="flow-duty-text">&mdash;</span>
    </div>
    <div class="flow-row" id="flow-dosatron-row" style="display:none">
      <div style="width:10px"></div>
      <span class="flow-label">Dosatron water:</span>
      <span class="flow-value" id="flow-dosatron-text">&mdash;</span>
    </div>
    <div class="flow-row" id="flow-bypassgal-row" style="display:none">
      <div style="width:10px"></div>
      <span class="flow-label" id="flow-bypassgal-label">Bypass water:</span>
      <span class="flow-value" id="flow-bypassgal-text">&mdash;</span>
    </div>
    <div class="flow-row" id="flow-used-row" style="display:none">
      <div style="width:10px"></div>
      <span class="flow-label">House used:</span>
      <span class="flow-value" id="flow-used-text">&mdash;</span>
    </div>
    <div class="flow-row" id="flow-ppm-row" style="display:none">
      <div style="width:10px"></div>
      <span class="flow-label" title="Rough, unvalidated model — treat as an order-of-magnitude guide, not a precise reading">Est. chlorine (rough):</span>
      <span class="flow-value" id="flow-ppm-text">&mdash;</span>
    </div>
    <div class="flow-row" id="flow-dose-row" style="display:none">
      <div style="width:10px"></div>
      <span class="flow-label" title="Fluid ounces of 12% sodium hypochlorite to pour into the tank to reach each target, based on the rough estimate above and the current tank volume">12% chlorine to add:</span>
      <span class="flow-value" id="flow-dose-text">&mdash;</span>
    </div>
    <div class="flow-row" id="flow-log-row">
      <div></div>
      <span class="flow-label" style="grid-column: 2 / -1;"><a href="#" id="cl-log-toggle" style="color:#1976d2;text-decoration:none">+ Log a chlorine pour</a></span>
    </div>
    <div id="cl-log-form" style="display:none;margin:6px 0 10px 10px;padding:8px;background:#f5f5f5;border-radius:4px;font-size:13px;max-width:420px">
      <div style="margin-bottom:6px">
        <input id="cl-amt" type="number" step="0.1" min="0" placeholder="amount" style="width:80px">
        <select id="cl-unit"><option value="floz">fl oz</option><option value="cups">cups</option></select>
        of
        <input id="cl-pct" type="number" step="0.5" min="0" max="100" value="12" style="width:55px">%
      </div>
      <div style="margin-bottom:6px">
        poured <input id="cl-ago" type="number" step="0.5" min="0" value="0" style="width:55px"> hours ago
      </div>
      <div style="margin-bottom:6px">
        <input id="cl-note" type="text" placeholder="who poured it / why" style="width:96%">
      </div>
      <button id="cl-submit" type="button">Record pour</button>
      <span id="cl-result" style="margin-left:8px"></span>
      <div style="margin-top:6px;font-size:11px;color:#666">Steps the running estimate up. Auth required.</div>
    </div>
    <div class="flow-row" id="flow-eta-row" style="display:none">
      <div style="width:10px"></div>
      <span class="flow-label">Full (1450):</span>
      <span class="flow-value" id="flow-eta-text">&mdash;</span>
    </div>
    <div class="flow-row" id="flow-tank-row" style="display:none">
      <div style="width:10px"></div>
      <span class="flow-label" id="flow-tank-label">Tank level:</span>
      <span class="flow-value" id="flow-tank-text">&mdash;</span>
    </div>
    <div class="flow-row" id="flow-sensor-row" style="display:none">
      <div style="width:10px"></div>
      <span class="flow-label">Last sensor:</span>
      <span class="flow-value" id="flow-sensor-text">&mdash;</span>
    </div>
    <div class="flow-ts" id="flow-updated"></div>
  </div>
  <div class="fills-card" id="fills-card">
    <h3>Fills, last <span id="fills-span">3 days</span>
      <span style="float:right;font-weight:400">
        <a href="#" class="fills-range" data-h="72" style="color:#7aa4d8;margin-right:10px">3 days</a>
        <a href="#" class="fills-range" data-h="168" style="color:#7aa4d8;margin-right:10px">1 week</a>
        <a href="#" class="fills-range" data-h="720" style="color:#7aa4d8;margin-right:10px">1 month</a>
        <a href="#" class="fills-range" data-h="2880" style="color:#7aa4d8">4 months</a>
      </span></h3>
    <table>
      <thead><tr>
        <th id="fills-when">Start</th><th>Gal out</th><th>Gal in</th><th>Type</th><th>Duration</th><th>GPM</th><th>Audio</th><th>Hz</th>
        <th>Tank gal</th><th>ppm</th><th>Purge</th><th>Cars</th>
      </tr></thead>
      <tbody id="fills-body"><tr><td colspan="12">Loading&hellip;</td></tr></tbody>
    </table>
    <div class="flow-ts" id="fills-rate"></div>
    <div class="flow-ts">GPM = gallons &divide; duration, so it's rough (bypass GPM is the assumed/calibrated rate; dosatron includes idle time in the pressure window). Gallons are estimates (clicks &times; gal/click; bypass flow time &times; GPM; filter-only: pressure-HIGH time while filling &times; assumed GPM). Tank: sensor readings before and after the fill, ~ = estimate. Gal out = gal in minus tank gain (needs real tank readings before and after), 0 if the tank didn't move. The sensor moves in ~13 gal steps. * = includes a manual correction. <span style="color:#ffe135">Yellow</span> = a reading that went up one step and came back, so the rise (and any Gal out from it) probably didn't happen. ppm is the rough model.</div>
  </div>
  {controls_html}
  {maint_html}
  {ring_html}
  <div class="links">
    <a href="/timelapse">Timelapse</a>
    <span>&bull;</span>
    <a href="/water">Public view</a>
    <span>&bull;</span>
    <a href="https://onblackberryhill.com/weather">Weather</a>{extra_links}
  </div>
  <script>
    const IMG_BASE = {json.dumps(img_base)};
    const CTRL = {json.dumps(ctrl_cfg)};
    let _lastFlowing = false;
    let _imgTimer = null;
    let _dataWin = 'calling';

    document.querySelectorAll('.win-link').forEach(a => {{
      a.addEventListener('click', (e) => {{
        e.preventDefault();
        _dataWin = a.dataset.win;
        document.querySelectorAll('.win-link').forEach(x => x.classList.toggle('active', x === a));
        updateFlow();
      }});
    }});

    // Re-sync the control buttons from live state each poll, so a change made
    // from another device (or the pump itself) shows here within the interval.
    function applyControlState(d) {{
      if (!CTRL) return;
      const setToggle = (id, on, onUrl, offUrl, onLabel, offLabel, onStyle) => {{
        const el = document.getElementById(id);
        if (!el) return;
        el.setAttribute('href', on ? onUrl : offUrl);
        el.setAttribute('style', on ? onStyle : CTRL.base);
        el.innerHTML = on ? onLabel : offLabel;
      }};
      setToggle('btn-bypass', d.bypass_on, CTRL.bypassOff, CTRL.bypassOn,
        '&#9679; Bypass Filters/Dosatron: ON', '&#9675; Bypass Filters/Dosatron: OFF', CTRL.active);
      setToggle('btn-override', d.override_on, CTRL.ovrOff, CTRL.ovrOn,
        '&#9679; Force Fill Tank Valve Open: ON', '&#9675; Force Fill Tank Valve Open: OFF', CTRL.warning);

      const pn = document.getElementById('btn-purgenext');
      if (pn) {{
        if (d.purge_pending) {{
          pn.setAttribute('href', CTRL.purgeCancel);
          pn.setAttribute('style', CTRL.warning);
          pn.onclick = null;
          pn.innerHTML = '&#9881; Purge pending &mdash; cancel?';
        }} else {{
          pn.setAttribute('href', CTRL.purgeNext);
          pn.setAttribute('style', CTRL.base);
          pn.onclick = (e) => {{ if (!confirm('Schedule purge for next pump cycle (+15s)?')) e.preventDefault(); }};
          pn.innerHTML = '&#9881; Purge w/ pressure';
        }}
      }}

      const tv = document.getElementById('tank-valve');
      if (tv) {{
        tv.innerHTML = d.float_calling
          ? '&#9654; Fill Tank Valve: OPEN (tank calling for water)'
          : '&#9679; Fill Tank Valve: CLOSED (tank full)';
      }}
    }}

    function showSpinner(on) {{
      const sp = document.getElementById('tank-spinner');
      if (sp) sp.classList.toggle('hidden', !on);
    }}

    function refreshImage() {{
      const img = document.getElementById('tank-img');
      if (!img) return;
      showSpinner(true);
      img.src = IMG_BASE + '&_t=' + Math.floor(Date.now() / 1000);
    }}

    (function initImg() {{
      const img = document.getElementById('tank-img');
      if (!img) return;
      img.addEventListener('load',  () => showSpinner(false));
      img.addEventListener('error', () => showSpinner(false));
      // If it was cached and already complete, hide immediately.
      if (img.complete && img.naturalWidth > 0) showSpinner(false);
    }})();

    function scheduleImg(flowing) {{
      if (_imgTimer) clearTimeout(_imgTimer);
      const delay = flowing ? 30000 : 120000;
      _imgTimer = setTimeout(() => {{ refreshImage(); scheduleImg(_lastFlowing); }}, delay);
    }}

    function updateFlow() {{
      fetch('/api/flow_status?win=' + encodeURIComponent(_dataWin))
        .then(r => r.json())
        .then(d => {{
          applyControlState(d);
          const flowing   = !!d.is_flowing;
          const dot       = document.getElementById('flow-dot');
          const statusEl  = document.getElementById('flow-status-text');
          const gpmRow    = document.getElementById('flow-gpm-row');
          const sinceRow  = document.getElementById('flow-since-row');
          const sinceLabel = document.getElementById('flow-since-label');
          const sinceEl   = document.getElementById('flow-since-text');
          const dutyRow   = document.getElementById('flow-duty-row');
          const gpmEl     = document.getElementById('flow-gpm-text');
          const dutyEl    = document.getElementById('flow-duty-text');
          const dosRow    = document.getElementById('flow-dosatron-row');
          const dosEl     = document.getElementById('flow-dosatron-text');
          const bypGalRow = document.getElementById('flow-bypassgal-row');
          const bypGalEl  = document.getElementById('flow-bypassgal-text');
          const tankRow   = document.getElementById('flow-tank-row');
          const tankEl    = document.getElementById('flow-tank-text');
          const updEl     = document.getElementById('flow-updated');

          dot.className = 'flow-dot ' + (flowing ? 'on' : 'off');

          if (flowing) {{
            const mode = d.mode === 'bypass' ? ' (bypass)' : (d.mode === 'filter_only' ? ' (filter only)' : '');
            statusEl.textContent = 'Flowing' + mode;
          }} else if (!d.float_calling) {{
            statusEl.textContent = 'Not filling (tank full)';
          }} else if (d.last_click_age_s !== null && d.last_click_age_s !== undefined) {{
            const ago = d.last_click_age_s < 120
              ? d.last_click_age_s + 's ago'
              : Math.round(d.last_click_age_s / 60) + 'm ago';
            let s = 'Filling, between puffs (last flow ' + ago;
            if (d.last_flow_gallons !== null && d.last_flow_gallons !== undefined) {{
              s += ', ' + d.last_flow_gallons + ' gal';
              if (d.last_flow_clicks !== null && d.last_flow_clicks !== undefined) {{
                s += ' / ' + d.last_flow_clicks + ' clicks';
              }}
            }}
            statusEl.textContent = s + ')';
          }} else {{
            statusEl.textContent = 'Calling for water (no flow detected yet)';
          }}

          const fmtDur = (s) => {{
            if (s === null || s === undefined) return '';
            if (s < 60) return s + 's';
            const m = Math.floor(s / 60), sec = s % 60;
            if (m < 60) return sec ? (m + 'm ' + sec + 's') : (m + 'm');
            const h = Math.floor(m / 60), mm = m % 60;
            return mm ? (h + 'h ' + mm + 'm') : (h + 'h');
          }};

          // H:MM duration, e.g. 5025s -> "1:24"
          const fmtHM = (s) => {{
            if (s === null || s === undefined) return '';
            const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
            return h + ':' + String(m).padStart(2, '0');
          }};

          // Full h/m/s duration, e.g. 4350s -> "1h 12m 30s"
          const fmtHMS = (s) => {{
            if (s === null || s === undefined) return '';
            s = Math.round(s);
            const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
            const parts = [];
            if (h) parts.push(h + 'h');
            if (m) parts.push(m + 'm');
            if (sec || !parts.length) parts.push(sec + 's');
            return parts.join(' ');
          }};

          // GPM: live rate while flowing; else puff-flow rate; else last fill avg.
          // Bypass mode: flow *timing* is measured (audio); the rate is either
          // still the owner's assumed constant or, once enough clean-session
          // data has accumulated, a calibrated rate from real tank readings
          // (monitor.bypass_calibration) — label whichever it currently is.
          const isBypass = d.mode === 'bypass' || d.mode === 'filter_only';
          const flowName = d.mode === 'filter_only' ? 'Filter' : 'Bypass';
          const bypassGpmTag = flowName + (d.bypass_gpm_calibrated ? ' GPM (calibrated):' : ' GPM (assumed):');
          document.getElementById('flow-bypassgal-label').textContent =
            d.mode === 'filter_only' ? 'Filtered water:' : 'Bypass water:';
          const gpmLabel = document.getElementById('flow-gpm-label');
          if (d.gpm !== null && d.gpm !== undefined) {{
            gpmRow.style.display = '';
            gpmLabel.textContent = isBypass ? bypassGpmTag : 'Est. GPM (60s):';
            gpmEl.textContent = d.gpm.toFixed(2) + ' gal/min';
          }} else if (d.puff_gpm !== null && d.puff_gpm !== undefined) {{
            gpmRow.style.display = '';
            gpmLabel.textContent = isBypass ? bypassGpmTag : 'Puff GPM:';
            gpmEl.textContent = d.puff_gpm.toFixed(2) + ' gal/min';
          }} else if (d.last_gpm !== null && d.last_gpm !== undefined) {{
            gpmRow.style.display = '';
            gpmLabel.textContent = 'Last fill GPM:';
            gpmEl.textContent = d.last_gpm.toFixed(2) + ' gal/min';
          }} else {{
            gpmRow.style.display = 'none';
          }}

          // Puff cadence (well-recovery cycling): avg on-time and gap between.
          // In bypass mode these are FFT-detected flow cycles, not dosatron clicks.
          const puffRow = document.getElementById('flow-puff-row');
          const puffEl  = document.getElementById('flow-puff-text');
          if (d.puff_count) {{
            puffRow.style.display = '';
            const unit = isBypass ? 'cycles' : 'puffs';
            puffEl.innerHTML = 'on ~' + fmtDur(d.puff_on_avg_s)
              + ', every ~' + fmtDur(d.puff_gap_avg_s)
              + ' (<a href="/dosatron?hours=6" target="_blank" style="color:#7aa4d8" title="Listen to the audio behind this count">'
              + d.puff_count + ' ' + unit + '/6h</a>)';
          }} else {{
            puffRow.style.display = 'none';
          }}

          // ETA to full (1450 gal) from the recent delivered rate
          const etaRow = document.getElementById('flow-eta-row');
          const etaEl  = document.getElementById('flow-eta-text');
          if (d.eta_full_ts) {{
            etaRow.style.display = '';
            const dt = new Date(d.eta_full_ts), n2 = new Date();
            let when = dt.toLocaleTimeString([], {{ hour: 'numeric', minute: '2-digit' }});
            if (dt.toDateString() !== n2.toDateString()) {{
              when = dt.toLocaleDateString([], {{ weekday: 'short' }}) + ' ' + when;
            }}
            const mins = Math.max(0, Math.round((dt - n2) / 60000));
            const rel  = mins >= 60
              ? ('in ' + Math.floor(mins / 60) + 'h ' + (mins % 60) + 'm')
              : ('in ' + mins + 'm');
            etaEl.textContent = '~' + when + ' (' + rel
              + (d.eta_full_gph ? ', ' + d.eta_full_gph + ' gph' : '') + ')';
          }} else {{
            etaRow.style.display = 'none';
          }}

          // Fill-window duration: "since calling" while still calling, or the
          // last completed fill once full. Resets whenever the float re-enters
          // CALLING (tank went full, or override dropped while not calling).
          if (d.duty_window_start_ts && d.duty_window_elapsed_s !== null
              && d.duty_window_elapsed_s !== undefined) {{
            sinceRow.style.display = '';
            const winLabels = {{
              'last fill': 'Last fill:',
              'past 6h':   'Past 6h:',
              'past 12h':  'Past 12h:',
              'today':     'Today:',
            }};
            sinceLabel.textContent = winLabels[d.duty_window_label] || 'Since calling:';
            const startDt = new Date(d.duty_window_start_ts);
            const startStr = startDt.toLocaleString([], {{
              month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'
            }});
            sinceEl.textContent = fmtHM(d.duty_window_elapsed_s) + ' (started ' + startStr + ')';
          }} else {{
            sinceRow.style.display = 'none';
          }}

          // Duty cycle: % of the window actively receiving water, from either source.
          if (d.duty_cycle_pct !== null && d.duty_cycle_pct !== undefined) {{
            dutyRow.style.display = '';
            dutyEl.textContent = d.duty_cycle_pct.toFixed(0) + '%';
          }} else {{
            dutyRow.style.display = 'none';
          }}

          // Dosatron and bypass water are shown separately — a single fill window
          // can span both if the mode switched partway through.
          if (d.duty_window_dosatron_gallons !== null && d.duty_window_dosatron_gallons !== undefined) {{
            dosRow.style.display = '';
            let v = d.duty_window_dosatron_gallons + ' gal';
            if (d.duty_window_dosatron_clicks !== null && d.duty_window_dosatron_clicks !== undefined) {{
              const dosLink = '/dosatron?start=' + encodeURIComponent(d.duty_window_start_ts || '')
                + '&end=' + encodeURIComponent(new Date().toISOString());
              let detail = d.duty_window_dosatron_clicks + ' clicks';
              if (d.duty_window_dosatron_seconds !== null && d.duty_window_dosatron_seconds !== undefined
                  && d.duty_window_dosatron_cycles) {{
                const avgS = d.duty_window_dosatron_seconds / d.duty_window_dosatron_cycles;
                detail += ', ' + fmtHMS(d.duty_window_dosatron_seconds) + ' over ' + d.duty_window_dosatron_cycles
                  + (d.duty_window_dosatron_cycles === 1 ? ' cycle' : ' cycles')
                  + ', avg ~' + fmtHMS(avgS);
              }}
              v += ' (<a href="' + dosLink + '" target="_blank" style="color:#7aa4d8" title="Listen to the clicks behind this count">'
                + detail + '</a>)';
            }}
            dosEl.innerHTML = v;
          }} else {{
            dosRow.style.display = 'none';
          }}

          if (d.duty_window_bypass_gallons !== null && d.duty_window_bypass_gallons !== undefined) {{
            bypGalRow.style.display = '';
            let bv = d.duty_window_bypass_gallons + ' gal';
            if (d.duty_window_bypass_seconds !== null && d.duty_window_bypass_seconds !== undefined
                && d.duty_window_bypass_cycles) {{
              const avgS = d.duty_window_bypass_seconds / d.duty_window_bypass_cycles;
              const bypLink = '/dosatron?start=' + encodeURIComponent(d.duty_window_start_ts || '')
                + '&end=' + encodeURIComponent(new Date().toISOString());
              bv += ' (<a href="' + bypLink + '" target="_blank" style="color:#7aa4d8" title="Listen to the flow recordings behind this">'
                + fmtHMS(d.duty_window_bypass_seconds) + ' over ' + d.duty_window_bypass_cycles
                + (d.duty_window_bypass_cycles === 1 ? ' cycle' : ' cycles')
                + ', avg ~' + fmtHMS(avgS) + '</a>)';
            }}
            bypGalEl.innerHTML = bv;
          }} else {{
            bypGalRow.style.display = 'none';
          }}

          // House usage over the window (received − tank level change)
          const usedRow = document.getElementById('flow-used-row');
          const usedEl  = document.getElementById('flow-used-text');
          if (d.house_used_gallons !== null && d.house_used_gallons !== undefined) {{
            usedRow.style.display = '';
            let uv = '~' + d.house_used_gallons + ' gal';
            // Flag when usage is outrunning what the well delivered
            if (d.duty_window_gallons !== null && d.duty_window_gallons !== undefined
                && d.house_used_gallons > d.duty_window_gallons + 2) {{
              uv += ' (> ' + d.duty_window_gallons + ' received)';
            }}
            usedEl.textContent = uv;
          }} else {{
            usedRow.style.display = 'none';
          }}

          // Est. chlorine ppm — always shown; declines during bypass, recovers
          // once the dosatron resumes (whole-tank estimate, not per-session).
          const ppmRow = document.getElementById('flow-ppm-row');
          const ppmEl  = document.getElementById('flow-ppm-text');
          if (d.chlorine_ppm_est !== null && d.chlorine_ppm_est !== undefined) {{
            ppmRow.style.display = '';
            let pv = '~' + d.chlorine_ppm_est.toFixed(1) + ' ppm?';
            if ((d.bypass_on || d.mode === 'filter_only') && d.bypass_gallons_delivered !== null && d.bypass_gallons_delivered !== undefined) {{
              pv += ' (' + d.bypass_gallons_delivered + (d.mode === 'filter_only' ? ' gal untreated delivered)' : ' gal bypass delivered)');
            }} else if (d.chlorine_est_age_min !== null && d.chlorine_est_age_min !== undefined) {{
              pv += ' (updated ' + (d.chlorine_est_age_min < 1 ? 'just now' : d.chlorine_est_age_min + 'm ago') + ')';
            }}
            ppmEl.textContent = pv;
            const doseRow = document.getElementById('flow-dose-row');
            const doseEl  = document.getElementById('flow-dose-text');
            const dz = d.chlorine_dose;
            if (dz && dz.floz_high !== null && dz.floz_high !== undefined) {{
              const cups = (n) => (n / 8).toFixed(1) + ' cup';
              let dv = dz.floz_high > 0
                ? '\u2192' + dz.target_high + ' ppm: ' + dz.floz_high.toFixed(0) + ' fl oz (' + cups(dz.floz_high) + ')'
                : '\u2192' + dz.target_high + ' ppm: none needed';
              if (dz.floz_low !== null && dz.floz_low !== undefined) {{
                dv += '  |  \u2192' + dz.target_low + ' ppm: ' + (dz.floz_low > 0
                  ? dz.floz_low.toFixed(0) + ' fl oz (' + cups(dz.floz_low) + ')'
                  : 'none needed');
              }}
              doseEl.textContent = dv;
              doseRow.style.display = '';
            }} else {{
              doseRow.style.display = 'none';
            }}
          }} else {{
            ppmRow.style.display = 'none';
            document.getElementById('flow-dose-row').style.display = 'none';
          }}

          // Tank level: while filling show the live estimate AND the sensor base it
          // builds on; when idle the estimate equals the sensor, so show one line.
          const tankLabel  = document.getElementById('flow-tank-label');
          const sensorRow  = document.getElementById('flow-sensor-row');
          const sensorEl   = document.getElementById('flow-sensor-text');
          const fmtAge = (m) => (m === null || m === undefined) ? ''
            : (m < 1 ? 'just now' : m + 'm ago');
          const fmtGalIn = (gal, inches) => gal + ' gal'
            + ((inches !== null && inches !== undefined) ? ' / ' + inches + ' in' : '');
          if (d.tank_gallons !== null && d.tank_gallons !== undefined) {{
            tankRow.style.display = '';
            if (d.tank_is_estimate) {{
              tankLabel.textContent = 'Est. level:';
              tankEl.textContent = '~' + fmtGalIn(d.tank_gallons, d.tank_inches) + ' (filling)';
              // second line: the sensor reading the estimate is built on
              if (d.tank_base_gallons !== null && d.tank_base_gallons !== undefined) {{
                sensorRow.style.display = '';
                const a = fmtAge(d.tank_base_age_min);
                sensorEl.textContent = fmtGalIn(d.tank_base_gallons, d.tank_base_inches) + (a ? ' (' + a + ')' : '');
              }} else {{
                sensorRow.style.display = 'none';
              }}
            }} else {{
              tankLabel.textContent = 'Tank level:';
              // when stopped, show when the tank was last actually read
              const age = (d.tank_base_age_min !== null && d.tank_base_age_min !== undefined)
                ? d.tank_base_age_min : d.tank_reading_age_min;
              const a = fmtAge(age);
              tankEl.textContent = fmtGalIn(d.tank_gallons, d.tank_inches) + (a ? ' (read ' + a + ')' : '');
              sensorRow.style.display = 'none';
            }}
          }} else {{
            tankRow.style.display = 'none';
            sensorRow.style.display = 'none';
          }}

          updEl.textContent = 'Updated ' + new Date().toLocaleTimeString();

          if (flowing !== _lastFlowing) {{
            _lastFlowing = flowing;
            scheduleImg(flowing);
          }}
        }})
        .catch(() => {{
          document.getElementById('flow-updated').textContent = 'Flow status unavailable';
        }});
    }}

    // ── manual chlorine pour logging ──────────────────────────────────────
    document.getElementById('cl-log-toggle').addEventListener('click', (e) => {{
      e.preventDefault();
      const f = document.getElementById('cl-log-form');
      const open = f.style.display === 'none';
      f.style.display = open ? '' : 'none';
      e.target.textContent = (open ? '\u2212' : '+') + ' Log a chlorine pour';
    }});

    document.getElementById('cl-submit').addEventListener('click', () => {{
      const btn = document.getElementById('cl-submit');
      const out = document.getElementById('cl-result');
      const amt = parseFloat(document.getElementById('cl-amt').value);
      if (!amt || amt <= 0) {{ out.style.color = '#c62828'; out.textContent = 'Enter an amount.'; return; }}
      btn.disabled = true; out.style.color = '#666'; out.textContent = 'Recording\u2026';
      fetch('/api/record_chlorine', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{
          amount:    amt,
          unit:      document.getElementById('cl-unit').value,
          percent:   document.getElementById('cl-pct').value,
          hours_ago: document.getElementById('cl-ago').value,
          note:      document.getElementById('cl-note').value
        }})
      }})
        .then(r => r.json().then(j => ({{ok: r.ok, j}})))
        .then(({{ok, j}}) => {{
          btn.disabled = false;
          if (!ok || !j.ok) {{
            out.style.color = '#c62828';
            out.textContent = j.error || 'Failed.';
            return;
          }}
          const rec = j.record;
          out.style.color = '#2e7d32';
          out.textContent = `Recorded: ${{rec.ppm_before.toFixed(1)}} \u2192 ${{rec.ppm_after.toFixed(1)}} ppm`;
          document.getElementById('cl-amt').value = '';
          document.getElementById('cl-note').value = '';
          updateFlow();
        }})
        .catch(() => {{
          btn.disabled = false;
          out.style.color = '#c62828';
          out.textContent = 'Request failed.';
        }});
    }});

    const fillsRanges = {{72: '3 days', 168: '1 week', 720: '1 month', 2880: '4 months'}};
    // ?fills=3d|1w|1m|4m picks the table range (bookmarkable); else the last choice.
    const fillsParams = {{'3d': 72, '1w': 168, '1m': 720, '4m': 2880}};
    let fillsHours = fillsParams[new URLSearchParams(location.search).get('fills')]
      || +localStorage.getItem('fillsHours');
    if (!fillsRanges[fillsHours]) fillsHours = 72;
    function showFillsRange() {{
      const key = Object.keys(fillsParams).find(k => fillsParams[k] === fillsHours);
      const url = new URL(location.href);
      url.searchParams.set('fills', key);
      history.replaceState(null, '', url);
      // Carry it through the graph's range links so they don't drop it.
      document.querySelectorAll('a[href^="/water?"]').forEach(a => {{
        const u = new URL(a.getAttribute('href'), location.origin);
        u.searchParams.set('fills', key);
        a.setAttribute('href', u.pathname + u.search);
      }});
      document.getElementById('fills-span').textContent = fillsRanges[fillsHours];
      document.getElementById('fills-when').textContent = fillsHours >= 720 ? 'Date' : 'Start';
      document.querySelectorAll('.fills-range').forEach(a => {{
        a.style.textDecoration = +a.dataset.h === fillsHours ? 'underline' : 'none';
      }});
    }}
    document.querySelectorAll('.fills-range').forEach(a => a.addEventListener('click', ev => {{
      ev.preventDefault();
      fillsHours = +a.dataset.h;
      localStorage.setItem('fillsHours', fillsHours);
      showFillsRange();
      updateFills();
    }}));
    showFillsRange();

    function updateFills() {{
      fetch('/api/fills?hours=' + fillsHours)
        .then(r => r.json())
        .then(d => {{
          if (d.hours !== fillsHours) return;   // a slower reply for another range
          const body = document.getElementById('fills-body');
          if (!d.fills.length) {{
            body.innerHTML = '<tr><td colspan="12">No fills in this period</td></tr>';
            return;
          }}
          const dash = '\u2014', arrow = ' \u2192 ';
          const mmss = s => {{
            if (s === null || s === undefined) return dash;
            s = Math.round(s);
            const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
            const p = n => String(n).padStart(2, '0');
            return h ? h + ':' + p(m) + ':' + p(sec) : m + ':' + p(sec);
          }};
          const v = x => (x === null || x === undefined) ? dash : x;
          // Days with more than one type get short names: byp+filt, byp+dos.
          const short = {{bypass: 'byp', dosatron: 'dos', filter: 'filt'}};
          const typeLabel = f => {{
            const parts = (f.kind_label || f.kind).split('+');
            return parts.length > 1 ? parts.map(k => short[k] || k).join('+') : parts[0];
          }};
          // Click count links to the pump-cycle recording; bypass-only fills (no clicks)
          // get a play glyph instead. Extra recordings in a merged fill follow as +2, +3...
          const listen = f => {{
            const audioOnly = d.daily || f.kind === 'bypass' || f.kind === 'filter';
            const label = audioOnly ? '\u25B6' : f.clicks;
            if (!f.audio.length) return audioOnly ? dash : label;
            return f.audio.map((u, j) =>
              '<a href="' + u + '" target="_blank" style="color:inherit">' + (j === 0 ? label : '+' + (j + 1)) + '</a>'
            ).join(' ');
          }};
          const trend = (a, b) => (a === null || b === null || a === b) ? '' : (b > a ? ' class="up"' : ' class="down"');
          document.getElementById('fills-rate').textContent = d.rate_note || '';
          body.innerHTML = d.fills.map((f, i) => {{
            const t = new Date(f.start_ts);
            let when;
            if (d.daily) {{
              const [, mo, dd] = f.date.split('-');
              when = +mo + '/' + +dd + (f.occupied ? '/occ' : '') + (f.backflush ? '/b' : '');
            }} else {{
              when = t.toLocaleDateString('en-US', {{weekday: 'short'}}) + ', '
                + (t.getMonth() + 1) + '/' + t.getDate() + ' '
                + t.toLocaleTimeString('en-US', {{hour: 'numeric', minute: '2-digit'}});
            }}
            const sus = f.tank_suspect ? ' style="color:#ffe135"' : '';
            const afterVal = f.tank_after !== null ? f.tank_after : f.tank_guess;
            const tankBefore = f.tank_before !== null ? f.tank_before : dash;
            const after = f.tank_after !== null ? f.tank_after
              : (f.tank_guess !== null ? '~' + f.tank_guess : dash);
            const gal = f.kind === 'mixed' && !d.daily
              ? f.gallons_in + ' (' + f.dosatron_gallons + ' + ' + f.bypass_gallons + ')'
              : f.gallons_in;
            return '<tr><td>' + when + '</td>'
              + '<td' + sus + '>' + (f.house_gallons === null || f.house_gallons === undefined ? dash : '~' + f.house_gallons) + (f.adjusted ? '*' : '') + '</td>'
              + '<td' + trend(f.house_gallons === undefined || f.tank_flat || f.tank_suspect ? null : f.house_gallons, f.gallons_in) + '>' + gal + '</td>'
              + '<td class="k-' + f.kind + '">' + typeLabel(f) + '</td>'
              + '<td>' + mmss(f.flow_seconds) + '</td>'
              + '<td>' + (f.gpm === null ? dash : f.gpm.toFixed(1)) + '</td>'
              + '<td>' + listen(f) + '</td>'
              + '<td>' + v(f.peak_hz) + '</td>'
              + '<td' + trend(f.tank_before, afterVal) + sus + '>' + tankBefore + arrow + after + '</td>'
              + '<td' + trend(f.ppm_before, f.ppm_after) + '>' + v(f.ppm_before) + arrow + v(f.ppm_after) + '</td>'
              + '<td>' + (f.purge ? 'yes' : '') + '</td>'
              + '<td>' + v(f.cars) + '</td></tr>';
          }}).join('');
        }})
        .catch(() => {{}});
    }}

    updateFlow();
    setInterval(updateFlow, 10000);
    updateFills();
    setInterval(updateFills, 60000);
    scheduleImg(false);
  </script>
</body>
</html>"""

    resp = Response(html, mimetype='text/html')
    resp.headers['Cache-Control'] = 'no-store'
    return resp
