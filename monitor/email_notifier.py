"""
Email notification sender for pumphouse alerts
Sends HTML emails with embedded charts and status information
"""
import smtplib
from contextlib import closing
from monitor.history import iter_history
import sys
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
from datetime import datetime
import requests


def format_human_time(timestamp_str):
    """Convert timestamp to 3-letter day and 12-hour time (e.g., 'Mon 2:23 PM')"""
    try:
        if isinstance(timestamp_str, str):
            dt = datetime.strptime(timestamp_str, '%Y-%m-%d %H:%M:%S.%f')
        elif isinstance(timestamp_str, datetime):
            dt = timestamp_str
        else:
            return timestamp_str
        return dt.strftime('%a %-I:%M %p')
    except:
        return timestamp_str

from monitor.config import (
    EVENTS_FILE, RESERVATIONS_FILE, DEFAULT_SNAPSHOTS_FILE,
    ENABLE_EMAIL_NOTIFICATIONS,
    EMAIL_TO,
    EMAIL_FROM,
    EMAIL_FRIENDLY_NAME,
    EMAIL_SMTP_SERVER,
    EMAIL_SMTP_PORT,
    EMAIL_SMTP_USER,
    EMAIL_SMTP_PASSWORD,
    DASHBOARD_URL,
    DASHBOARD_EMAIL_URL,
    DAILY_STATUS_EMAIL_CHART_HOURS,
    TANK_HEIGHT_INCHES,
    TANK_FULL_GALLONS,
    TANK_URL,
    DASHBOARD_HIDE_EVENT_TYPES,
    DASHBOARD_MAX_EVENTS,
    SECRET_OVERRIDE_ON_TOKEN,
    SECRET_OVERRIDE_OFF_TOKEN,
    SECRET_BYPASS_ON_TOKEN,
    SECRET_BYPASS_OFF_TOKEN,
    SECRET_PURGE_TOKEN,
    SECRET_TOTALS_TOKEN,
    AMBIENT_WEATHER_DASHBOARD_URL
)


def send_email_notification(subject, message, priority='default', dashboard_url=None, chart_url=None, debug=False, include_status=True, inline_image_path=None, inline_image_link=None, include_ring_snapshot=True):
    """
    Send HTML email notification with embedded chart and system status

    Args:
        subject: Email subject line (the alert reason)
        message: Alert message text
        priority: 'default', 'high', 'urgent' (affects formatting)
        dashboard_url: URL to link to dashboard
        chart_url: URL of chart image to embed
        debug: Print debug info
        include_status: Include current system status in email (default: True)
        inline_image_path: Local file path to embed as the first image in the email
        inline_image_link: URL to wrap the inline image in as a hyperlink

    Returns:
        True if sent successfully, False otherwise
    """
    if not ENABLE_EMAIL_NOTIFICATIONS:
        if debug:
            print("Email notifications disabled in config", file=sys.stderr)
        return False

    if not EMAIL_FROM or not EMAIL_SMTP_USER or not EMAIL_SMTP_PASSWORD:
        if debug:
            print("Email not configured (missing EMAIL_FROM, EMAIL_SMTP_USER, or EMAIL_SMTP_PASSWORD)", file=sys.stderr)
        return False

    if not EMAIL_TO:
        if debug:
            print("No recipient configured (EMAIL_TO)", file=sys.stderr)
        return False

    try:
        # Create message
        msg = MIMEMultipart('related')
        msg['Subject'] = subject
        # Use friendly name in From field if configured
        if EMAIL_FRIENDLY_NAME:
            msg['From'] = f"{EMAIL_FRIENDLY_NAME} <{EMAIL_FROM}>"
        else:
            msg['From'] = EMAIL_FROM
        msg['To'] = EMAIL_TO
        msg['Date'] = datetime.now().strftime('%a, %d %b %Y %H:%M:%S %z')

        # Priority header
        if priority == 'urgent':
            msg['X-Priority'] = '1'
            msg['Importance'] = 'high'
        elif priority == 'high':
            msg['X-Priority'] = '2'
            msg['Importance'] = 'high'

        # Fetch current system status if requested
        status_data = None
        if include_status:
            status_data = fetch_system_status(debug=debug)

        # Fetch Ring snapshot if requested
        ring_bytes = None
        if include_ring_snapshot:
            try:
                from monitor import ring_camera
                from monitor.config import RING_TOKEN_FILE, RING_CAMERA_NAME
                ring_bytes = ring_camera.get_snapshot(RING_TOKEN_FILE, RING_CAMERA_NAME, force_refresh=True)
                if ring_bytes is None:
                    import logging as _logging
                    _logging.getLogger(__name__).warning('Ring snapshot unavailable for email (get_snapshot returned None)')
            except Exception as _ring_err:
                import logging as _logging
                _logging.getLogger(__name__).warning('Ring snapshot failed for email: %s: %s',
                                                      type(_ring_err).__name__, _ring_err)

        # Build HTML body
        html_body = build_html_email(subject, message, priority, dashboard_url, chart_url, status_data, inline_image_link=inline_image_link, ring_snapshot=ring_bytes is not None)

        # Attach HTML
        html_part = MIMEText(html_body, 'html')
        msg.attach(html_part)

        # Embed inline image from local file if provided
        if inline_image_path:
            try:
                import os as _os
                with open(inline_image_path, 'rb') as f:
                    image_data = f.read()
                image_part = MIMEImage(image_data, _subtype='jpeg')
                image_part.add_header('Content-ID', '<inline_image>')
                image_part.add_header('Content-Disposition', 'inline',
                                      filename=_os.path.basename(inline_image_path))
                msg.attach(image_part)
                if debug:
                    print(f"Inline image attached ({len(image_data):,} bytes): {inline_image_path}")
            except Exception as e:
                if debug:
                    print(f"Warning: Could not attach inline image: {e}", file=sys.stderr)

        # Embed Ring snapshot if fetched
        if ring_bytes:
            try:
                ring_part = MIMEImage(ring_bytes, _subtype='jpeg')
                ring_part.add_header('Content-ID', '<ring_image>')
                ring_part.add_header('Content-Disposition', 'inline', filename='ring.jpg')
                msg.attach(ring_part)
                if debug:
                    print(f"Ring snapshot attached ({len(ring_bytes):,} bytes)")
            except Exception as e:
                if debug:
                    print(f"Warning: Could not attach Ring snapshot: {e}", file=sys.stderr)

        # Fetch and embed chart image if provided.
        # Always rewrite the host to 127.0.0.1 so the fetch is local — avoids
        # DNS flakiness, DDNS propagation delays, and external network failures
        # at the time the email is sent (e.g. 6 AM daily status).
        if chart_url:
            try:
                import urllib.parse as _urlparse
                _p = _urlparse.urlparse(chart_url)
                _port = _p.port or (443 if _p.scheme == 'https' else 80)
                _local_url = f"https://127.0.0.1:{_port}{_p.path}"
                if _p.query:
                    _local_url += '?' + _p.query
                if debug:
                    print(f"Fetching chart from: {_local_url} (rewritten from {chart_url})")
                import urllib3
                urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
                response = requests.get(_local_url, timeout=15, verify=False)
                response.raise_for_status()

                _subtype = 'jpeg' if chart_url.lower().split('?')[0].endswith(('.jpg', '.jpeg')) else 'png'
                image_part = MIMEImage(response.content, _subtype=_subtype)
                image_part.add_header('Content-ID', '<chart_image>')
                image_part.add_header('Content-Disposition', 'inline', filename='chart.png')
                msg.attach(image_part)

                if debug:
                    print(f"Chart image attached ({len(response.content)} bytes)")
            except Exception as e:
                if debug:
                    print(f"Warning: Could not fetch chart image: {e}", file=sys.stderr)

        # Send email
        if debug:
            print(f"Connecting to SMTP server: {EMAIL_SMTP_SERVER}:{EMAIL_SMTP_PORT}")

        with smtplib.SMTP(EMAIL_SMTP_SERVER, EMAIL_SMTP_PORT, timeout=10) as server:
            server.starttls()
            if debug:
                print(f"Logging in as: {EMAIL_SMTP_USER}")
            server.login(EMAIL_SMTP_USER, EMAIL_SMTP_PASSWORD)
            if debug:
                print(f"Sending email to: {EMAIL_TO}")
            server.send_message(msg)

        if debug:
            print(f"✓ Email sent successfully: {subject}")
        return True

    except Exception as e:
        print(f"Failed to send email notification: {e}", file=sys.stderr)
        if debug:
            import traceback
            traceback.print_exc()
        return False


def get_snapshots_stats(filepath=DEFAULT_SNAPSHOTS_FILE):
    """Calculate aggregate stats from snapshots.csv for 1hr and 24hr windows"""
    import os
    import csv
    from monitor.stats import find_last_refill

    if not os.path.exists(filepath):
        return None

    try:
        with open(filepath, 'r') as f:
            reader = csv.DictReader(f)
            rows = list(reader)

        if len(rows) == 0:
            return None

        now = datetime.now()
        one_hour_ago         = now.timestamp() - 3600
        two_hours_ago        = now.timestamp() - 7200
        twelve_hours_ago     = now.timestamp() - 43200
        twenty_four_hours_ago = now.timestamp() - 86400

        stats = {
            'tank_change_1hr': None,
            'tank_change_24hr': None,
            'pressure_high_pct_1hr': None,
            'pressure_high_pct_2hr': None,
            'pressure_high_pct_12hr': None,
            'pressure_high_pct_24hr': None,
            'pressure_high_min_24hr': None,
            'last_refill_50_days': None,
            'last_refill_50_timestamp': None
        }

        # Parse timestamps and filter rows
        rows_1hr  = []
        rows_2hr  = []
        rows_12hr = []
        rows_24hr = []

        for row in rows:
            try:
                ts = datetime.fromisoformat(row['timestamp']).timestamp()
                if ts >= one_hour_ago:
                    rows_1hr.append(row)
                if ts >= two_hours_ago:
                    rows_2hr.append(row)
                if ts >= twelve_hours_ago:
                    rows_12hr.append(row)
                if ts >= twenty_four_hours_ago:
                    rows_24hr.append(row)
            except:
                continue

        # Calculate tank level changes
        if len(rows_1hr) >= 2:
            try:
                first_gallons = float(rows_1hr[0]['tank_gallons'])
                last_gallons = float(rows_1hr[-1]['tank_gallons'])
                stats['tank_change_1hr'] = last_gallons - first_gallons
            except:
                pass

        if len(rows_24hr) >= 2:
            try:
                first_gallons = float(rows_24hr[0]['tank_gallons'])
                last_gallons = float(rows_24hr[-1]['tank_gallons'])
                stats['tank_change_24hr'] = last_gallons - first_gallons
            except:
                pass

        # Calculate pressure HIGH percentages for each window
        def _pressure_pct(bucket):
            total, high = 0.0, 0.0
            for row in bucket:
                try:
                    total += float(row['duration_seconds'])
                    high  += float(row['pressure_high_seconds'])
                except Exception:
                    pass
            return (high / total * 100) if total > 0 else None

        stats['pressure_high_pct_1hr']  = _pressure_pct(rows_1hr)
        stats['pressure_high_pct_2hr']  = _pressure_pct(rows_2hr)
        stats['pressure_high_pct_12hr'] = _pressure_pct(rows_12hr)
        stats['pressure_high_pct_24hr'] = _pressure_pct(rows_24hr)

        if rows_24hr:
            try:
                stats['pressure_high_min_24hr'] = sum(float(r['pressure_high_seconds']) for r in rows_24hr) / 60
            except Exception:
                pass

        # Find last time tank increased by 50+ gallons
        refill_ts, days_ago = find_last_refill(filepath, threshold_gallons=50)
        if refill_ts and days_ago is not None:
            stats['last_refill_50_timestamp'] = refill_ts
            stats['last_refill_50_days'] = days_ago

        return stats
    except Exception:
        return None


def get_outdoor_weather(filepath=DEFAULT_SNAPSHOTS_FILE):
    """Get outdoor weather data from latest snapshot"""
    import os
    import csv

    if not os.path.exists(filepath):
        return None

    try:
        with open(filepath, 'r') as f:
            reader = csv.DictReader(f)
            rows = list(reader)

        if not rows:
            return None

        row = rows[-1]  # Most recent snapshot
        outdoor_temp = row.get('outdoor_temp_f')
        outdoor_humidity = row.get('outdoor_humidity')

        if outdoor_temp and outdoor_humidity:
            return {
                'temp': float(outdoor_temp) if outdoor_temp else None,
                'humidity': float(outdoor_humidity) if outdoor_humidity else None
            }
        return None
    except Exception:
        return None


def get_recent_events(filepath=None, max_rows=None, hide_types=None):
    """Get recent events with optional filtering"""
    import os
    import csv

    if filepath is None:
        filepath = EVENTS_FILE
    if max_rows is None:
        max_rows = DASHBOARD_MAX_EVENTS
    if hide_types is None:
        hide_types = DASHBOARD_HIDE_EVENT_TYPES

    if not os.path.exists(filepath):
        return None, None

    try:
        with open(filepath, 'r') as f:
            reader = csv.reader(f)
            headers = next(reader, None)
            if not headers:
                return None, None

            # Read all rows and filter
            rows = list(reader)

            # Filter by event type if specified
            if 'event_type' in headers and hide_types:
                event_type_idx = headers.index('event_type')
                rows = [row for row in rows if len(row) > event_type_idx and row[event_type_idx] not in hide_types]

            # Take last N rows
            rows = rows[-max_rows:] if len(rows) > max_rows else rows

            return headers, rows
    except Exception:
        return None, None


def get_cached_ecobee_temp(max_age_hours=24):
    """Get cached Ecobee temperature data from CSV"""
    try:
        import csv
        from pathlib import Path

        cache_file = Path(__file__).parent.parent / 'ecobee_temp_cache.csv'

        if not cache_file.exists():
            return None

        with open(cache_file, 'r') as f:
            reader = csv.DictReader(f)
            rows = list(reader)

        if not rows:
            return None

        # Check age using first row's timestamp
        if max_age_hours is not None:
            cache_time = datetime.fromisoformat(rows[0]['timestamp'])
            age_hours = (datetime.now() - cache_time).total_seconds() / 3600

            if age_hours > max_age_hours:
                return None

        # Convert to a dict format for easier use in templates
        # Format: {'timestamp': '...', 'thermostats': {'Name': {'temperature': 72, ...}}}
        result = {
            'timestamp': rows[0]['timestamp'],
            'thermostats': {}
        }

        for row in rows:
            result['thermostats'][row['thermostat_name']] = {
                'temperature': float(row['temperature']),
                'heat_setpoint': float(row['heat_setpoint']) if row.get('heat_setpoint') else None,
                'cool_setpoint': float(row['cool_setpoint']) if row.get('cool_setpoint') else None,
                'system_mode': row.get('system_mode'),
                'hold_text': row.get('hold_text'),
                'vacation_mode': row.get('vacation_mode') == 'True'
            }

        return result
    except Exception:
        return None


def fetch_system_status(debug=False):
    """Fetch current system status (tank, sensors, stats, relays, events, occupancy, reservations)"""
    try:
        from monitor.tank import get_tank_data
        from monitor.gpio_helpers import (
            read_pressure, read_float_sensor,
            FLOAT_STATE_FULL, FLOAT_STATE_CALLING
        )
        from monitor.relay import get_all_relay_status
        from monitor.occupancy import get_occupancy_status, load_reservations, get_current_and_upcoming_reservations, parse_date, format_date_short
        import os
        import csv

        # Fetch tank data
        tank_data = get_tank_data(TANK_URL)

        # Read sensors (will work even without GPIO init using command fallback)
        pressure = read_pressure()
        float_state = read_float_sensor()

        # Get relay status
        relay_status = get_all_relay_status()

        # Get stats from snapshots
        stats = None
        try:
            stats = get_snapshots_stats(DEFAULT_SNAPSHOTS_FILE)
        except Exception as e:
            if debug:
                print(f"Warning: Could not get stats: {e}", file=sys.stderr)

        # Get recent events
        event_headers, event_rows = get_recent_events()

        # Get occupancy status and reservations
        occupancy_status = None
        reservation_list = []
        try:
            reservations_csv = RESERVATIONS_FILE
            occupancy_status = get_occupancy_status(reservations_csv)

            # Load all reservations including checked out
            all_reservations = []
            if os.path.exists(reservations_csv):
                with open(reservations_csv, 'r') as f:
                    reader = csv.DictReader(f)
                    all_reservations = list(reader)

            # Filter for current and next month checkouts
            now = datetime.now()
            current_month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            if now.month == 12:
                next_month_start = current_month_start.replace(year=now.year + 1, month=1)
            else:
                next_month_start = current_month_start.replace(month=now.month + 1)

            if next_month_start.month == 12:
                month_after_next = next_month_start.replace(year=next_month_start.year + 1, month=1)
            else:
                month_after_next = next_month_start.replace(month=next_month_start.month + 1)

            for res in all_reservations:
                checkout_date = parse_date(res.get('Checkout'))
                if checkout_date and current_month_start <= checkout_date < month_after_next:
                    reservation_list.append(res)

            # Sort by checkout date
            reservation_list.sort(key=lambda x: parse_date(x.get('Checkout')) or datetime.min)

        except Exception as e:
            if debug:
                print(f"Warning: Could not get occupancy/reservations: {e}", file=sys.stderr)

        # Get cached Ecobee temperature
        ecobee_temp = None
        try:
            ecobee_temp = get_cached_ecobee_temp(max_age_hours=24)
        except Exception as e:
            if debug:
                print(f"Warning: Could not get Ecobee temperature: {e}", file=sys.stderr)

        # Get GPH metrics
        gph_metrics = None
        try:
            from monitor.gph_calculator import get_cached_gph
            gph_metrics = get_cached_gph(max_age_hours=24)
        except Exception as e:
            if debug:
                print(f"Warning: Could not get GPH metrics: {e}", file=sys.stderr)

        # Get outdoor weather from latest snapshot
        outdoor_weather = None
        try:
            outdoor_weather = get_outdoor_weather()
        except Exception as e:
            if debug:
                print(f"Warning: Could not get outdoor weather: {e}", file=sys.stderr)

        # Predict next pump cycle from recent PRESSURE_HIGH events
        from datetime import timedelta
        import csv as _csv
        next_pump_cycle = None
        try:
            _high_times = []
            with open(EVENTS_FILE) as _f:
                for _row in _csv.DictReader(_f):
                    if _row.get('event_type') == 'PRESSURE_HIGH':
                        try:
                            _high_times.append(datetime.fromisoformat(_row['timestamp']))
                        except Exception:
                            pass
            if len(_high_times) >= 4:
                _intervals = [(_high_times[i+1] - _high_times[i]).total_seconds()
                              for i in range(len(_high_times) - 1)]
                _median = sorted(_intervals)[len(_intervals) // 2]
                _typical = [iv for iv in _intervals if abs(iv - _median) < 120]
                if _typical:
                    _avg = sum(_typical) / len(_typical)
                    _predicted = _high_times[-1] + timedelta(seconds=_avg)
                    if _predicted > datetime.now():
                        next_pump_cycle = _predicted
        except Exception:
            pass

        # Predict next backflush from historical NOTIFY_BACKFLUSH events
        next_backflush = None
        try:
            from monitor.config import NOTIFY_BACKFLUSH_TIME_START, NOTIFY_BACKFLUSH_TIME_END
            _bf_start = sum(int(x) * m for x, m in zip(NOTIFY_BACKFLUSH_TIME_START.split(':'), (60, 1)))
            _bf_end   = sum(int(x) * m for x, m in zip(NOTIFY_BACKFLUSH_TIME_END.split(':'),   (60, 1)))
            _bf_dates = []
            with closing(iter_history(EVENTS_FILE, 'events')) as _ev_hist:
                for _row in _ev_hist:
                    if _row.get('event_type') == 'NOTIFY_BACKFLUSH':
                        try:
                            _ts = datetime.fromisoformat(_row['timestamp'])
                            _t  = _ts.hour * 60 + _ts.minute
                            if _bf_start <= _t <= _bf_end:
                                _d = _ts.date()
                                if not _bf_dates or (_d - _bf_dates[-1]).days > 3:
                                    _bf_dates.append(_d)
                        except Exception:
                            pass
            if len(_bf_dates) >= 2:
                _intervals = [(_bf_dates[i+1] - _bf_dates[i]).days for i in range(len(_bf_dates) - 1)]
                _median_interval = sorted(_intervals)[len(_intervals) // 2]
                from datetime import date as _date, datetime as _dt
                next_backflush = _dt.combine(_bf_dates[-1], _dt.min.time()) + timedelta(days=_median_interval)
        except Exception:
            pass

        # Estimate time to reach full tank based on 24h fill rate
        time_to_full = None
        try:
            _current_gal = tank_data.get('gallons') if tank_data and tank_data.get('status') == 'success' else None
            if _current_gal is not None and _current_gal < TANK_FULL_GALLONS:
                if stats and stats.get('tank_change_24hr') is not None and stats['tank_change_24hr'] > 0:
                    _rate_gph = stats['tank_change_24hr'] / 24.0
                    _hrs = (TANK_FULL_GALLONS - _current_gal) / _rate_gph
                    if 0 < _hrs < 168:
                        time_to_full = datetime.now() + timedelta(hours=_hrs)
        except Exception:
            pass

        # Wind forecast
        wind_forecast = None
        try:
            from monitor.weather_api import get_wind_forecast
            wind_forecast = get_wind_forecast()
        except Exception:
            pass

        # Estimated dosing (chlorine) tank depth — see docs/dosing-tank-calibration.md
        dosing_tank_depth_in = None
        try:
            from monitor.dosatron import estimate_dosing_tank_depth
            dosing_tank_depth_in = estimate_dosing_tank_depth(conservative=True)
        except Exception:
            pass

        # Estimated main-tank chlorine residual + shock-dose sizing (rough model —
        # see docs/chlorine-estimate.md). Paired with the live tank level so the
        # dose reflects the volume actually in the tank right now.
        chlorine = None
        try:
            from monitor.chlorine import read_chlorine_ppm_state, dose_summary
            _ppm, _ = read_chlorine_ppm_state()
            _tank_gal = (tank_data or {}).get('gallons')
            chlorine = dose_summary(_ppm, _tank_gal)
            chlorine['ppm'] = round(_ppm, 1)
            chlorine['tank_gallons'] = _tank_gal
        except Exception:
            pass

        return {
            'tank': tank_data,
            'pressure': pressure,
            'float': float_state,
            'relay': relay_status,
            'stats': stats,
            'events': {'headers': event_headers, 'rows': event_rows},
            'occupancy': occupancy_status,
            'reservations': reservation_list,
            'ecobee_temp': ecobee_temp,
            'gph_metrics': gph_metrics,
            'outdoor_weather': outdoor_weather,
            'next_pump_cycle': next_pump_cycle,
            'next_backflush': next_backflush,
            'time_to_full': time_to_full,
            'wind_forecast': wind_forecast,
            'dosing_tank_depth_in': dosing_tank_depth_in,
            'chlorine': chlorine,
        }
    except Exception as e:
        if debug:
            print(f"Warning: Could not fetch system status: {e}", file=sys.stderr)
        return None


def format_float_state(state):
    """Format float state"""
    return state if state else "UNKNOWN"


def format_pressure_state(state):
    """Format pressure state with explanation"""
    if state is None:
        return "UNKNOWN"
    elif state:
        return "HIGH (≥10 PSI)"
    else:
        return "LOW (<10 PSI)"


def _get_daily_summary(n=14):
    """
    Return (display_headers, formatted_rows) for the last n days of daily.csv,
    newest-first, using a curated subset of columns suitable for email.
    """
    import csv as _csv
    from monitor.config import DAILY_CSV

    if not DAILY_CSV.exists():
        return [], []
    try:
        with open(DAILY_CSV) as f:
            rows = list(_csv.DictReader(f))
        if not rows:
            return [], []

        rows = rows[-n:][::-1]  # last n days, newest first

        has_income  = any(r.get('checkout_net_income')  for r in rows)
        has_weather = any(r.get('outdoor_temp_max')      for r in rows)
        has_chlorine = any(r.get('chlorine_ppm_est')     for r in rows)

        def _fmt_date(v):
            try:
                return datetime.strptime(v, '%Y-%m-%d').strftime('%a %-d')
            except Exception:
                return v

        cols = [
            ('date',                      'Date',   _fmt_date),
            ('occupied_pct',              'Occ%',   lambda v: f"{float(v):.0f}" if v else ''),
            ('gallons_end',               'Gal',    lambda v: f"{float(v):.0f}" if v else ''),
            ('gallons_net_change',         'Δ Gal', lambda v: f"{float(v):+.0f}" if v else ''),
            ('tank_rolling_gph_avg',      'GPH',    lambda v: f"{float(v):.1f}" if v else ''),
            ('pressure_high_pct_overall', 'P-Hi%',  lambda v: f"{float(v):.1f}" if v else ''),
        ]
        if has_chlorine:
            # Estimated tank residual, and fl oz of 12% hypochlorite to reach
            # each dose target from it (see docs/chlorine-estimate.md).
            cols.append(('chlorine_ppm_est', 'Cl~',
                         lambda v: f"{float(v):.1f}" if v else ''))
            cols.append(('chlorine_floz_to_15', 'oz\u219215',
                         lambda v: f"{float(v):.0f}" if v else ''))
            cols.append(('chlorine_floz_to_10', 'oz\u219210',
                         lambda v: f"{float(v):.0f}" if v else ''))
        if has_income:
            cols.append(('checkout_net_income', 'Income',
                         lambda v: f"${float(v):.0f}" if v else ''))
        if has_weather:
            cols.append(('outdoor_temp_min', 'Lo°F',
                         lambda v: f"{float(v):.0f}" if v else ''))
            cols.append(('outdoor_temp_max', 'Hi°F',
                         lambda v: f"{float(v):.0f}" if v else ''))

        headers = [c[1] for c in cols]
        formatted_rows = []
        for row in rows:
            cells = []
            for key, _, fmt in cols:
                try:
                    cells.append(fmt(row.get(key, '')))
                except Exception:
                    cells.append('')
            formatted_rows.append(cells)

        return headers, formatted_rows
    except Exception:
        return [], []


def build_html_email(subject, message, priority, dashboard_url, chart_url, status_data=None, inline_image_link=None, ring_snapshot=False):
    """Build HTML email body with styling similar to status.html and full system status"""

    # Determine priority color
    priority_color = '#4CAF50'  # default (green)
    priority_emoji = 'ℹ️'
    if priority == 'urgent':
        priority_color = '#f44336'  # red
        priority_emoji = '🚨'
    elif priority == 'high':
        priority_color = '#ff9800'  # orange
        priority_emoji = '⚠️'

    # Parse status data
    tank_data = status_data.get('tank') if status_data else None
    pressure = status_data.get('pressure') if status_data else None
    float_state = status_data.get('float') if status_data else None
    relay_status = status_data.get('relay') if status_data else None
    stats = status_data.get('stats') if status_data else None
    events_data = status_data.get('events') if status_data else None
    occupancy_status = status_data.get('occupancy') if status_data else None
    reservation_list = status_data.get('reservations') if status_data else None
    ecobee_temp = status_data.get('ecobee_temp') if status_data else None
    dosing_tank_depth_in = status_data.get('dosing_tank_depth_in') if status_data else None
    chlorine = status_data.get('chlorine') if status_data else None

    # Get the dashboard link to use in the email
    # Add totals parameter if secret token is configured
    if DASHBOARD_EMAIL_URL:
        email_dashboard_url = DASHBOARD_EMAIL_URL
        # Add totals parameter if not already present and token exists
        if SECRET_TOTALS_TOKEN and 'totals=' not in email_dashboard_url:
            separator = '&' if '?' in email_dashboard_url else '?'
            email_dashboard_url = f"{email_dashboard_url}{separator}totals={SECRET_TOTALS_TOKEN}"
    else:
        email_dashboard_url = f"{dashboard_url}?hours={DAILY_STATUS_EMAIL_CHART_HOURS}"
        if SECRET_TOTALS_TOKEN:
            email_dashboard_url += f"&totals={SECRET_TOTALS_TOKEN}"

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{subject}</title>
    <style>
        body {{
            font-family: 'Consolas', 'Monaco', 'Courier New', monospace;
            background: #1a1a1a;
            color: #e0e0e0;
            padding: 20px;
            line-height: 1.6;
            margin: 0;
        }}
        .container {{
            max-width: 700px;
            margin: 0 auto;
            background: #2a2a2a;
            border: 1px solid #444;
            border-radius: 4px;
            overflow: hidden;
        }}
        .header {{
            background: {priority_color};
            color: white;
            padding: 20px;
            text-align: center;
        }}
        .header h1 {{
            margin: 0;
            font-size: 20px;
            font-weight: bold;
        }}
        .dashboard-link {{
            background: #1a1a1a;
            border: 1px solid #444;
            padding: 12px;
            margin: 20px 0 0 0;
            border-radius: 4px;
            text-align: center;
        }}
        .dashboard-link a {{
            color: #4CAF50;
            text-decoration: none;
            font-weight: bold;
            font-size: 14px;
        }}
        .dashboard-link a:hover {{
            text-decoration: underline;
        }}
        .content {{
            padding: 20px;
        }}
        .alert-box {{
            background: #1a1a1a;
            border-left: 4px solid {priority_color};
            padding: 15px;
            margin: 20px 0;
            border-radius: 4px;
        }}
        .alert-message {{
            font-size: 16px;
            margin: 0;
        }}
        .chart {{
            margin: 20px 0;
            text-align: center;
        }}
        .chart img {{
            max-width: 100%;
            height: auto;
            border: 1px solid #444;
            border-radius: 4px;
        }}
        .button {{
            display: inline-block;
            background: #4CAF50;
            color: white;
            padding: 12px 24px;
            text-decoration: none;
            border-radius: 4px;
            margin: 10px 0;
            font-weight: bold;
        }}
        .button:hover {{
            background: #45a049;
        }}
        .footer {{
            background: #1a1a1a;
            padding: 15px;
            text-align: center;
            font-size: 12px;
            color: #888;
            border-top: 1px solid #444;
        }}
        .timestamp {{
            color: #888;
            font-size: 14px;
            margin-top: 10px;
        }}
        .section {{
            background: #1a1a1a;
            border: 1px solid #444;
            padding: 15px;
            margin: 15px 0;
            border-radius: 4px;
        }}
        .section h2 {{
            color: #4CAF50;
            font-size: 16px;
            margin: 0 0 12px 0;
            border-bottom: 1px solid #444;
            padding-bottom: 6px;
        }}
        .status-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 12px;
        }}
        .status-item {{
            background: #2a2a2a;
            padding: 10px;
            border-radius: 4px;
            border-left: 3px solid #4CAF50;
        }}
        .status-label {{
            color: #888;
            font-size: 11px;
            margin-bottom: 4px;
        }}
        .status-value {{
            color: #e0e0e0;
            font-size: 14px;
            font-weight: bold;
        }}
        .positive {{
            color: #4CAF50;
        }}
        .negative {{
            color: #ff9800;
        }}
        .tank-bar {{
            background: #1a1a1a;
            height: 30px;
            border-radius: 4px;
            overflow: hidden;
            position: relative;
            margin: 10px 0;
        }}
        .tank-fill {{
            background: linear-gradient(to right, #2196F3, #4CAF50);
            height: 100%;
            display: flex;
            align-items: center;
            justify-content: center;
            color: white;
            font-weight: bold;
            font-size: 13px;
        }}
        .tank-label {{
            position: absolute;
            width: 100%;
            text-align: center;
            line-height: 30px;
            color: #e0e0e0;
            font-weight: bold;
            font-size: 13px;
            z-index: 1;
        }}
        .relay-warning {{
            background: #f44336;
            color: white;
            padding: 12px;
            margin: 15px 0;
            border-radius: 4px;
            font-weight: bold;
            font-size: 15px;
            text-align: center;
        }}
        table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 11px;
            background: #1a1a1a;
            margin-top: 10px;
        }}
        th {{
            background: #333;
            color: #4CAF50;
            padding: 8px 4px;
            text-align: left;
            border-bottom: 2px solid #444;
            font-size: 10px;
            vertical-align: bottom;
            white-space: nowrap;
        }}
        th .vertical-text {{
            writing-mode: vertical-rl;
            transform: rotate(180deg);
            text-align: left;
            min-height: 60px;
            display: inline-block;
        }}
        td {{
            padding: 6px 4px;
            border-bottom: 1px solid #333;
            font-size: 10px;
        }}
        td:first-child {{
            width: 1%;
            white-space: nowrap;
        }}
        tr:hover {{
            background: #2a2a2a;
        }}
        .table-container {{
            overflow-x: auto;
            max-height: 400px;
            overflow-y: auto;
            border: 1px solid #444;
            border-radius: 4px;
        }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>{subject}</h1>
        </div>

        <div class="content">
"""

    # Add status display (epaper.jpg) at the top, before the alert message
    if chart_url:
        html += """
            <div style="margin: 15px 0; text-align: center;">
                <img src="cid:chart_image" alt="Status Display" style="max-width: 100%; height: auto; border: 1px solid #444; border-radius: 4px;">
            </div>
"""

    if ring_snapshot:
        html += """
            <div style="margin: 10px 0 15px; text-align: center;">
                <img src="cid:ring_image" alt="Ring Camera" style="max-width: 100%; height: auto; border: 1px solid #444; border-radius: 4px;">
            </div>
"""

    # Add relay warnings if any are ON
    if relay_status:
        warnings = []
        if relay_status.get('supply_override') == 'ON':
            warnings.append("⚠️ SUPPLY OVERRIDE IS ON")
        if relay_status.get('bypass') == 'ON':
            warnings.append("⚠️ BYPASS IS ON")

        for warning in warnings:
            html += f"""
            <div class="relay-warning">{warning}</div>
"""

    html += f"""
            <div class="alert-box">
                <p class="alert-message">{message}</p>
            </div>
"""

    # Inline snapshot image (e.g. timelapse snapshot), linked to timelapse page
    if inline_image_link:
        html += f"""
            <div style="margin: 20px 0; text-align: center;">
                <a href="{inline_image_link}" style="display: block;">
                    <img src="cid:inline_image" alt="Snapshot"
                         style="max-width: 100%; height: auto; display: block;
                                border-radius: 4px; border: 1px solid #444;">
                </a>
                <div style="margin-top: 8px;">
                    <a href="{inline_image_link}"
                       style="color: #4CAF50; font-size: 13px; text-decoration: none;">
                        ▶ Watch timelapse →
                    </a>
                </div>
            </div>
"""

    # Add sensor status if available
    if pressure is not None or float_state is not None:
        now_dt = datetime.now()
        html += """
            <div class="section">
                <h2>SENSORS</h2>
                <div class="status-grid">
"""
        # Tank Data (age + deltas)
        if stats and (stats.get('tank_change_1hr') is not None or stats.get('tank_change_24hr') is not None):
            last_updated = tank_data.get('last_updated') if tank_data else None
            age_note = ''
            if last_updated:
                if isinstance(last_updated, str):
                    last_updated = datetime.fromisoformat(last_updated)
                age_min = int((now_dt - last_updated).total_seconds() / 60)
                age_note = f' <span style="color:#888;font-size:11px;">({age_min} min ago)</span>'
            c1  = stats.get('tank_change_1hr')
            c24 = stats.get('tank_change_24hr')
            c1_s  = (f'<span style="color:{"#4CAF50" if c1  >= 0 else "#f44336"};font-weight:bold;">{c1:+.0f}</span>' if c1  is not None else '—')
            c24_s = (f'<span style="color:{"#4CAF50" if c24 >= 0 else "#f44336"};font-weight:bold;">{c24:+.0f}</span>' if c24 is not None else '—')
            html += f"""
                    <div class="status-item">
                        <div class="status-label">Tank Data{age_note}</div>
                        <div style="font-size:13px;margin-top:4px;">1h: {c1_s} gal &nbsp; 24h: {c24_s} gal</div>
                    </div>
"""
        # Depth
        if tank_data and tank_data.get('status') == 'success' and tank_data.get('depth') is not None:
            depth = tank_data['depth']
            percentage = tank_data['percentage']
            html += f"""
                    <div class="status-item">
                        <div class="status-label">Depth</div>
                        <div class="status-value">{depth:.2f}" / {TANK_HEIGHT_INCHES}" ({percentage:.1f}%)</div>
                    </div>
"""
        # Dosing tank (estimated, from dosatron clicks — see docs/dosing-tank-calibration.md)
        if dosing_tank_depth_in is not None:
            from monitor.config import DOSING_TANK_CAPACITY_GALLONS, DOSING_TANK_GAL_PER_INCH
            _dos_full_in = DOSING_TANK_CAPACITY_GALLONS / DOSING_TANK_GAL_PER_INCH
            dos_color = '#f44336' if dosing_tank_depth_in <= 6 else ('#ff9800' if dosing_tank_depth_in <= 12 else '#4CAF50')
            html += f"""
                    <div class="status-item" style="border-left-color: {dos_color};">
                        <div class="status-label">Dosing Tank (est.)</div>
                        <div class="status-value">{dosing_tank_depth_in:.1f}" / {_dos_full_in:.0f}"</div>
                        <div style="margin-top:2px;font-size:11px;color:#555;">from click count, not a sensor — see docs</div>
                    </div>
"""
        # Main tank chlorine estimate + how much 12% hypochlorite to add to reach
        # each target. Rough model (see docs/chlorine-estimate.md) — the dose is
        # stated in fl oz and cups because that is what someone on site can measure.
        if chlorine and chlorine.get('ppm') is not None:
            _cl_ppm = chlorine['ppm']
            _cl_color = '#f44336' if _cl_ppm < 4 else ('#ff9800' if _cl_ppm < 7 else '#4CAF50')
            _hi, _lo = chlorine.get('floz_high'), chlorine.get('floz_low')
            _dose_lines = []
            if _hi is not None:
                _dose_lines.append(f"&rarr;{chlorine['target_high']:.0f} ppm: <b>{_hi:.0f} fl oz</b> ({_hi/8:.1f} cup)")
            if _lo is not None:
                _dose_lines.append(f"&rarr;{chlorine['target_low']:.0f} ppm: {_lo:.0f} fl oz ({_lo/8:.1f} cup)")
            _dose_html = ' &nbsp;|&nbsp; '.join(_dose_lines)
            html += f"""
                    <div class="status-item" style="border-left-color: {_cl_color};">
                        <div class="status-label">Tank Chlorine (est.)</div>
                        <div class="status-value">~{_cl_ppm:.1f} ppm?</div>
                        <div style="margin-top:2px;font-size:12px;">{chlorine['percent']:.0f}% chlorine to add &mdash; {_dose_html}</div>
                        <div style="margin-top:2px;font-size:11px;color:#555;">rough model, wide error bars — see docs</div>
                    </div>
"""
        # Float switch
        if float_state is not None:
            from monitor.gpio_helpers import FLOAT_STATE_FULL
            float_color = '#4CAF50' if float_state == FLOAT_STATE_FULL else '#ff9800'
            html += f"""
                    <div class="status-item" style="border-left-color: {float_color};">
                        <div class="status-label">Float Switch</div>
                        <div class="status-value">{format_float_state(float_state)}</div>
                    </div>
"""
        # Pressure
        if pressure is not None:
            pressure_color = '#4CAF50' if pressure else '#ff9800'
            html += f"""
                    <div class="status-item" style="border-left-color: {pressure_color};">
                        <div class="status-label">Pressure</div>
                        <div class="status-value">{format_pressure_state(pressure)}</div>
                    </div>
"""
        # Pressure HIGH — 2h/12h/24h table (matches dashboard)
        if stats and stats.get('pressure_high_pct_24hr') is not None:
            p2h  = f"{stats['pressure_high_pct_2hr']:.1f}%"  if stats.get('pressure_high_pct_2hr')  is not None else '—'
            p12h = f"{stats['pressure_high_pct_12hr']:.1f}%" if stats.get('pressure_high_pct_12hr') is not None else '—'
            p24h = f"{stats['pressure_high_pct_24hr']:.1f}%"
            html += f"""
                    <div class="status-item">
                        <div class="status-label">Pressure HIGH</div>
                        <table style="border-collapse:collapse;margin-top:6px;font-size:13px;width:100%;table-layout:fixed;">
                            <tr style="color:#888;"><td style="text-align:center;padding:2px 0;">2h</td><td style="text-align:center;padding:2px 0;">12h</td><td style="text-align:center;padding:2px 0;">24h</td></tr>
                            <tr style="font-weight:bold;color:#e0e0e0;font-size:15px;">
                                <td style="text-align:center;padding:2px 0;">{p2h}</td><td style="text-align:center;padding:2px 0;">{p12h}</td><td style="text-align:center;padding:2px 0;">{p24h}</td>
                            </tr>
                        </table>
                    </div>
"""
        # Next pump cycle
        next_pump_cycle = status_data.get('next_pump_cycle') if status_data else None
        if next_pump_cycle:
            mins_away = int((next_pump_cycle - now_dt).total_seconds() / 60)
            html += f"""
                    <div class="status-item">
                        <div class="status-label">Next Pump Cycle</div>
                        <div class="status-value">{next_pump_cycle.strftime('%-I:%M %p')} <span style="color:#888;font-size:12px;">(in {mins_away} min)</span></div>
                    </div>
"""
        # Next backflush
        next_backflush = status_data.get('next_backflush') if status_data else None
        if next_backflush:
            bf_days = (next_backflush - now_dt).total_seconds() / 86400
            if bf_days < -1:
                bf_note = f'<span style="color:#f44336;font-size:12px;">({int(-bf_days)}d overdue)</span>'
            elif bf_days < 0:
                bf_note = '<span style="color:#ff9800;font-size:12px;">(today)</span>'
            else:
                bf_note = f'<span style="color:#888;font-size:12px;">(in {int(bf_days)}d)</span>'
            html += f"""
                    <div class="status-item">
                        <div class="status-label">Next Backflush</div>
                        <div class="status-value">{next_backflush.strftime('%a %b %-d')} {bf_note}</div>
                    </div>
"""
        # Well GPH
        gph_metrics = status_data.get('gph_metrics') if status_data else None
        if gph_metrics and (gph_metrics.get('slow_fill_gph') or gph_metrics.get('fast_fill_gph')):
            gph_parts = []
            gph_parts.append(f"Slow: {gph_metrics['slow_fill_gph']:.0f} GPH" if gph_metrics.get('slow_fill_gph') else "Slow: N/A")
            gph_parts.append(f"Fast: {gph_metrics['fast_fill_gph']:.0f} GPH" if gph_metrics.get('fast_fill_gph') else "Fast: N/A")
            html += f"""
                    <div class="status-item">
                        <div class="status-label">Well GPH (3-week avg)</div>
                        <div class="status-value" style="font-size: 12px;">{' • '.join(gph_parts)}</div>
                    </div>
"""
        # Est. time to full
        time_to_full = status_data.get('time_to_full') if status_data else None
        if time_to_full:
            hrs_left = (time_to_full - now_dt).total_seconds() / 3600
            eta_str = (f"in {int(hrs_left)}h {int((hrs_left % 1) * 60)}m" if hrs_left >= 1
                       else f"in {int(hrs_left * 60)}m")
            html += f"""
                    <div class="status-item">
                        <div class="status-label">Est. Time to Full</div>
                        <div class="status-value">{time_to_full.strftime('%-I:%M %p')}</div>
                        <div style="margin-top:4px;font-size:12px;color:#888;">{time_to_full.strftime('%a %b %-d')} · {eta_str}</div>
                        <div style="margin-top:2px;font-size:11px;color:#555;">at 24h fill rate</div>
                    </div>
"""
        # Relays
        if relay_status:
            def _relay_color(state):
                return '#ff9800' if state == 'ON' else ('#4CAF50' if state == 'OFF' else '#888')
            relay_rows_html = ''.join(
                f'<tr><td style="color:#888;padding:2px 6px 2px 0;white-space:nowrap;">{lbl}</td>'
                f'<td style="font-weight:bold;color:{_relay_color(st)};padding:2px 0;">{st}</td></tr>'
                for lbl, st in [
                    ('Bypass',  relay_status.get('bypass', '—')),
                    ('Supply',  relay_status.get('supply_override', '—')),
                    ('Purge',   relay_status.get('purge', '—')),
                ]
            )
            html += f"""
                    <div class="status-item">
                        <div class="status-label">Relays</div>
                        <table style="border-collapse:collapse;margin-top:6px;font-size:13px;width:100%;">
                            {relay_rows_html}
                        </table>
                    </div>
"""
        # Occupancy
        if occupancy_status:
            occupancy_color = '#ff9800' if occupancy_status.get('occupied') else '#4CAF50'
            html += f"""
                    <div class="status-item" style="border-left-color: {occupancy_color};">
                        <div class="status-label">Occupancy</div>
                        <div class="status-value">{occupancy_status.get('status_text', 'UNKNOWN')}</div>
"""
            if occupancy_status.get('next_checkin'):
                html += f"""
                        <div class="status-label" style="margin-top: 8px; font-size: 11px;">
                            Next check-in: {occupancy_status.get('next_checkin')}
                        </div>
"""
            html += """
                    </div>
"""
        # House temps (Ecobee)
        if ecobee_temp and ecobee_temp.get('thermostats'):
            cache_time = datetime.fromisoformat(ecobee_temp['timestamp'])
            age_minutes = (now_dt - cache_time).total_seconds() / 60
            age_str = f"{int(age_minutes)}m ago" if age_minutes < 60 else f"{age_minutes/60:.1f}h ago"
            temps = [f"{d['temperature']:.0f}°F" for d in ecobee_temp['thermostats'].values()
                     if d.get('temperature') is not None]
            if temps:
                html += f"""
                    <div class="status-item" style="border-left-color: #FF9800;">
                        <div class="status-label">House Temps</div>
                        <div class="status-value">{" / ".join(temps)}</div>
                        <div class="status-label" style="margin-top: 4px; font-size: 10px; color: #666;">Updated {age_str}</div>
                    </div>
"""
        # Outdoor weather
        outdoor_weather = status_data.get('outdoor_weather') if status_data else None
        if outdoor_weather and outdoor_weather.get('temp') is not None:
            html += f"""
                    <div class="status-item" style="border-left-color: #2196F3;">
                        <div class="status-label">Outdoor Weather</div>
                        <div class="status-value">{outdoor_weather['temp']:.0f}°F / {outdoor_weather['humidity']:.0f}%</div>
                        <div class="status-label" style="margin-top: 4px; font-size: 10px;">
                            <a href="{AMBIENT_WEATHER_DASHBOARD_URL}" style="color: #2196F3;">View Dashboard ↗</a>
                        </div>
                    </div>
"""
        # Wind forecast
        wind_forecast = status_data.get('wind_forecast') if status_data else None
        if wind_forecast:
            wind_lines = ''
            for period, label in [('tonight', 'Tonight'), ('tomorrow', 'Tomorrow')]:
                w = wind_forecast.get(period)
                if w:
                    gust = f', gusts {w["gust_max"]}' if w.get('gust_max', 0) > w.get('speed_max', 0) else ''
                    wind_lines += f'<div style="font-size:13px;margin-top:4px;">{label}: {w.get("direction","")} {w.get("speed_min","")}–{w.get("speed_max","")} mph{gust}</div>'
            if wind_lines:
                html += f"""
                    <div class="status-item" style="border-left-color: #9C27B0;">
                        <div class="status-label">Wind Forecast</div>
                        {wind_lines}
                    </div>
"""
        html += """
                </div>
            </div>
"""

    # Daily summary table
    daily_headers, daily_rows = _get_daily_summary(14)
    if daily_headers and daily_rows:
        th_style = ('background:#1a1a1a; color:#888; font-size:11px; font-weight:normal;'
                    ' padding:6px 8px; text-align:right; white-space:nowrap; border-bottom:1px solid #444;')
        td_base  = 'font-size:12px; padding:5px 8px; text-align:right; border-bottom:1px solid #333;'
        head_html = ''.join(f'<th style="{th_style}">{h}</th>' for h in daily_headers)
        body_html = ''
        for r_idx, row in enumerate(daily_rows):
            row_bg = '#2a2a2a' if r_idx % 2 == 0 else '#242424'
            cells = ''
            for c_idx, cell in enumerate(row):
                if cell.startswith('+'):
                    color = 'color:#4CAF50;'
                elif cell.startswith('-'):
                    color = 'color:#f44336;'
                elif c_idx == 0:
                    color = 'color:#e0e0e0;'
                else:
                    color = 'color:#ccc;'
                align = 'text-align:left;' if c_idx == 0 else ''
                cells += f'<td style="{td_base}{color}{align}">{cell}</td>'
            body_html += f'<tr style="background:{row_bg};">{cells}</tr>'
        html += f"""
            <div class="section">
                <h2>DAILY SUMMARY (Last {len(daily_rows)} days)</h2>
                <div class="table-container">
                    <table style="border-collapse:collapse; width:100%; font-family:monospace;">
                        <thead><tr style="background:#1a1a1a;">{head_html}</tr></thead>
                        <tbody>{body_html}</tbody>
                    </table>
                </div>
            </div>
"""

    # Add reservations table if available
    if reservation_list:
        from monitor.occupancy import format_date_short
        html += f"""
            <div class="section">
                <h2>RESERVATIONS - CURRENT & NEXT MONTH</h2>
                <div class="table-container">
                    <table>
                        <thead>
                            <tr>
                                <th>Check-In</th>
                                <th>Check-Out</th>
                                <th>Nights</th>
                                <th>Guest Type</th>
                                <th>Booking</th>
                            </tr>
                        </thead>
                        <tbody>
"""
        for res in reservation_list:
            guest_type = 'Owner' if 'Owner' in res.get('Type', '') else 'Guest'
            html += f"""
                            <tr>
                                <td>{format_date_short(res.get('Check-In', ''))}</td>
                                <td>{format_date_short(res.get('Checkout', ''))}</td>
                                <td style="text-align: center;">{res.get('Nights', '')}</td>
                                <td>{guest_type}</td>
                                <td>{res.get('Type', '')}</td>
                            </tr>
"""
        html += """
                        </tbody>
                    </table>
                </div>
            </div>
"""

    # Add recent events table if available
    if events_data and events_data.get('headers') and events_data.get('rows'):
        event_headers = events_data['headers']
        event_rows = events_data['rows']
        html += f"""
            <div class="section">
                <h2>RECENT EVENTS (Last {len(event_rows)})</h2>
                <div class="table-container">
                    <table>
                        <thead>
                            <tr>
"""
        for header in event_headers:
            html += f"""                                <th><div class="vertical-text">{header}</div></th>
"""
        html += """                            </tr>
                        </thead>
                        <tbody>
"""
        # Reverse rows to show most recent first
        for row in reversed(event_rows):
            html += """                            <tr>
"""
            for i, cell in enumerate(row):
                formatted_cell = format_human_time(cell) if i == 0 else cell
                html += f"""                                <td>{formatted_cell}</td>
"""
            html += """                            </tr>
"""
        html += """                        </tbody>
                    </table>
                </div>
            </div>
"""

    # Add dashboard and camera links if available
    if dashboard_url:
        # Add totals parameter to dashboard button if configured
        full_dashboard_url = dashboard_url
        if SECRET_TOTALS_TOKEN:
            separator = '&' if '?' in full_dashboard_url else '?'
            full_dashboard_url = f"{full_dashboard_url}{separator}totals={SECRET_TOTALS_TOKEN}"

        html += f"""
            <div style="text-align: center; margin: 20px 0;">
                <a href="{full_dashboard_url}" class="button">View Full Dashboard</a>
                <a href="https://my.wyze.com/live" class="button" style="background: #607D8B; margin-left: 10px;">📹 View Camera</a>
            </div>
"""

    # Add quick action buttons if secret tokens are configured
    action_buttons = []
    if SECRET_OVERRIDE_ON_TOKEN:
        action_buttons.append(f'<a href="{dashboard_url}control/{SECRET_OVERRIDE_ON_TOKEN}" class="button" style="background: #2196F3;">Override ON</a>')
    if SECRET_OVERRIDE_OFF_TOKEN:
        action_buttons.append(f'<a href="{dashboard_url}control/{SECRET_OVERRIDE_OFF_TOKEN}" class="button" style="background: #ff9800;">Override OFF</a>')
    if SECRET_BYPASS_ON_TOKEN:
        action_buttons.append(f'<a href="{dashboard_url}control/{SECRET_BYPASS_ON_TOKEN}" class="button" style="background: #2196F3;">Bypass ON</a>')
    if SECRET_BYPASS_OFF_TOKEN:
        action_buttons.append(f'<a href="{dashboard_url}control/{SECRET_BYPASS_OFF_TOKEN}" class="button" style="background: #ff9800;">Bypass OFF</a>')
    if SECRET_PURGE_TOKEN:
        action_buttons.append(f'<a href="{dashboard_url}control/{SECRET_PURGE_TOKEN}" class="button" style="background: #9C27B0;">Purge Now</a>')

    if action_buttons and dashboard_url:
        html += f"""
            <div style="text-align: center; margin: 20px 0;">
                <p style="color: #888; font-size: 13px; margin-bottom: 10px;">Quick Actions:</p>
                <div style="display: flex; flex-wrap: wrap; gap: 10px; justify-content: center;">
                    {' '.join(action_buttons)}
                </div>
            </div>
"""

    # Use friendly name in footer
    footer_text = f"{EMAIL_FRIENDLY_NAME} Monitoring System" if EMAIL_FRIENDLY_NAME else "Pumphouse Monitoring System"

    html += f"""
            <div class="timestamp">
                Sent: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
            </div>
        </div>

        <div class="footer">
            {footer_text}
        </div>
    </div>
</body>
</html>"""

    return html


def test_email(debug=True):
    """Send a test email to verify configuration"""
    # Get current tank gallons for the subject
    status_data = fetch_system_status(debug=debug)
    current_gal = 0
    if status_data and status_data.get('tank') and status_data['tank'].get('gallons'):
        current_gal = status_data['tank']['gallons']

    return send_email_notification(
        subject=f"🏠 Pumphouse Email Test - {current_gal:.0f} gal",
        message="Email notification system is configured and working!",
        priority='default',
        dashboard_url=DASHBOARD_URL,
        chart_url=f"{DASHBOARD_URL}api/epaper.jpg?tenant=no",
        debug=debug
    )


if __name__ == "__main__":
    # Test the email system
    print("Testing email notification system...")
    if test_email(debug=True):
        print("\n✓ Test email sent successfully!")
    else:
        print("\n✗ Failed to send test email. Check configuration.")
        sys.exit(1)
