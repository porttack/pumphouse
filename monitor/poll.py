"""
Simplified event-based polling loop
"""
import csv
import json
import os
import shutil
import threading
import time
from collections import deque
from datetime import datetime, timedelta
import signal

from monitor.config import (
    RESERVATIONS_FILE,
    POLL_INTERVAL, TANK_POLL_INTERVAL, SNAPSHOT_INTERVAL,
    RESIDUAL_PRESSURE_SECONDS, SECONDS_PER_GALLON,
    ENABLE_PURGE, MIN_PURGE_INTERVAL, ENABLE_DAILY_PURGE, DAILY_PURGE_HOUR,
    ENABLE_OVERRIDE_SHUTOFF, OVERRIDE_SHUTOFF_THRESHOLD,
    OVERRIDE_DOSATRON_SHUTOFF_ENABLED, OVERRIDE_DOSATRON_SHUTOFF_GALLONS, OVERRIDE_DOSATRON_RUNNING_ESTIMATE,
    DOS_ESTIMATE_FILE,
    OVERRIDE_ON_THRESHOLD,
    NOTIFY_OVERRIDE_SHUTOFF, NOTIFY_WELL_RECOVERY_THRESHOLD,
    NOTIFY_WELL_RECOVERY_STAGNATION_HOURS,
    NOTIFY_HIGH_PRESSURE_ENABLED, NOTIFY_HIGH_PRESSURE_USE_EMAIL,
    NOTIFY_PRESSURE_LOW_ENABLED, NOTIFY_PRESSURE_LOW_REQUIRES_FLOAT_CALLING, PRESSURE_LOW_WATCH_FILE,
    OVERRIDE_MANUAL_OFF_FILE, OVERRIDE_FILL_TARGET_FILE,
    BYPASS_CYCLE_FILE, BYPASS_TIMER_FILE,
    NOTIFY_TANK_OUTAGE_ENABLED, NOTIFY_TANK_OUTAGE_THRESHOLD_MINUTES,
    NOTIFY_TANK_LEVEL_MIN_INCREASE,
    DASHBOARD_URL,
    ENABLE_DAILY_STATUS_EMAIL, DAILY_STATUS_EMAIL_TIME, DAILY_STATUS_EMAIL_CHART_HOURS,
    ENABLE_CHECKOUT_REMINDER, CHECKOUT_REMINDER_TIME,
    MAX_TANK_FETCH_FAILURES,
    ENABLE_AMBIENT_WEATHER, AMBIENT_WEATHER_POLL_INTERVAL,
    AMBIENT_WEATHER_API_KEY, AMBIENT_WEATHER_APPLICATION_KEY, AMBIENT_WEATHER_MAC_ADDRESS,
    PURGE_PENDING_FILE,
    NOTIFY_VEHICLE_DETECTED,
)
from monitor.gpio_helpers import (
    read_pressure, read_float_sensor,
    FLOAT_STATE_FULL, FLOAT_STATE_CALLING
)
from monitor.tank import get_tank_data
from monitor.ambient_weather import get_weather_data
from monitor.pumphouse_temp import read_pumphouse_temp
from monitor.logger import log_event, log_snapshot
from monitor.filter_flow import flow_gpm, removed_unix
from monitor.chlorine import update_chlorine_ppm_estimate
from monitor.bypass_calibration import (
    record_snapshot as _record_bypass_calibration,
    get_calibrated_bypass_gpm as _get_calibrated_bypass_gpm,
)
try:
    from monitor.dosatron import (
        count_clicks as _count_dosatron_clicks,
        GALLONS_PER_CLICK as _DOSATRON_GPK,
        fill_summary_note as _fill_summary_note,
        sum_flow_seconds as _sum_bypass_flow_seconds,
        log_click_peak_counts as _log_click_peak_counts,
    )
    _DOSATRON_SIGNAL_FILE = os.path.join(
        os.path.expanduser("~/.local/share/pumphouse/dosatron"), "pressure_signal.json"
    )
    _DOSATRON_PREDICTION_FILE = os.path.join(
        os.path.expanduser("~/.local/share/pumphouse/dosatron"), "prediction.json"
    )
except Exception:
    def _count_dosatron_clicks(start, end):  # type: ignore[misc]
        return 0
    def _fill_summary_note(current_gallons=None, max_age_hours=12):  # type: ignore[misc]
        return ''
    def _sum_bypass_flow_seconds(start, end):  # type: ignore[misc]
        return 0.0
    def _log_click_peak_counts(windows, snapshot_end_unix):  # type: ignore[misc]
        return None
    _DOSATRON_GPK = 0.14
    _DOSATRON_SIGNAL_FILE = None
    _DOSATRON_PREDICTION_FILE = None


def _write_dos_estimate(gallons: float, base_gallons=None, base_time=None) -> None:
    """Write real-time dosatron running estimate to file for the web server.

    gallons      = base sensor reading + dosatron clicks since it was taken.
    base_gallons = that last sensor reading (so the web can show reading vs estimate).
    base_time    = unix time of that reading.
    """
    try:
        data = {
            'gallons': round(gallons, 2),
            'timestamp': datetime.now().isoformat(),
        }
        if base_gallons is not None:
            data['base_gallons'] = round(base_gallons, 2)
        if base_time is not None:
            data['base_time'] = base_time
        DOS_ESTIMATE_FILE.write_text(json.dumps(data))
    except Exception:
        pass


def _read_fill_target():
    """Return the one-shot override fill target in gallons, or None.

    Set by the dashboard "Fill to 1500" button; while present it raises BOTH the
    sensor and dosatron-estimate override shutoff thresholds to this value.
    """
    try:
        if OVERRIDE_FILL_TARGET_FILE.exists():
            return float(OVERRIDE_FILL_TARGET_FILE.read_text().strip())
    except Exception:
        pass
    return None


def _write_pressure_signal(state: str, ts: float) -> None:
    """Write pressure state to dosatron signal file so the listener can start/stop cycle recording."""
    if not _DOSATRON_SIGNAL_FILE:
        return
    try:
        tmp = _DOSATRON_SIGNAL_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"state": state, "ts": ts}, f)
        os.replace(tmp, _DOSATRON_SIGNAL_FILE)
    except Exception:
        pass


def _write_pressure_prediction(events_file: str, low_ts: float, n: int = 20) -> None:
    """Calculate predicted next PRESSURE_HIGH from historical events, write prediction.json."""
    if not _DOSATRON_PREDICTION_FILE:
        return
    try:
        high_times = []
        with open(events_file, newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row.get("event_type") == "PRESSURE_HIGH":
                    try:
                        high_times.append(datetime.fromisoformat(row["timestamp"]))
                    except (ValueError, KeyError):
                        pass
        recent = high_times[-min(n + 1, len(high_times)):]
        if len(recent) < 3:
            return
        intervals = [(recent[i + 1] - recent[i]).total_seconds()
                     for i in range(len(recent) - 1)]
        avg_s = sum(intervals) / len(intervals)
        last_high = recent[-1]
        predicted = last_high + timedelta(seconds=avg_s)
        record = {
            "last_high_ts":           last_high.isoformat(),
            "last_low_ts":            datetime.fromtimestamp(low_ts).isoformat(),
            "predicted_next_high_ts": predicted.isoformat(),
            "avg_interval_minutes":   round(avg_s / 60, 1),
            "based_on_n":             len(intervals),
        }
        tmp = _DOSATRON_PREDICTION_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(record, f)
        os.replace(tmp, _DOSATRON_PREDICTION_FILE)
    except Exception:
        pass
from monitor.state import SystemState
from monitor.notifications import NotificationManager
from monitor.ntfy import send_notification
from monitor.email_notifier import send_email_notification
from monitor.occupancy import is_occupied, load_reservations, get_checkout_datetime, get_checkin_datetime, parse_date

def _intersect_windows(windows_a, windows_b):
    """Return intersection of two lists of (start, end) intervals."""
    result = []
    for a_start, a_end in windows_a:
        for b_start, b_end in windows_b:
            start = max(a_start, b_start)
            end = min(a_end, b_end)
            if start < end:
                result.append((start, end))
    return result


def estimate_gallons(duration_seconds):
    """Estimate gallons pumped based on pressure duration"""
    effective_pumping_time = duration_seconds - RESIDUAL_PRESSURE_SECONDS
    if effective_pumping_time <= 0:
        return 0.0
    return effective_pumping_time / SECONDS_PER_GALLON

def get_next_snapshot_time(current_time, interval_minutes):
    """Return next exact interval boundary (e.g., :00, :15, :30, :45)"""
    dt = datetime.fromtimestamp(current_time)
    # Round up to next interval
    minutes = ((dt.minute // interval_minutes) + 1) * interval_minutes
    if minutes >= 60:
        next_dt = dt.replace(hour=dt.hour + 1 if dt.hour < 23 else 0,
                            minute=0, second=0, microsecond=0)
        if dt.hour == 23:
            next_dt = next_dt + timedelta(days=1)
    else:
        next_dt = dt.replace(minute=minutes, second=0, microsecond=0)
    return next_dt.timestamp()

def get_next_daily_status_time(current_time, target_time_str):
    """
    Return next daily status email time based on target_time_str (HH:MM format).
    If current time is past target time today, returns target time tomorrow.
    """
    dt = datetime.fromtimestamp(current_time)
    try:
        target_hour, target_minute = map(int, target_time_str.split(':'))
        # Set to today's target time
        target_dt = dt.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)

        # If we're past today's target time, move to tomorrow
        if current_time >= target_dt.timestamp():
            target_dt = target_dt + timedelta(days=1)

        return target_dt.timestamp()
    except (ValueError, AttributeError):
        # If parsing fails, default to 6am tomorrow
        return (dt.replace(hour=6, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp()

def _signed_ring_url():
    """Ring snapshot URL with a 24 h signature (ntfy can't log in)."""
    from monitor.passkeys import sign_path
    return f"{DASHBOARD_URL}{sign_path('/api/ring.jpg').lstrip('/')}"


class SnapshotTracker:
    """Track data for snapshot intervals"""

    def __init__(self):
        self._bypass_on_since = None    # persists across resets so ongoing segments aren't lost
        self._pressure_high_since = None  # persists so in-progress window survives reset
        self._float_calling_since = None  # persists so in-progress CALLING window survives reset
        self.reset()

    def reset(self):
        """Reset for new snapshot interval"""
        self.start_time = time.time()
        self.float_states = []
        self.pressure_high_time = 0.0
        self.last_pressure_check = time.time()
        self.last_pressure_state = None
        self.estimated_gallons = 0.0
        self.purge_count = 0
        self.bypass_seconds = 0.0
        if self._bypass_on_since is not None:
            self._bypass_on_since = time.time()
        self.pressure_windows = []       # completed (start, end) HIGH windows this snapshot
        if self._pressure_high_since is not None:
            self._pressure_high_since = time.time()  # restart in-progress window
        self.float_calling_windows = []  # completed (start, end) CALLING windows this snapshot
        if self._float_calling_since is not None:
            self._float_calling_since = time.time()  # restart in-progress window

    def update_float(self, float_state):
        """Track float state and CALLING windows."""
        current_time = time.time()
        if float_state == FLOAT_STATE_CALLING:
            if self._float_calling_since is None:
                self._float_calling_since = current_time
        else:
            if self._float_calling_since is not None:
                self.float_calling_windows.append((self._float_calling_since, current_time))
                self._float_calling_since = None
        if float_state:
            self.float_states.append(float_state)

    def update_pressure(self, is_high):
        """Update pressure tracking and window list."""
        current_time = time.time()
        if self.last_pressure_state and is_high:
            self.pressure_high_time += current_time - self.last_pressure_check
        # Window tracking for click filtering
        if is_high and not self.last_pressure_state:
            self._pressure_high_since = current_time
        elif not is_high and self.last_pressure_state and self._pressure_high_since is not None:
            self.pressure_windows.append((self._pressure_high_since, current_time))
            self._pressure_high_since = None
        self.last_pressure_state = is_high
        self.last_pressure_check = current_time
    
    def update_bypass(self, bypass_is_on: bool):
        """Track bypass-valve-open seconds within this snapshot window."""
        current_time = time.time()
        if bypass_is_on:
            if self._bypass_on_since is None:
                self._bypass_on_since = current_time
        elif self._bypass_on_since is not None:
            self.bypass_seconds += current_time - self._bypass_on_since
            self._bypass_on_since = None

    def add_estimated_gallons(self, gallons):
        """Add estimated gallons from pressure event"""
        if gallons and gallons > 0:
            self.estimated_gallons += gallons
    
    def increment_purge(self):
        """Increment purge counter"""
        self.purge_count += 1
    
    def get_snapshot_data(self, tank_gallons, tank_data_age, current_float, relay_status):
        """Get snapshot data for logging"""
        duration = time.time() - self.start_time

        float_ever_calling = FLOAT_STATE_CALLING in self.float_states
        float_always_full = (len(self.float_states) > 0 and
                            all(s == FLOAT_STATE_FULL for s in self.float_states))

        pressure_high_percent = (self.pressure_high_time / duration * 100) if duration > 0 else 0

        # If we have pressure HIGH time but no estimated gallons from completed cycles,
        # estimate based on the accumulated HIGH time (handles in-progress pump cycles)
        estimated_gallons = self.estimated_gallons
        if self.pressure_high_time > 0 and estimated_gallons == 0:
            estimated_gallons = estimate_gallons(self.pressure_high_time)

        # Flush any in-progress bypass segment
        bypass_secs = self.bypass_seconds
        if self._bypass_on_since is not None:
            bypass_secs += time.time() - self._bypass_on_since
        # NOTE: bypass_secs above is relay-open wall time, NOT real flow — the
        # valve can sit open for a long stretch with no water moving (well-recovery
        # puffs, calling gaps). Callers must convert via real FFT-detected flow
        # seconds (monitor.dosatron.sum_flow_seconds) x BYPASS_GPM, not this figure.

        # Pressure-HIGH windows (split at snapshot boundary via reset())
        pressure_windows = list(self.pressure_windows)
        if self._pressure_high_since is not None:
            pressure_windows.append((self._pressure_high_since, time.time()))

        # Float-CALLING windows (split at snapshot boundary via reset())
        calling_windows = list(self.float_calling_windows)
        if self._float_calling_since is not None:
            calling_windows.append((self._float_calling_since, time.time()))

        # Dosatron flow = pressure HIGH while float CALLING (correct per-snapshot attribution)
        dosatron_windows = _intersect_windows(pressure_windows, calling_windows)

        return {
            'duration': duration,
            'tank_gallons': tank_gallons,
            'tank_data_age': tank_data_age,
            'float_state': current_float,
            'float_ever_calling': float_ever_calling,
            'float_always_full': float_always_full,
            'pressure_high_seconds': self.pressure_high_time,
            'pressure_high_percent': pressure_high_percent,
            'estimated_gallons': estimated_gallons,  # TODO: remove once SECONDS_PER_GALLON is properly calibrated
            'purge_count': self.purge_count,
            'relay_status': relay_status,
            'bypass_seconds': round(bypass_secs, 1),
            'dosatron_windows': dosatron_windows,
        }

class SimplifiedMonitor:
    """Simplified event-based monitor"""

    def __init__(self, events_file, snapshots_file, tank_url,
                 debug=False, poll_interval=5, tank_interval=60,
                 snapshot_interval=15):
        self.events_file = events_file
        self.snapshots_file = snapshots_file
        self.tank_url = tank_url
        self.debug = debug
        self.poll_interval = poll_interval
        self.tank_interval = tank_interval
        self.snapshot_interval = snapshot_interval
        
        self.running = True
        self.state = SystemState()
        self.snapshot_tracker = SnapshotTracker()
        
        # Pressure tracking
        self.last_pressure_state = None
        self.pressure_high_start = None
        self.last_pressure_high_end_time = None  # when pressure last dropped LOW (for gap detection)
        self._float_calling_at_pressure_high = False
        self._init_last_pressure_high_end_time()
        
        # Timing
        self.last_tank_check = 0
        self.tank_last_updated = None
        self.next_snapshot_time = None
        self.next_daily_status_time = None
        self.next_checkout_reminder_time = None

        # Tank tracking for delta and rolling GPH
        self.last_snapshot_tank_gallons = None

        # Daily purge tracking — seeded from events.csv so restarts don't double-fire
        self.last_purge_date = None
        self._init_last_purge_date()
        self._tank_gph_buffer: deque = deque()  # (timestamp_float, tank_gallons)
        self._init_tank_gph_buffer()

        # Tank fetch failure tracking
        self.tank_fetch_failures = 0
        self.max_tank_failures = MAX_TANK_FETCH_FAILURES
        self.tank_outage_start = None  # Track when tank data became unavailable

        # Vehicle count tracking (for change detection when unoccupied)
        self.last_vehicle_count = None

        # Dosatron: deferred PRESSURE_LOW notification (sent 30 s after LOW so
        # the cycle recording captures any last clicks)
        self.pending_pressure_low_notif: dict | None = None

        # TANK_LEVEL enrichment: track dosatron gallons and bypass seconds between events
        self._last_tank_level_time: float = time.time()
        # Stale-sensor guards for override auto-on (see OVERRIDE_AUTO_ON_* in config)
        self._tank_last_change_time: float = time.time()  # last time the tank reading actually changed
        self._auto_on_hold_reading: float | None = None   # reading at last est.-based safety shutoff
        self._auto_on_hold_time: float = 0.0
        self._auto_on_block_logged: str | None = None
        self._bypass_on_since: float | None = None
        self._bypass_accumulated_secs: float = 0.0
        # Only count dosatron clicks during pressure-HIGH windows (avoids noise when pump is off)
        self._pressure_windows_since_tank_level: list = []
        self._pressure_high_window_start: float | None = None  # separate from pressure_high_start
        self._float_calling_windows_since_tank_level: list = []
        self._float_calling_window_start_tl: float | None = None

        # Weather tracking
        self.last_weather_check = 0
        self.weather_interval = AMBIENT_WEATHER_POLL_INTERVAL

        # Relay control
        self.relay_control_enabled = False

        # Purge control
        self.enable_purge = ENABLE_PURGE
        self.min_purge_interval = MIN_PURGE_INTERVAL
        self.last_purge_time = 0

        # Override shutoff control
        self.enable_override_shutoff = ENABLE_OVERRIDE_SHUTOFF
        self.override_shutoff_threshold = OVERRIDE_SHUTOFF_THRESHOLD

        # Override dosatron safety shutoff
        self.override_dosatron_shutoff_gallons = OVERRIDE_DOSATRON_SHUTOFF_GALLONS
        # Running fill estimate = last successful sensor reading + dosatron clicks
        # since that reading. _dos_est_base_time is the unix time of that reading,
        # so we only ever count clicks the sensor doesn't yet reflect (no double-count).
        self._dos_est_gallons = None
        self._dos_est_base_time = None
        # Windows when water could enter the tank (float not FULL, or override ON);
        # estimate only counts clicks inside these.
        self._dos_inflow_windows: list = []
        self._dos_inflow_open_start: float | None = None

        # Override auto-on control
        self.override_on_threshold = OVERRIDE_ON_THRESHOLD

        # Notification system
        self.notification_manager = NotificationManager(
            snapshots_file=self.snapshots_file,
            debug=self.debug
        )

        signal.signal(signal.SIGINT, self.signal_handler)
        signal.signal(signal.SIGTERM, self.signal_handler)
    
    def _init_last_purge_date(self):
        """Seed last_purge_date from events.csv so restarts don't fire an extra purge today."""
        try:
            with open(self.events_file, 'r') as f:
                for row in csv.DictReader(f):
                    if row.get('event_type') == 'PURGE':
                        try:
                            d = datetime.fromisoformat(row['timestamp']).date()
                            if self.last_purge_date is None or d > self.last_purge_date:
                                self.last_purge_date = d
                        except Exception:
                            pass
        except Exception:
            pass

    def _init_last_pressure_high_end_time(self):
        """Seed last_pressure_high_end_time from the most recent PRESSURE_LOW event in events.csv."""
        try:
            with open(self.events_file, 'r') as f:
                for row in csv.DictReader(f):
                    if row.get('event_type') == 'PRESSURE_LOW':
                        try:
                            ts = datetime.fromisoformat(row['timestamp']).timestamp()
                            if self.last_pressure_high_end_time is None or ts > self.last_pressure_high_end_time:
                                self.last_pressure_high_end_time = ts
                        except Exception:
                            pass
        except Exception:
            pass

    def _init_tank_gph_buffer(self):
        """Seed the rolling GPH buffer from the last hour of snapshot history."""
        try:
            cutoff = time.time() - 4500  # 75 min
            with open(self.snapshots_file, 'r') as f:
                rows = list(csv.DictReader(f))
            for row in rows[-8:]:
                try:
                    ts = datetime.fromisoformat(row['timestamp']).timestamp()
                    gal = float(row['tank_gallons'])
                    if ts >= cutoff:
                        self._tank_gph_buffer.append((ts, gal))
                except (KeyError, ValueError):
                    continue
        except Exception:
            pass

    def signal_handler(self, signum, frame):
        """Handle shutdown signals gracefully"""
        if self.debug:
            print(f"\nReceived signal {signum}, shutting down...")
        self.running = False
    
    def enable_relay_control(self):
        """Enable relay control and restore saved states"""
        from monitor.relay import init_relays, restore_relay_states
        if init_relays():
            self.relay_control_enabled = True
            if self.debug:
                print("Relay control enabled")

            # Restore saved relay states
            restored = restore_relay_states(debug=self.debug)
            if self.debug and restored:
                print(f"Restored relay states: {restored}")

            # Log relay state restoration if any were changed
            if restored:
                restore_notes = []
                if 'supply_override' in restored:
                    restore_notes.append(f"Override: {restored['supply_override']}")
                if 'bypass' in restored:
                    restore_notes.append(f"Bypass: {restored['bypass']}")
                if restore_notes:
                    self.log_state_event('INIT', f"Restored relay states - {', '.join(restore_notes)}")

            return True
        return False
    
    def get_relay_status(self):
        """Get current relay status"""
        if self.relay_control_enabled:
            from monitor.relay import get_relay_status
            return get_relay_status()
        return {'bypass': 'OFF', 'supply_override': 'OFF'}
    
    def fetch_tank_data(self):
        """Fetch and update tank data"""
        data = get_tank_data(self.tank_url)
        if data['status'] == 'success':
            self.state.update_tank(
                data['depth'],
                data['percentage'],
                data['gallons'],
                data['float_state']
            )
            # Use the actual timestamp from PT website, not current time
            if data['last_updated']:
                self.tank_last_updated = data['last_updated'].timestamp()
            else:
                # Fallback if parsing failed
                self.tank_last_updated = time.time()
            self.snapshot_tracker.update_float(data['float_state'])
            return True
        return False

    def fetch_weather_data(self):
        """Fetch and update weather data from Ambient Weather"""
        if not ENABLE_AMBIENT_WEATHER:
            return False

        if not AMBIENT_WEATHER_API_KEY or not AMBIENT_WEATHER_APPLICATION_KEY:
            if self.debug:
                print("  Ambient Weather API keys not configured")
            return False

        data = get_weather_data(
            AMBIENT_WEATHER_API_KEY,
            AMBIENT_WEATHER_APPLICATION_KEY,
            AMBIENT_WEATHER_MAC_ADDRESS,
            debug=self.debug
        )

        if data['status'] == 'success':
            self.state.update_weather(
                data['outdoor_temp'],
                data['indoor_temp'],
                data['outdoor_humidity'],
                data['baro_abs'],
                data['wind_gust']
            )
            return True
        return False
    
    def get_tank_data_age(self):
        """Get age of tank data in seconds"""
        if self.tank_last_updated:
            return time.time() - self.tank_last_updated
        return None
    
    def log_pressure_event(self, event_type, estimated_gallons, notes=''):
        """Log a pressure event and add to snapshot tracker"""
        # Add to snapshot FIRST before logging
        self.snapshot_tracker.add_estimated_gallons(estimated_gallons)
        
        snapshot = self.state.get_snapshot()
        relay_status = self.get_relay_status()
        
        log_event(
            self.events_file,
            event_type,
            self.last_pressure_state,
            snapshot['float_state'],
            snapshot['tank_gallons'],
            snapshot['tank_depth'],
            snapshot['tank_percentage'],
            estimated_gallons,
            relay_status,
            notes
        )
    
    def log_state_event(self, event_type, notes=''):
        """Log a state change event"""
        snapshot = self.state.get_snapshot()
        relay_status = self.get_relay_status()

        log_event(
            self.events_file,
            event_type,
            self.last_pressure_state,
            snapshot['float_state'],
            snapshot['tank_gallons'],
            snapshot['tank_depth'],
            snapshot['tank_percentage'],
            None,
            relay_status,
            notes
        )

    def send_alert(self, event_type, title, message, priority='default', chart_hours=24):
        """Send notification via both ntfy and email, and log to events.csv"""
        # Log the notification event
        self.log_state_event(event_type, f'ALERT: {title}')

        # Send ntfy notification
        send_notification(
            title=title,
            message=message,
            priority=priority,
            tags=['droplet'],
            click_url=DASHBOARD_URL,
            attach_url=f"{DASHBOARD_URL}api/epaper.jpg?tenant=no",
            debug=self.debug
        )

        # Send email notification with full status
        send_email_notification(
            subject=title,
            message=message,
            priority=priority,
            dashboard_url=DASHBOARD_URL,
            chart_url=f"{DASHBOARD_URL}api/epaper.jpg?tenant=no",
            debug=self.debug,
            include_status=True  # Always include full status
        )

    def log_tank_outage_recovery(self, outage_duration_seconds):
        """Log tank data outage recovery event with duration"""
        outage_duration_minutes = outage_duration_seconds / 60

        # Format duration for display
        if outage_duration_minutes < 60:
            duration_str = f"{outage_duration_minutes:.1f} minutes"
        elif outage_duration_minutes < 1440:  # Less than 24 hours
            hours = outage_duration_minutes / 60
            duration_str = f"{hours:.1f} hours"
        else:
            days = outage_duration_minutes / 1440
            duration_str = f"{days:.1f} days"

        self.log_state_event('TANK_OUTAGE_RECOVERY',
                            f'Tank data restored after {duration_str} outage')

        if self.debug:
            print(f"  → Tank outage recovery: {duration_str}")

    def send_tank_outage_notification(self, outage_duration_seconds):
        """Send notification about significant tank data outage"""
        outage_duration_minutes = outage_duration_seconds / 60

        # Format duration for display
        if outage_duration_minutes < 60:
            duration_str = f"{outage_duration_minutes:.0f} minutes"
        elif outage_duration_minutes < 1440:  # Less than 24 hours
            hours = outage_duration_minutes / 60
            duration_str = f"{hours:.1f} hours"
        else:
            days = outage_duration_minutes / 1440
            duration_str = f"{days:.1f} days"

        # Determine priority based on duration
        if outage_duration_minutes >= 1440:  # 24+ hours
            priority = 'urgent'
        elif outage_duration_minutes >= 360:  # 6+ hours
            priority = 'high'
        else:
            priority = 'default'

        title = f"📡 Tank Data Restored - {duration_str} Outage"
        message = (f"Tank level monitoring has been restored after {duration_str}. "
                  f"The system was unable to read tank data during this period, likely due to "
                  f"an internet or network connectivity issue.")

        if self.notification_manager.can_notify('tank_outage_recovery'):
            self.send_alert(
                'NOTIFY_TANK_OUTAGE',
                title,
                message,
                priority=priority,
                chart_hours=168  # Show 7 days to visualize the outage period
            )

    def run(self):
        """Main monitoring loop"""
        # Enable relay control for status monitoring
        self.enable_relay_control()

        # Initial state
        self.last_pressure_state = read_pressure()
        self.fetch_tank_data()
        if OVERRIDE_DOSATRON_RUNNING_ESTIMATE and self.state.tank_gallons is not None:
            self._dos_est_gallons = self.state.tank_gallons
            # Base = the reading's TRUE observation time (sensor lags several minutes),
            # not wall-clock now, so we count every click the sensor doesn't yet reflect.
            self._dos_est_base_time = self.tank_last_updated
        self.fetch_weather_data()

        # Log initial state
        self.log_state_event('INIT', 'System startup')

        # Watch for internet/power outages >= 45 min; event + email when internet returns.
        def _notify_outage(subject, body):
            send_notification(title=subject, message=body, priority='high',
                              tags=['satellite'], click_url=DASHBOARD_URL, debug=self.debug)
            send_email_notification(subject=subject, message=body, priority='high',
                                    dashboard_url=DASHBOARD_URL,
                                    chart_url=f"{DASHBOARD_URL}api/epaper.jpg?tenant=no",
                                    debug=self.debug, include_status=True)
        from monitor import connectivity
        connectivity.start(self.log_state_event, _notify_outage, debug=self.debug)

        # Initialize snapshot timing
        self.next_snapshot_time = get_next_snapshot_time(
            time.time(),
            self.snapshot_interval
        )
        self.snapshot_start_time = time.time()

        # Initialize daily status email timing
        if ENABLE_DAILY_STATUS_EMAIL:
            self.next_daily_status_time = get_next_daily_status_time(
                time.time(),
                DAILY_STATUS_EMAIL_TIME
            )
            if self.debug:
                next_daily_dt = datetime.fromtimestamp(self.next_daily_status_time)
                print(f"Next daily status email at: {next_daily_dt.strftime('%Y-%m-%d %H:%M:%S')}")

        # Initialize checkout reminder timing
        if ENABLE_CHECKOUT_REMINDER:
            self.next_checkout_reminder_time = get_next_daily_status_time(
                time.time(),
                CHECKOUT_REMINDER_TIME
            )
            if self.debug:
                next_checkout_dt = datetime.fromtimestamp(self.next_checkout_reminder_time)
                print(f"Next checkout reminder at: {next_checkout_dt.strftime('%Y-%m-%d %H:%M:%S')}")

        if self.debug:
            next_dt = datetime.fromtimestamp(self.next_snapshot_time)
            print(f"First snapshot at: {next_dt.strftime('%H:%M:%S')}")
            print("Monitoring started...\n")
        
        self.last_tank_check = time.time()
        last_float_state = self.state.float_state
        
        try:
            while self.running:
                current_time = time.time()
                current_pressure = read_pressure()
                
                if current_pressure is None:
                    time.sleep(self.poll_interval)
                    continue
                
                # Update snapshot pressure tracking
                self.snapshot_tracker.update_pressure(current_pressure)
                
                # PRESSURE STATE CHANGE
                if current_pressure != self.last_pressure_state:
                    if current_pressure:  # Went HIGH
                        self.pressure_high_start = current_time
                        self._pressure_high_window_start = current_time
                        self._float_calling_at_pressure_high = (self.state.float_state == FLOAT_STATE_CALLING)
                        self.log_state_event('PRESSURE_HIGH')
                        _write_pressure_signal("HIGH", current_time)
                        if self.debug:
                            print(f"{datetime.now().strftime('%H:%M:%S')} - Pressure HIGH")

                        # Purge logic: fire ~15s into this pressure cycle.
                        # Priority 1: externally-scheduled purge (PURGE_PENDING_FILE).
                        # Priority 2: daily once-per-day purge after DAILY_PURGE_HOUR.
                        _purge_reason = None
                        if PURGE_PENDING_FILE.exists():
                            PURGE_PENDING_FILE.unlink(missing_ok=True)
                            _purge_reason = 'Pressure-timed purge (15s into cycle)'
                        elif (ENABLE_DAILY_PURGE and self.relay_control_enabled
                              and datetime.now().hour >= DAILY_PURGE_HOUR
                              and self.last_purge_date != datetime.now().date()):
                            _purge_reason = 'Daily purge (15s into first cycle after {}am)'.format(DAILY_PURGE_HOUR)
                        if _purge_reason:
                            def _delayed_purge(monitor=self, reason=_purge_reason):
                                time.sleep(15)
                                from monitor.relay import purge_spindown_filter
                                if purge_spindown_filter(debug=monitor.debug):
                                    monitor.log_state_event('PURGE', reason)
                                    monitor.snapshot_tracker.increment_purge()
                                    monitor.last_purge_time = time.time()
                                    monitor.last_purge_date = datetime.now().date()
                            threading.Thread(target=_delayed_purge, daemon=True, name='purge-timed').start()

                        # Compute gap since pressure last dropped LOW (used for both alert + pumpoff rebuild)
                        _gap = (current_time - self.last_pressure_high_end_time
                                if self.last_pressure_high_end_time else None)
                        _gap_str = (
                            f"{_gap / 3600:.1f}h" if _gap and _gap >= 3600
                            else (f"{_gap / 60:.0f}m" if _gap else "unknown")
                        )

                        # Pressure recovery alert: watch is ON + gap >= 4 hours
                        _RECOVERY_GAP = 4 * 3600
                        if PRESSURE_LOW_WATCH_FILE.exists() and (_gap is None or _gap >= _RECOVERY_GAP):
                            current_gal = self.state.tank_gallons if self.state.tank_gallons else 0
                            self.log_state_event('PRESSURE_RECOVERY', f'Gap: {_gap_str}')
                            send_notification(
                                title=f"{current_gal:.0f} gal - Pressure HIGH (after {_gap_str} gap)",
                                message=f"Pressure is HIGH again after a {_gap_str} low-pressure gap — well may have recovered.",
                                priority='high',
                                tags=['droplet', 'white_check_mark'],
                                click_url=DASHBOARD_URL,
                                attach_url=f"{DASHBOARD_URL}api/epaper.jpg?tenant=no",
                                debug=self.debug
                            )

                        # Rebuild pumpoff.csv after a pump outage (gap >= 24h), confirmed by
                        # 90 seconds of sustained pressure before writing.
                        _PUMPOFF_GAP = 24 * 3600
                        if _gap is not None and _gap >= _PUMPOFF_GAP:
                            def _rebuild_pumpoff(monitor=self):
                                time.sleep(20 * 60)  # wait 20 min for a snapshot + is_ongoing to clear
                                if read_pressure():  # still HIGH — recovery is real
                                    import subprocess as _sp, sys as _sys
                                    from pathlib import Path as _Path
                                    _script = _Path(__file__).parent.parent / 'build_pumpoff.py'
                                    result = _sp.run([_sys.executable, str(_script)],
                                                     capture_output=True, text=True)
                                    if monitor.debug:
                                        print(f"Rebuilt pumpoff.csv: {result.stdout.strip()}")
                                elif monitor.debug:
                                    print("Skipped pumpoff rebuild — pressure dropped again within 90s")
                            threading.Thread(target=_rebuild_pumpoff, daemon=True,
                                             name='pumpoff-rebuild').start()

                        # Send high pressure alert if enabled
                        if NOTIFY_HIGH_PRESSURE_ENABLED and self.notification_manager.can_notify('high_pressure'):
                            current_gal = self.state.tank_gallons if self.state.tank_gallons else 0

                            # Send ntfy notification
                            send_notification(
                                title=f"{current_gal:.0f} gal - Pressure HIGH",
                                message=f"Water pressure is HIGH (\u226510 PSI) - someone may be using water",
                                priority='high',
                                tags=['droplet', 'warning'],
                                click_url=DASHBOARD_URL,
                                attach_url=f"{DASHBOARD_URL}api/epaper.jpg?tenant=no",
                                debug=self.debug
                            )

                            # Optionally send email notification
                            if NOTIFY_HIGH_PRESSURE_USE_EMAIL:
                                send_email_notification(
                                    subject=f"{current_gal:.0f} gal - Pressure HIGH",
                                    message=f"Water pressure is HIGH (\u226510 PSI) - someone may be using water",
                                    priority='high',
                                    dashboard_url=DASHBOARD_URL,
                                    chart_url=f"{DASHBOARD_URL}api/epaper.jpg?tenant=no",
                                    debug=self.debug,
                                    include_status=True
                                )
                    else:  # Went LOW
                        _write_pressure_signal("LOW", current_time)
                        if self.pressure_high_start:
                            if self._pressure_high_window_start is not None:
                                self._pressure_windows_since_tank_level.append(
                                    (self._pressure_high_window_start, current_time)
                                )
                                self._pressure_high_window_start = None
                            duration = current_time - self.pressure_high_start
                            estimated = estimate_gallons(duration)
                            dosatron_clicks = _count_dosatron_clicks(self.pressure_high_start, current_time)
                            _dosatron_gal = round(dosatron_clicks * _DOSATRON_GPK, 2)
                            # Note: running estimate is NOT accumulated here — it's derived
                            # from the last sensor reading + clicks since (see mid-cycle block),
                            # so adding per-cycle gallons would double-count.
                            self.log_pressure_event('PRESSURE_LOW', estimated,
                                                    f'Duration: {duration:.1f}s, Dosatron: {_dosatron_gal:.2f} gal ({dosatron_clicks} clicks)')
                            _write_pressure_prediction(self.events_file, current_time)
                            if self.debug:
                                print(f"{datetime.now().strftime('%H:%M:%S')} - Pressure LOW "
                                     f"(was HIGH for {duration:.1f}s, ~{estimated:.1f} gal, "
                                     f"{_dosatron_gal:.2f} Dosatron gal ({dosatron_clicks} clicks)")

                            # Defer PRESSURE_LOW notification 30 s so the dosatron cycle
                            # recording captures any trailing clicks before we report the count.
                            _float_ok = (not NOTIFY_PRESSURE_LOW_REQUIRES_FLOAT_CALLING
                                         or self._float_calling_at_pressure_high)
                            if _float_ok and (NOTIFY_PRESSURE_LOW_ENABLED or PRESSURE_LOW_WATCH_FILE.exists()) and self.notification_manager.can_notify('pressure_low'):
                                self.pending_pressure_low_notif = {
                                    "send_at":    current_time + 30,
                                    "high_start": self.pressure_high_start,
                                    "duration":   duration,
                                    "estimated":  estimated,
                                    "tank_gal":   self.state.tank_gallons or 0,
                                }

                            # Trigger purge if enabled AND enough time has passed
                            if self.enable_purge and self.relay_control_enabled and estimated > 0:
                                time_since_last_purge = current_time - self.last_purge_time
                                if time_since_last_purge >= self.min_purge_interval:
                                    if self.debug:
                                        print("  → Triggering filter purge...")
                                    from monitor.relay import purge_spindown_filter
                                    if purge_spindown_filter(debug=self.debug):
                                        self.log_state_event('PURGE', 'Auto-purge after water delivery')
                                        self.snapshot_tracker.increment_purge()
                                        self.last_purge_time = current_time
                                elif self.debug:
                                    mins_to_wait = int((self.min_purge_interval - time_since_last_purge) / 60)
                                    print(f"  → Skipping purge (min interval not met, wait {mins_to_wait} more min)")

                        self.pressure_high_start = None
                        self.last_pressure_high_end_time = current_time

                    self.last_pressure_state = current_pressure

                # DEFERRED PRESSURE_LOW NOTIFICATION (waits 30 s for cycle recording to finish)
                if self.pending_pressure_low_notif and current_time >= self.pending_pressure_low_notif["send_at"]:
                    p = self.pending_pressure_low_notif
                    self.pending_pressure_low_notif = None
                    final_clicks = _count_dosatron_clicks(p["high_start"], current_time)
                    duration = p["duration"]
                    duration_str = (f"{duration / 60:.1f} minutes" if duration >= 60
                                    else f"{duration:.0f} seconds")
                    final_dosatron_gal = round(final_clicks * _DOSATRON_GPK, 2)
                    send_notification(
                        title=f"{p['tank_gal']:.0f} gal - Pressure LOW",
                        message=(f"Water usage ended. HIGH for {duration_str} "
                                 f"(~{p['estimated']:.1f} gal, {final_dosatron_gal:.2f} Dosatron gal)"),
                        priority='default',
                        tags=['droplet'],
                        click_url=DASHBOARD_URL,
                        attach_url=f"{DASHBOARD_URL}api/epaper.jpg?tenant=no",
                        debug=self.debug,
                    )

                # TANK POLLING
                if current_time - self.last_tank_check >= self.tank_interval:
                    prev_gallons = self.state.tank_gallons
                    tank_fetch_success = self.fetch_tank_data()

                    # Track consecutive failures
                    if not tank_fetch_success:
                        self.tank_fetch_failures += 1

                        # Mark outage start time on first failure
                        if self.tank_fetch_failures == 1 and self.tank_outage_start is None:
                            self.tank_outage_start = current_time
                            if self.debug:
                                print(f"  Tank outage started at {datetime.fromtimestamp(current_time).strftime('%Y-%m-%d %H:%M:%S')}")

                        if self.debug:
                            print(f"  Tank fetch failed ({self.tank_fetch_failures}/{self.max_tank_failures})")
                    else:
                        # Success - check if recovering from outage
                        if self.tank_fetch_failures > 0:
                            if self.debug:
                                print(f"  Tank fetch recovered (was {self.tank_fetch_failures} failures)")

                            # Calculate outage duration
                            if self.tank_outage_start is not None:
                                outage_duration_seconds = current_time - self.tank_outage_start
                                outage_duration_minutes = outage_duration_seconds / 60

                                # Log outage recovery event
                                self.log_tank_outage_recovery(outage_duration_seconds)

                                # Send notification if outage was significant
                                if (NOTIFY_TANK_OUTAGE_ENABLED and
                                    outage_duration_minutes >= NOTIFY_TANK_OUTAGE_THRESHOLD_MINUTES):
                                    self.send_tank_outage_notification(outage_duration_seconds)

                                # Reset outage tracking
                                self.tank_outage_start = None

                        self.tank_fetch_failures = 0

                    # SAFETY: Turn off override only after multiple consecutive failures
                    if self.tank_fetch_failures >= self.max_tank_failures and self.relay_control_enabled:
                        relay_status = self.get_relay_status()
                        if relay_status['supply_override'] == 'ON':
                            if self.debug:
                                print(f"  → SAFETY: Cannot read tank level after {self.tank_fetch_failures} attempts, turning off override to prevent overflow")

                            from monitor.relay import set_supply_override
                            if set_supply_override('OFF', debug=self.debug):
                                self.log_state_event('OVERRIDE_SHUTOFF',
                                    f'Safety shutoff: cannot read tank level after {self.tank_fetch_failures} attempts (possible internet outage)')

                                # Send urgent notification
                                if NOTIFY_OVERRIDE_SHUTOFF and self.notification_manager.can_notify('override_shutoff_safety'):
                                    self.send_alert(
                                        'NOTIFY_OVERRIDE_OFF',
                                        f"⚠️ Override OFF - Tank Unreadable",
                                        f"Override turned off because tank level cannot be read after {self.tank_fetch_failures} attempts (possible internet outage). This prevents overflow.",
                                        priority='urgent'
                                    )

                                # Reset counter after taking action
                                self.tank_fetch_failures = 0

                    if tank_fetch_success:
                        if OVERRIDE_DOSATRON_RUNNING_ESTIMATE and self.state.tank_gallons is not None:
                            self._dos_est_gallons = self.state.tank_gallons
                            # Base = reading's TRUE observation time, not the fetch time.
                            # Using fetch time reset the click window every 60s, so the
                            # estimate never led the (laggy) sensor and never fired. See
                            # 2026-07-15 overflow to 1483 gal.
                            self._dos_est_base_time = self.tank_last_updated
                        # Track float-CALLING windows for TANK_LEVEL dosatron counting
                        if self.state.float_state == FLOAT_STATE_CALLING:
                            if self._float_calling_window_start_tl is None:
                                self._float_calling_window_start_tl = current_time
                        elif self._float_calling_window_start_tl is not None:
                            self._float_calling_windows_since_tank_level.append(
                                (self._float_calling_window_start_tl, current_time)
                            )
                            self._float_calling_window_start_tl = None
                        # Track when the reading last actually changed (stale-sensor guard)
                        if (prev_gallons is not None and self.state.tank_gallons is not None
                                and abs(self.state.tank_gallons - prev_gallons) > 0.1):
                            self._tank_last_change_time = current_time
                            self._auto_on_hold_reading = None

                        # Log tank level change
                        if prev_gallons and self.state.tank_gallons:
                            if abs(self.state.tank_gallons - prev_gallons) > 0.1:
                                delta = self.state.tank_gallons - prev_gallons
                                # Count clicks only during pressure-HIGH AND float-CALLING overlap
                                _pressure_wins = list(self._pressure_windows_since_tank_level)
                                if self._pressure_high_window_start is not None:
                                    _pressure_wins.append((self._pressure_high_window_start, current_time))
                                _calling_wins = list(self._float_calling_windows_since_tank_level)
                                if self._float_calling_window_start_tl is not None:
                                    _calling_wins.append((self._float_calling_window_start_tl, current_time))
                                _dosa_clicks = sum(
                                    _count_dosatron_clicks(ws, we)
                                    for ws, we in _intersect_windows(_pressure_wins, _calling_wins)
                                )
                                _dosa_gal = _dosa_clicks * _DOSATRON_GPK
                                _bypass_secs = self._bypass_accumulated_secs
                                if self._bypass_on_since is not None:
                                    _bypass_secs += current_time - self._bypass_on_since

                                # Skip sub-8-gal noise when no flow was detected; let state
                                # accumulate so the next real event gets the full picture.
                                if _dosa_clicks == 0 and _bypass_secs < 1 and abs(delta) < 8:
                                    pass
                                else:
                                    _tank_notes = f'Changed by {delta:+.1f} gal'
                                    if _dosa_gal > 0:
                                        _tank_notes += f', Dosatron: {_dosa_gal:.2f} gal ({_dosa_clicks} clicks)'
                                    if _bypass_secs >= 1:
                                        _tank_notes += f', Bypass: {_bypass_secs:.0f}s'
                                    self.log_state_event('TANK_LEVEL', _tank_notes)
                                    self._last_tank_level_time = current_time
                                    self._bypass_accumulated_secs = 0.0
                                    if self._bypass_on_since is not None:
                                        self._bypass_on_since = current_time
                                    self._pressure_windows_since_tank_level.clear()
                                    if self._pressure_high_window_start is not None:
                                        self._pressure_high_window_start = current_time
                                    self._float_calling_windows_since_tank_level.clear()
                                    if self._float_calling_window_start_tl is not None:
                                        self._float_calling_window_start_tl = current_time

                                    # Notify on significant tank increase
                                    if (NOTIFY_TANK_LEVEL_MIN_INCREASE is not None
                                            and delta >= NOTIFY_TANK_LEVEL_MIN_INCREASE
                                            and self.notification_manager.can_notify('tank_level_increase')):
                                        current_gal = self.state.tank_gallons
                                        _msg = f"Tank gained {delta:.0f} gal"
                                        if _dosa_gal > 0:
                                            _msg += f" ({_dosa_gal:.2f} gal from dosatron, {_dosa_clicks} clicks)"
                                        if _bypass_secs >= 1:
                                            _msg += f", bypass open {_bypass_secs:.0f}s"
                                        self.send_alert(
                                            'NOTIFY_TANK_LEVEL_INCREASE',
                                            f"{current_gal:.0f} gal ↑{delta:.0f} gal",
                                            _msg
                                        )

                                if self.debug:
                                    print(f"{datetime.now().strftime('%H:%M:%S')} - "
                                         f"Tank: {self.state.tank_gallons:.0f} gal "
                                         f"({delta:+.1f})")

                                # Check for threshold crossings
                                crossings = self.notification_manager.check_tank_threshold_crossing(
                                    self.state.tank_gallons, prev_gallons
                                )
                                for direction, level in crossings:
                                    if self.notification_manager.can_notify(f'tank_{direction}_{level}'):
                                        current_gal = self.state.tank_gallons
                                        if direction == 'decreasing':
                                            title = f"{current_gal:.0f} gal - Tank < {level}"
                                            msg = f"Tank is now < {level} gallons (currently at {current_gal:.0f} gal)"
                                            priority = 'high'
                                        else:
                                            title = f"{current_gal:.0f} gal - Tank > {level}"
                                            msg = f"Tank is now > {level} gallons (currently at {current_gal:.0f} gal)"
                                            priority = 'default'
                                        self.send_alert(
                                            f'NOTIFY_TANK_{direction.upper()}_{level}',
                                            title,
                                            msg,
                                            priority
                                        )
                        
                        # Check for float state change
                        if self.state.float_state != last_float_state:
                            if self.state.float_state == FLOAT_STATE_CALLING:
                                self.log_state_event('FLOAT_CALLING', '⚠️ Tank calling for water!')
                                if self.debug:
                                    print(f"{datetime.now().strftime('%H:%M:%S')} - "
                                         f"⚠️  FLOAT CALLING FOR WATER!")
                            else:
                                self.log_state_event('FLOAT_FULL', 'Tank full')
                                if self.debug:
                                    print(f"{datetime.now().strftime('%H:%M:%S')} - "
                                         f"Float: Tank full")
                            last_float_state = self.state.float_state

                        # Check for float confirmation (CALLING→FULL for N consecutive readings)
                        # Backup alert if override is disabled or already off
                        if self.notification_manager.check_float_confirmation(self.state.float_state):
                            current_gal = self.state.tank_gallons if self.state.tank_gallons else 0
                            if (self.notification_manager.can_notify('tank_full') and
                                not self.notification_manager.should_suppress_tank_full(current_gal)):
                                self.send_alert(
                                    'NOTIFY_TANK_FULL',
                                    f"{current_gal:.0f} gal - Tank Full",
                                    "Float sensor confirmed FULL for 3+ readings"
                                )
                                self.notification_manager.record_tank_full_alert(current_gal)

                        # Check for override auto-on (continuous enforcement)
                        if self.override_on_threshold is not None and self.relay_control_enabled:
                            # Re-read config to allow runtime threshold changes
                            from monitor import config
                            import importlib
                            importlib.reload(config)
                            self.override_on_threshold = config.OVERRIDE_ON_THRESHOLD

                            if self.override_on_threshold is not None:
                                relay_status = self.get_relay_status()
                                if (relay_status['supply_override'] == 'OFF' and
                                    self.state.tank_gallons is not None and
                                    self.state.tank_gallons < self.override_on_threshold and
                                    not OVERRIDE_MANUAL_OFF_FILE.exists()):

                                    # Don't trust a reading that hasn't moved in a long time
                                    # (cached/stale sensor after an outage), nor re-fill right
                                    # after an estimate-based shutoff before a fresh reading.
                                    _block = None
                                    _stale_h = (current_time - self._tank_last_change_time) / 3600
                                    if _stale_h >= config.OVERRIDE_AUTO_ON_STALE_HOURS:
                                        _block = f'tank reading unchanged for {_stale_h:.1f}h (stale sensor?)'
                                    elif (self._auto_on_hold_reading is not None
                                          and abs(self.state.tank_gallons - self._auto_on_hold_reading) <= 0.1
                                          and current_time - self._auto_on_hold_time
                                              < config.OVERRIDE_AUTO_ON_HOLD_HOURS * 3600):
                                        _block = 'waiting for a fresh tank reading after safety shutoff'
                                    if _block:
                                        if self._auto_on_block_logged != _block[:20]:
                                            self._auto_on_block_logged = _block[:20]
                                            self.log_state_event('OVERRIDE_AUTO_ON_BLOCKED',
                                                f'Auto-on suppressed at {self.state.tank_gallons:.0f} gal: {_block}')
                                        continue_auto_on = False
                                    else:
                                        self._auto_on_block_logged = None
                                        continue_auto_on = True
                                else:
                                    continue_auto_on = False
                                if continue_auto_on:

                                    if self.debug:
                                        print(f"  → Tank at {self.state.tank_gallons} gal (< {self.override_on_threshold}), turning on override...")

                                    from monitor.relay import set_supply_override
                                    if set_supply_override('ON', debug=self.debug):
                                        self.log_state_event('OVERRIDE_AUTO_ON',
                                            f'Auto-on: tank at {self.state.tank_gallons:.0f} gal (threshold: {self.override_on_threshold})')

                                        # Send notification
                                        if NOTIFY_OVERRIDE_SHUTOFF and self.notification_manager.can_notify('override_auto_on'):
                                            self.send_alert(
                                                'NOTIFY_OVERRIDE_ON',
                                                f"{self.state.tank_gallons:.0f} gal - Override ON",
                                                f"Tank dropped to {self.state.tank_gallons:.0f} gal (threshold: {self.override_on_threshold}), override turned on",
                                                priority='default'
                                            )

                        # Check for override shutoff (continuous enforcement)
                        if self.enable_override_shutoff and self.relay_control_enabled:
                            # Re-read config to allow runtime threshold changes
                            from monitor import config
                            import importlib
                            importlib.reload(config)
                            self.override_shutoff_threshold = config.OVERRIDE_SHUTOFF_THRESHOLD
                            self.override_dosatron_shutoff_gallons = config.OVERRIDE_DOSATRON_SHUTOFF_GALLONS
                            # One-shot "fill to higher target" raises both thresholds.
                            _fill_target = _read_fill_target()
                            if _fill_target is not None:
                                self.override_shutoff_threshold = _fill_target
                                self.override_dosatron_shutoff_gallons = _fill_target

                            relay_status = self.get_relay_status()
                            if (relay_status['supply_override'] == 'ON' and
                                self.state.tank_gallons is not None and
                                self.state.tank_gallons >= self.override_shutoff_threshold):

                                if self.debug:
                                    print(f"  → Tank at {self.state.tank_gallons} gal (>= {self.override_shutoff_threshold}), turning off override...")

                                from monitor.relay import set_supply_override
                                if set_supply_override('OFF', debug=self.debug):
                                    # Natural fill cycle completed — clear manual-off flag so
                                    # auto-on resumes normally next time tank drops
                                    OVERRIDE_MANUAL_OFF_FILE.unlink(missing_ok=True)
                                    OVERRIDE_FILL_TARGET_FILE.unlink(missing_ok=True)  # one-shot target reached
                                    _sd_msg = f'Auto-shutoff: tank at {self.state.tank_gallons:.0f} gal (threshold: {self.override_shutoff_threshold})'
                                    _sd_fill = _fill_summary_note(self.state.tank_gallons)
                                    if _sd_fill:
                                        _sd_msg += ' | ' + _sd_fill
                                    self.log_state_event('OVERRIDE_SHUTOFF', _sd_msg)

                                    if _fill_target is not None:
                                        # Exceptional owner-initiated fill target reached — always
                                        # notify (not subject to the 4h tank-full suppression).
                                        if NOTIFY_OVERRIDE_SHUTOFF and self.notification_manager.can_notify('fill_target_reached'):
                                            self.send_alert(
                                                'NOTIFY_TANK_FULL',
                                                f"{self.state.tank_gallons:.0f} gal - Fill to {_fill_target:.0f} done",
                                                (f"Reached the {_fill_target:.0f} gal fill target, override turned off."
                                                 + (f" {_sd_fill}" if _sd_fill else '')),
                                                priority='high'
                                            )
                                            self.notification_manager.record_tank_full_alert(self.state.tank_gallons)
                                    # Send consolidated tank full notification (primary method)
                                    # Only alert if not suppressed (tank must drop below 90% to re-alert)
                                    elif (NOTIFY_OVERRIDE_SHUTOFF and
                                        self.notification_manager.can_notify('tank_full') and
                                        not self.notification_manager.should_suppress_tank_full(self.state.tank_gallons)):
                                        self.send_alert(
                                            'NOTIFY_TANK_FULL',
                                            f"{self.state.tank_gallons:.0f} gal - Tank Full",
                                            f"Tank reached {self.state.tank_gallons:.0f} gal (threshold: {self.override_shutoff_threshold}), override turned off",
                                            priority='high'
                                        )
                                        self.notification_manager.record_tank_full_alert(self.state.tank_gallons)

                            # Same threshold/reading, extended to bypass — the duty
                            # cycle (added 2026-08-20) runs bypass independently of
                            # supply_override with no tank-level cap of its own, so a
                            # bypass-ON stretch would otherwise run to its full
                            # scheduled duration regardless of tank level.
                            if (relay_status['bypass'] == 'ON' and
                                self.state.tank_gallons is not None and
                                self.state.tank_gallons >= self.override_shutoff_threshold):

                                if self.debug:
                                    print(f"  → Tank at {self.state.tank_gallons} gal (>= {self.override_shutoff_threshold}), turning off bypass...")

                                from monitor.relay import set_bypass
                                if set_bypass('OFF', debug=self.debug):
                                    # Cancel any active cycle/timer so the watchdog
                                    # doesn't turn bypass back on at its next scheduled
                                    # transition regardless of tank level — requires a
                                    # manual restart once there's room in the tank.
                                    BYPASS_TIMER_FILE.unlink(missing_ok=True)
                                    BYPASS_CYCLE_FILE.unlink(missing_ok=True)
                                    _bp_msg = (f'Bypass safety shutoff: tank at {self.state.tank_gallons:.0f} gal '
                                               f'(threshold: {self.override_shutoff_threshold}); cycle/timer cancelled')
                                    self.log_state_event('OVERRIDE_SHUTOFF', _bp_msg)

                                    if (NOTIFY_OVERRIDE_SHUTOFF and
                                            self.notification_manager.can_notify('bypass_shutoff_safety')):
                                        self.send_alert(
                                            'NOTIFY_TANK_FULL',
                                            f"{self.state.tank_gallons:.0f} gal - Bypass Safety Shutoff",
                                            _bp_msg + '. Restart the cycle/timer manually once the tank has room.',
                                            priority='high'
                                        )

                    self.last_tank_check = current_time

                    # Update bypass accumulators (TANK_LEVEL notes + snapshot)
                    _bypass_rs = self.get_relay_status()
                    _bypass_is_on = _bypass_rs.get('bypass') == 'ON'
                    if _bypass_is_on:
                        if self._bypass_on_since is None:
                            self._bypass_on_since = current_time
                    elif self._bypass_on_since is not None:
                        self._bypass_accumulated_secs += current_time - self._bypass_on_since
                        self._bypass_on_since = None
                    self.snapshot_tracker.update_bypass(_bypass_is_on)

                # WEATHER POLLING
                if ENABLE_AMBIENT_WEATHER and current_time - self.last_weather_check >= self.weather_interval:
                    weather_fetch_success = self.fetch_weather_data()
                    if weather_fetch_success and self.debug:
                        print(f"{datetime.now().strftime('%H:%M:%S')} - Weather: "
                             f"Outdoor {self.state.outdoor_temp}°F, "
                             f"Indoor {self.state.indoor_temp}°F")
                    self.last_weather_check = current_time

                # SNAPSHOT
                if current_time >= self.next_snapshot_time:
                    # Check for well status (recovery or dry)
                    refill_status = self.notification_manager.check_refill_status()
                    if refill_status:
                        status_type, value = refill_status
                        if (status_type == 'recovery' and 
                            self.notification_manager.can_notify('well_recovery') and
                            not self.notification_manager.should_suppress_well_recovery()):
                            current_gal = self.state.tank_gallons if self.state.tank_gallons else 0
                            # value is the stagnation start timestamp
                            stagnation_end_ts = value + timedelta(hours=NOTIFY_WELL_RECOVERY_STAGNATION_HOURS)
                            stagnation_end_str = stagnation_end_ts.strftime('%a %I:%M %p').replace(' 0', ' ')
                            self.send_alert(
                                'NOTIFY_WELL_RECOVERY',
                                f"{current_gal:.0f} gal - Well Recovery",
                                f"Tank gained {NOTIFY_WELL_RECOVERY_THRESHOLD}+ gallons after stagnation period ended {stagnation_end_str}"
                            )

                        elif status_type == 'dry' and self.notification_manager.can_notify('well_dry'):
                            current_gal = self.state.tank_gallons if self.state.tank_gallons else 0
                            self.send_alert(
                                'NOTIFY_WELL_DRY',
                                f"{current_gal:.0f} gal - Well May Be Dry",
                                f"No {NOTIFY_WELL_RECOVERY_THRESHOLD}+ gallon refill in {value:.1f} days",
                                priority='urgent',
                                chart_hours=168
                            )

                    # Check for high flow rate (fast fill mode)
                    high_flow_status = self.notification_manager.check_high_flow_status()
                    if high_flow_status:
                        status_type, gph = high_flow_status
                        if status_type == 'high_flow' and self.notification_manager.can_notify('high_flow'):
                            current_gal = self.state.tank_gallons if self.state.tank_gallons else 0
                            self.send_alert(
                                'NOTIFY_HIGH_FLOW',
                                f"{current_gal:.0f} gal - High Flow {gph:.0f} GPH",
                                f"Tank filling at {gph:.0f} GPH (fast fill mode active)",
                                priority='default'
                            )

                    # Check for backflush event
                    backflush_status = self.notification_manager.check_backflush_status()
                    if backflush_status:
                        status_type, gallons_used, backflush_ts = backflush_status
                        if status_type == 'backflush' and self.notification_manager.can_notify('backflush'):
                            current_gal = self.state.tank_gallons if self.state.tank_gallons else 0
                            backflush_time_str = backflush_ts.strftime('%a %I:%M %p').replace(' 0', ' ')
                            self.send_alert(
                                'NOTIFY_BACKFLUSH',
                                f"{current_gal:.0f} gal - Backflush",
                                f"Carbon filter backflush at {backflush_time_str} used ~{gallons_used:.0f} gallons",
                                priority='default'
                            )

                    # Check for full-flow event (pressure ~100% continuously)
                    full_flow_status = self.notification_manager.check_full_flow_status()
                    if full_flow_status and full_flow_status.get('type') == 'full_flow':
                        if self.notification_manager.can_notify('full_flow'):
                            current_gal = self.state.tank_gallons if self.state.tank_gallons else 0
                            duration_hours = full_flow_status['duration_minutes'] / 60
                            start_time_str = full_flow_status['start_ts'].strftime('%a %I:%M %p').replace(' 0', ' ')

                            # Log full-flow event
                            self.log_state_event(
                                'FULL_FLOW',
                                notes=f"Full-flow period detected. Started: {start_time_str}, "
                                      f"Duration: {duration_hours:.1f}h, "
                                      f"Pumped: {full_flow_status['total_gallons_pumped']:.0f} gal, "
                                      f"Tank gain: {full_flow_status['tank_gain']:+.0f} gal, "
                                      f"Est. GPH: {full_flow_status['estimated_gph']:.1f}"
                            )

                            # Send notification
                            self.send_alert(
                                'NOTIFY_FULL_FLOW',
                                f"{current_gal:.0f} gal - Full Flow Active",
                                f"System running at full capacity since {start_time_str} ({duration_hours:.1f}h). "
                                f"Pumped {full_flow_status['total_gallons_pumped']:.0f} gal "
                                f"(tank {full_flow_status['tank_gain']:+.0f} gal, ~{full_flow_status['estimated_gph']:.0f} GPH)",
                                priority='default'
                            )

                    # Secondary full-flow detection via GPH surge (bypass-independent)
                    bypass_ff = self.notification_manager.check_bypass_full_flow_status()
                    if bypass_ff and self.notification_manager.can_notify('full_flow_bypass'):
                        current_gal = self.state.tank_gallons if self.state.tank_gallons else 0
                        gph_1h   = bypass_ff['gph_last_1h']
                        gph_prev = bypass_ff['gph_prev_1h']
                        self.log_state_event(
                            'FULL_FLOW',
                            notes=f"Full-flow detected via GPH surge. "
                                  f"Last 1h: {gph_1h:.1f} GPH, Prev 1h: {gph_prev:.1f} GPH"
                        )
                        self.send_alert(
                            'NOTIFY_FULL_FLOW',
                            f"{current_gal:.0f} gal - Full Flow (GPH surge)",
                            f"Full flow detected via fill rate surge. "
                            f"Fill rate jumped from ~{gph_prev:.0f} to ~{gph_1h:.0f} GPH",
                            priority='default'
                        )

                    tank_data_age = self.get_tank_data_age()
                    snapshot_data = self.snapshot_tracker.get_snapshot_data(
                        self.state.tank_gallons,
                        tank_data_age,
                        self.state.float_state,
                        self.get_relay_status()
                    )

                    # Calculate tank gallons delta
                    tank_gallons_delta = None
                    if self.state.tank_gallons is not None and self.last_snapshot_tank_gallons is not None:
                        tank_gallons_delta = self.state.tank_gallons - self.last_snapshot_tank_gallons

                    # Rolling tank GPH (positive = filling, negative = consuming)
                    tank_rolling_gph = None
                    if self.state.tank_gallons is not None:
                        now_ts = time.time()
                        self._tank_gph_buffer.append((now_ts, self.state.tank_gallons))
                        cutoff = now_ts - 7200  # 2-hour window
                        while len(self._tank_gph_buffer) > 1 and self._tank_gph_buffer[0][0] < cutoff:
                            self._tank_gph_buffer.popleft()
                        if len(self._tank_gph_buffer) >= 2:
                            ts0, g0 = self._tank_gph_buffer[0]
                            ts1, g1 = self._tank_gph_buffer[-1]
                            dt_hours = (ts1 - ts0) / 3600
                            if dt_hours >= 0.2:  # require at least ~12 min of span
                                tank_rolling_gph = round((g1 - g0) / dt_hours, 1)

                    # Check occupancy status
                    occupied_status = 'NO'
                    try:
                        reservations = load_reservations(RESERVATIONS_FILE)
                        occupancy = is_occupied(reservations)
                        if occupancy['occupied']:
                            occupied_status = 'YES'
                    except Exception as e:
                        if self.debug:
                            print(f"Could not check occupancy: {e}")

                    # Vehicle count: daytime only; fetch a fresh Ring snapshot (uses cache if still fresh)
                    snapshot_vehicle_count = None
                    snapshot_vehicle_conf  = None
                    _ring_jpeg = None
                    try:
                        from astral import LocationInfo as _LI
                        from astral.sun import sun as _asun
                        import pytz as _pytz
                        _tz  = _pytz.timezone('America/Los_Angeles')
                        _now = datetime.now(_tz)
                        _loc = _LI('Newport, OR', 'Oregon', 'America/Los_Angeles', 44.6368, -124.0535)
                        _st  = _asun(_loc.observer, date=_now.date(), tzinfo=_tz)
                        if _st['sunrise'] <= _now <= _st['sunset']:
                            from monitor.config import RING_TOKEN_FILE, RING_CAMERA_NAME
                            from monitor.ring_camera import get_snapshot, read_vehicle_count_from_exif, read_vehicle_conf_from_exif
                            _ring_jpeg = get_snapshot(RING_TOKEN_FILE, RING_CAMERA_NAME)
                            if _ring_jpeg:
                                snapshot_vehicle_count = read_vehicle_count_from_exif(_ring_jpeg)
                                snapshot_vehicle_conf  = read_vehicle_conf_from_exif(_ring_jpeg)
                    except Exception:
                        pass

                    # Archive every daytime snapshot for manual review at /ring-review.
                    if _ring_jpeg is not None:
                        try:
                            from monitor.ring_camera import save_to_archive
                            save_to_archive(_ring_jpeg)
                        except Exception:
                            pass

                    # Vehicle arrival/departure detection (unoccupied only)
                    if (NOTIFY_VEHICLE_DETECTED and
                            occupied_status == 'NO' and
                            snapshot_vehicle_count is not None and
                            self.last_vehicle_count is not None and
                            snapshot_vehicle_count != self.last_vehicle_count):
                        delta = snapshot_vehicle_count - self.last_vehicle_count
                        _conf_str = f' conf={snapshot_vehicle_conf:.2f}' if snapshot_vehicle_conf else ''
                        if delta > 0:
                            self.log_state_event('VEHICLE_DETECTED',
                                f'Vehicle count {self.last_vehicle_count}→{snapshot_vehicle_count}{_conf_str} at unoccupied property')
                            if self.notification_manager.can_notify('vehicle_detected'):
                                send_notification(
                                    title=f'🚗 Vehicle arrived ({self.last_vehicle_count}→{snapshot_vehicle_count})',
                                    message=f'Vehicle count increased to {snapshot_vehicle_count} while property is unoccupied.',
                                    priority='high',
                                    tags=['car'],
                                    click_url=DASHBOARD_URL,
                                    attach_url=_signed_ring_url(),
                                    debug=self.debug
                                )
                                if self.last_vehicle_count == 0:
                                    send_email_notification(
                                        subject=f'🚗 Vehicle arrived at unoccupied property',
                                        message=f'Vehicle count increased from 0 to {snapshot_vehicle_count}.',
                                        priority='high',
                                        dashboard_url=DASHBOARD_URL,
                                        debug=self.debug,
                                        include_ring_snapshot=True,
                                    )
                        else:
                            self.log_state_event('VEHICLE_DEPARTED',
                                f'Vehicle count {self.last_vehicle_count}→{snapshot_vehicle_count}{_conf_str} at unoccupied property')
                            if self.notification_manager.can_notify('vehicle_departed'):
                                send_notification(
                                    title=f'🚗 Vehicle left ({self.last_vehicle_count}→{snapshot_vehicle_count})',
                                    message=f'Vehicle count decreased to {snapshot_vehicle_count} while property is unoccupied.',
                                    priority='default',
                                    tags=['car'],
                                    click_url=DASHBOARD_URL,
                                    attach_url=_signed_ring_url(),
                                    debug=self.debug
                                )
                    if snapshot_vehicle_count is not None:
                        self.last_vehicle_count = snapshot_vehicle_count

                    snapshot_dosatron_gal = sum(
                        _count_dosatron_clicks(ws, we)
                        for ws, we in snapshot_data['dosatron_windows']
                    )
                    _dosatron_gal = round(snapshot_dosatron_gal * _DOSATRON_GPK, 2)
                    # Real FFT-detected flow seconds, NOT bypass relay-open time — the
                    # valve can sit open for hours with water only actually moving in
                    # short bursts (well-recovery puffs, calling gaps), so relay time
                    # overstated gallons_in by ~3-8x here. Same fix already applied to
                    # the chlorine ppm estimate on 2026-08-01; extended to gallons_in here.
                    _bypass_flow_secs = _sum_bypass_flow_seconds(
                        self.snapshot_tracker.start_time, current_time
                    )
                    _bypass_gal = round(_bypass_flow_secs / 60.0 * flow_gpm(), 2)
                    _gallons_in = round(_dosatron_gal + _bypass_gal, 2)
                    _gallons_used = (
                        max(0.0, round(_gallons_in - tank_gallons_delta, 1))
                        if tank_gallons_delta is not None
                        else _gallons_in
                    )
                    _ph_temp, _ph_hum = read_pumphouse_temp()
                    log_snapshot(
                        self.snapshots_file,
                        snapshot_data['duration'],
                        snapshot_data['tank_gallons'],
                        tank_gallons_delta,
                        snapshot_data['tank_data_age'],
                        snapshot_data['float_state'],
                        snapshot_data['float_ever_calling'],
                        snapshot_data['float_always_full'],
                        snapshot_data['pressure_high_seconds'],
                        snapshot_data['pressure_high_percent'],
                        snapshot_data['estimated_gallons'],
                        snapshot_data['purge_count'],
                        snapshot_data['relay_status'],
                        occupied_status,
                        self.state.outdoor_temp,
                        self.state.indoor_temp,
                        self.state.outdoor_humidity,
                        self.state.baro_abs,
                        self.state.wind_gust,
                        tank_rolling_gph,
                        snapshot_vehicle_count,
                        dosatron_gallons=_dosatron_gal,
                        bypass_gallons=_bypass_gal,
                        gallons_in=_gallons_in,
                        gallons_used=_gallons_used,
                        pumphouse_temp=_ph_temp,
                        pumphouse_humidity=_ph_hum,
                    )

                    # Update last snapshot tank gallons for next delta calculation
                    self.last_snapshot_tank_gallons = self.state.tank_gallons

                    # TANK_STOPPED_FILLING detection removed - consolidated with 6-hour well stagnation logic
                    # Well recovery notifications already handle stagnant period detection

                    if self.debug:
                        print(f"\n{datetime.now().strftime('%H:%M:%S')} - SNAPSHOT")
                        print(f"  Tank: {snapshot_data['tank_gallons']:.0f} gal "
                             f"(data age: {snapshot_data['tank_data_age']:.0f}s)")
                        print(f"  Float: {snapshot_data['float_state']}")
                        print(f"  Pressure HIGH: {snapshot_data['pressure_high_percent']:.1f}%")
                        print(f"  Pumped: ~{snapshot_data['estimated_gallons']:.1f} gal")
                        if snapshot_data['purge_count'] > 0:
                            print(f"  Purges: {snapshot_data['purge_count']}")
                        print()
                    
                    # Chlorine ppm estimate: blend this window's dosatron/bypass
                    # delivery into the persisted estimate before the tracker resets.
                    # Reuses _bypass_flow_secs (real FFT-detected flow) computed above.
                    update_chlorine_ppm_estimate(
                        _dosatron_gal,
                        _bypass_flow_secs,
                        snapshot_data['tank_gallons'],
                    )

                    _log_click_peak_counts(snapshot_data['dosatron_windows'], current_time)

                    # Per-fill flow-rate log (filter-only mode); rebuilt from the logs,
                    # so a failure here must never affect the snapshot loop.
                    try:
                        from monitor.fill_rate import update_fill_rates
                        update_fill_rates()
                        from monitor.chlorine import reconcile_fills_ppm
                        reconcile_fills_ppm()
                    except Exception:
                        pass

                    try:
                        from monitor.filter_calibration import update_filter_calibration
                        update_filter_calibration()
                    except Exception:
                        pass

                    _record_bypass_calibration(
                        occupied_status=occupied_status,
                        bypass_on=(snapshot_data['relay_status'].get('bypass') == 'ON'),
                        dosatron_gallons=_dosatron_gal,
                        pressure_high_seconds=snapshot_data['pressure_high_seconds'],
                        tank_gallons_delta=tank_gallons_delta,
                        window_start_ts=self.snapshot_tracker.start_time,
                        window_end_ts=current_time,
                    )

                    # Reset for next interval
                    self.snapshot_tracker.reset()
                    self.next_snapshot_time = get_next_snapshot_time(
                        current_time,
                        self.snapshot_interval
                    )
                    self.snapshot_start_time = current_time

                # DAILY STATUS EMAIL
                if ENABLE_DAILY_STATUS_EMAIL and self.next_daily_status_time and current_time >= self.next_daily_status_time:
                    current_gal = self.state.tank_gallons if self.state.tank_gallons else 0

                    # Check if there's a check-in today
                    checkin_today = False
                    try:
                        reservations = load_reservations(RESERVATIONS_FILE)
                        today = datetime.now().date()
                        for res in reservations:
                            checkin_date = parse_date(res.get('Check-In'))
                            if checkin_date and checkin_date.date() == today:
                                checkin_today = True
                                break
                    except Exception as e:
                        if self.debug:
                            print(f"Could not check for check-ins today: {e}")

                    if self.debug:
                        print(f"\n{datetime.now().strftime('%H:%M:%S')} - DAILY STATUS EMAIL")
                        print(f"  Sending daily status email...")
                        if checkin_today:
                            print(f"  Check-in today - adding heat reminder")

                    # Customize subject and message based on check-in
                    if checkin_today:
                        subject = f"{current_gal:.0f} gal - Turn on heat!"
                        message = f"⚠️ REMINDER: Tenant checking in today - turn on the heat!\n\nDaily status report for {datetime.now().strftime('%A, %B %d, %Y')}"
                    else:
                        subject = f"{current_gal:.0f} gal - Daily Status"
                        message = f"Daily status report for {datetime.now().strftime('%A, %B %d, %Y')}"

                    # Disk space warning
                    disk = shutil.disk_usage('/')
                    disk_pct_free = disk.free / disk.total * 100
                    if disk_pct_free < 20:
                        disk_warn = (f"⚠️ Low disk space: {disk_pct_free:.0f}% free "
                                     f"({disk.free / 1e9:.1f} GB of {disk.total / 1e9:.1f} GB remaining)")
                        subject = f"⚠️ Low disk ({disk_pct_free:.0f}% free) - {subject}"
                        message = disk_warn + "\n\n" + message

                    # Find yesterday's best sunset frame to attach
                    sunset_image_path = None
                    sunset_image_link = None
                    try:
                        import glob as _glob
                        yesterday_str = (datetime.now().date() - timedelta(days=1)).isoformat()
                        best_dir = f'/home/pi/timelapses/best/{yesterday_str}'
                        # Prefer CLIP-scored (cl_) frames; fall back to CV-scored (cv_)
                        candidates = (sorted(_glob.glob(f'{best_dir}/cl_*.jpg')) or
                                      sorted(_glob.glob(f'{best_dir}/cv_*.jpg')))
                        if candidates:
                            sunset_image_path = candidates[0]
                            sunset_image_link = f'{DASHBOARD_URL}timelapse/{yesterday_str}' if DASHBOARD_URL else None
                            if self.debug:
                                print(f"  Attaching sunset frame: {sunset_image_path}")
                    except Exception as e:
                        if self.debug:
                            print(f"  Could not find sunset frame: {e}")

                    # Send daily status email
                    send_email_notification(
                        subject=subject,
                        message=message,
                        priority='default',
                        dashboard_url=DASHBOARD_URL,
                        chart_url=f"{DASHBOARD_URL}api/epaper.jpg?tenant=no",
                        debug=self.debug,
                        include_status=True,
                        inline_image_path=sunset_image_path,
                        inline_image_link=sunset_image_link,
                    )

                    # Log the daily status email
                    self.log_state_event('DAILY_STATUS_EMAIL', f'Daily status email sent - {current_gal:.0f} gal' + (' - Check-in today' if checkin_today else ''))

                    # Schedule next daily status email (same time tomorrow)
                    self.next_daily_status_time = get_next_daily_status_time(
                        current_time,
                        DAILY_STATUS_EMAIL_TIME
                    )

                    if self.debug:
                        next_daily_dt = datetime.fromtimestamp(self.next_daily_status_time)
                        print(f"  Next daily status email at: {next_daily_dt.strftime('%Y-%m-%d %H:%M:%S')}\n")

                # CHECKOUT REMINDER
                if ENABLE_CHECKOUT_REMINDER and self.next_checkout_reminder_time and current_time >= self.next_checkout_reminder_time:
                    current_gal = self.state.tank_gallons if self.state.tank_gallons else 0

                    # Check if there's a checkout today
                    checkout_today = False
                    checkout_guest = None
                    try:
                        reservations = load_reservations(RESERVATIONS_FILE)
                        today = datetime.now().date()
                        for res in reservations:
                            checkout_date = parse_date(res.get('Checkout'))
                            if checkout_date and checkout_date.date() == today:
                                checkout_today = True
                                checkout_guest = res.get('Guest', 'Unknown')
                                break
                    except Exception as e:
                        if self.debug:
                            print(f"Could not check for checkouts today: {e}")

                    # Only send if there's a checkout today
                    if checkout_today:
                        if self.debug:
                            print(f"\n{datetime.now().strftime('%H:%M:%S')} - CHECKOUT REMINDER")
                            print(f"  Sending checkout reminder - {checkout_guest} checking out today")

                        # Send checkout reminder email
                        send_email_notification(
                            subject=f"{current_gal:.0f} gal - Turn down thermostat!",
                            message=f"⚠️ REMINDER: {checkout_guest} checking out today - turn down the thermostat after checkout!",
                            priority='default',
                            dashboard_url=DASHBOARD_URL,
                            chart_url=f"{DASHBOARD_URL}api/epaper.jpg?tenant=no",
                            debug=self.debug,
                            include_status=True
                        )

                        # Log the checkout reminder
                        self.log_state_event('CHECKOUT_REMINDER', f'Checkout reminder sent - {checkout_guest} checking out')

                    # Schedule next checkout reminder (same time tomorrow)
                    self.next_checkout_reminder_time = get_next_daily_status_time(
                        current_time,
                        CHECKOUT_REMINDER_TIME
                    )

                    if self.debug:
                        next_checkout_dt = datetime.fromtimestamp(self.next_checkout_reminder_time)
                        print(f"  Next checkout reminder at: {next_checkout_dt.strftime('%Y-%m-%d %H:%M:%S')}\n")

                # DOSATRON SAFETY SHUTOFF — checked every poll cycle (~10 seconds)
                # Prevents overflow during high-flow events that the 5-min tank sensor can't catch in time.
                # Running estimate = last successful sensor reading + dosatron clicks *since that reading*
                # (_dos_est_base_time). Because the base is the sensor value, which already reflects all
                # water up to _dos_est_base_time, we only add clicks the sensor hasn't seen yet — no
                # double-counting even when pressure stays HIGH across multiple fetches.
                #
                # The estimate is also written to DOS_ESTIMATE_FILE every cycle so the web server can
                # display a live-updating tank level between sensor reads.
                # Only count clicks while water can actually enter the tank: the float valve is
                # open (float not FULL — the tank opens it itself) OR the Pi's supply override
                # is ON (bypasses the float). Valve closed AND float FULL => no inflow, so any
                # audio detections then are noise and must not inflate the estimate.
                try:
                    _inflow_open = (self.state.float_state != FLOAT_STATE_FULL or
                                    self.get_relay_status().get('supply_override') == 'ON')
                except Exception:
                    _inflow_open = True  # unknown => assume open (errs toward earlier shutoff)
                if _inflow_open:
                    if self._dos_inflow_open_start is None:
                        self._dos_inflow_open_start = current_time
                elif self._dos_inflow_open_start is not None:
                    self._dos_inflow_windows.append((self._dos_inflow_open_start, current_time))
                    self._dos_inflow_open_start = None
                _since_gal = 0.0
                if self._dos_est_base_time is not None:
                    # Drop windows that ended before the last sensor reading (already reflected in it).
                    self._dos_inflow_windows = [w for w in self._dos_inflow_windows
                                                if w[1] > self._dos_est_base_time]
                    _wins = list(self._dos_inflow_windows)
                    if self._dos_inflow_open_start is not None:
                        _wins.append((self._dos_inflow_open_start, current_time))
                    _since_clicks = sum(
                        _count_dosatron_clicks(ws, we)
                        for ws, we in _intersect_windows(_wins, [(self._dos_est_base_time, current_time)])
                    )
                    _since_gal = round(_since_clicks * _DOSATRON_GPK, 2)
                    if removed_unix() is not None:
                        # Filter-only: no clicks, so advance on pressure flow time.
                        # Raw pressure time, not confirmed-only: this drives the
                        # overflow shutoff, so it must not miss real water.
                        _since_gal = round(_sum_bypass_flow_seconds(
                            self._dos_est_base_time, current_time,
                            confirmed=False) / 60.0 * flow_gpm(), 2)

                if self._dos_est_gallons is not None:
                    _write_dos_estimate(self._dos_est_gallons + _since_gal,
                                        base_gallons=self._dos_est_gallons,
                                        base_time=self._dos_est_base_time)

                if OVERRIDE_DOSATRON_SHUTOFF_ENABLED and self.relay_control_enabled:
                    _dos_relay = self.get_relay_status()
                    _dos_override_on = _dos_relay['supply_override'] == 'ON'

                    if _dos_override_on:
                        if (OVERRIDE_DOSATRON_RUNNING_ESTIMATE and self._dos_est_gallons is not None
                                and self._dos_est_base_time is not None):
                            _dos_est = self._dos_est_gallons + _since_gal
                        elif self.state.tank_gallons is not None and self.last_tank_check > 0:
                            _dos_clicks = _count_dosatron_clicks(self.last_tank_check, current_time)
                            _dos_est = self.state.tank_gallons + round(_dos_clicks * _DOSATRON_GPK, 2)
                        else:
                            _dos_est = None

                        # Read the one-shot fill target every poll (not just on tank
                        # fetch) so a higher target set mid-cycle takes effect at once.
                        _ft = _read_fill_target()
                        _dos_thr = _ft if _ft is not None else self.override_dosatron_shutoff_gallons

                        if _dos_est is not None and _dos_est >= _dos_thr:
                            from monitor.relay import set_supply_override
                            if set_supply_override('OFF', debug=self.debug):
                                OVERRIDE_MANUAL_OFF_FILE.unlink(missing_ok=True)
                                OVERRIDE_FILL_TARGET_FILE.unlink(missing_ok=True)  # one-shot target reached
                                # Hold auto-on until the tank sensor reports something new
                                self._auto_on_hold_reading = self.state.tank_gallons
                                self._auto_on_hold_time = current_time
                                _dos_msg = (
                                    f'{"Filter-flow" if removed_unix() else "Dosatron safety"} shutoff: est. {_dos_est:.0f} gal '
                                    f'>= {_dos_thr:.0f}'
                                )
                                _dos_fill = _fill_summary_note(self.state.tank_gallons)
                                if _dos_fill:
                                    _dos_msg += ' | ' + _dos_fill
                                self.log_state_event('OVERRIDE_SHUTOFF', _dos_msg)
                                if self.debug:
                                    print(f"  → {_dos_msg}")
                                if (NOTIFY_OVERRIDE_SHUTOFF and
                                        self.notification_manager.can_notify('override_shutoff_safety')):
                                    _dos_title = (f"Est. {_dos_est:.0f} gal - Fill to {_ft:.0f} done"
                                                  if _ft is not None
                                                  else f"Est. {_dos_est:.0f} gal - Estimated-Level Shutoff")
                                    self.send_alert(
                                        'NOTIFY_TANK_FULL',
                                        _dos_title,
                                        _dos_msg,
                                        priority='high'
                                    )

                time.sleep(self.poll_interval)

        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            print(f"\nFATAL ERROR in poll loop: {e}\n{tb}", flush=True)
            self.log_state_event('CRASH', f"{type(e).__name__}: {e} | {tb.splitlines()[-2].strip()}")
            self.shutdown()
            raise
        
        self.shutdown()
    
    def shutdown(self):
        """Clean shutdown"""
        self.log_state_event('SHUTDOWN', 'Clean shutdown')
        
        if self.relay_control_enabled:
            from monitor.relay import cleanup_relays
            cleanup_relays()
        
        if self.debug:
            print("\n✓ Monitor stopped")
