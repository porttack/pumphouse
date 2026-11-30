"""Internet / power outage watcher.

Runs as a daemon thread inside pumphouse-monitor. When the internet comes back
after being out for OUTAGE_MIN_MINUTES or more, logs an INTERNET_RESTORED event
and sends an email + ntfy push stating when the internet outage and (if the Pi
lost power) the power outage started and ended. The two windows can differ:

* Internet outage = last time the Pi could reach the internet  ->  first time it
  can again (after its clock is NTP-synced, since the Pi has no RTC).
* Power outage    = last heartbeat written before the Pi rebooted -> the real
  boot time (now - /proc/uptime, valid once the clock is synced). Detected via
  a changed kernel boot_id, so a service restart does not count. A deliberate
  `reboot` looks identical and is labelled "power loss / reboot".

State persists in connectivity_state.json (timestamps are only written while the
clock is synced, so a fake-hwclock boot never corrupts them).
"""
import json
import os
import socket
import subprocess
import threading
import time
from datetime import datetime

from monitor.config import DASHBOARD_URL

OUTAGE_MIN_MINUTES = 45
CHECK_INTERVAL_SECS = 30
CLOCK_SYNC_GIVEUP_SECS = 600  # if NTP never reports synced, proceed anyway after this long up
_PROBES = [('1.1.1.1', 443), ('8.8.8.8', 443), ('9.9.9.9', 443)]
STATE_FILE = os.path.expanduser('~/.local/share/pumphouse/connectivity_state.json')


def _internet_up(timeout=3):
    for host, port in _PROBES:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def _clock_synced():
    try:
        out = subprocess.run(['timedatectl', 'show', '-p', 'NTPSynchronized', '--value'],
                             capture_output=True, text=True, timeout=5).stdout.strip()
        return out == 'yes'
    except Exception:
        return False


def _boot_id():
    try:
        with open('/proc/sys/kernel/random/boot_id') as f:
            return f.read().strip()
    except OSError:
        return None


def _uptime_secs():
    try:
        with open('/proc/uptime') as f:
            return float(f.read().split()[0])
    except (OSError, ValueError):
        return 0.0


def _load():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(state):
    try:
        tmp = STATE_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(state, f)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def _fmt_ts(ts):
    return datetime.fromtimestamp(ts).strftime('%a %b %-d %-I:%M %p')


def _fmt_dur(secs):
    mins = int(round(secs / 60))
    if mins < 60:
        return f'{mins} min'
    h, m = divmod(mins, 60)
    if h < 24:
        return f'{h}h {m:02d}m'
    d, h = divmod(h, 24)
    return f'{d}d {h}h'


def build_report(net_start, net_end, power_start=None, power_end=None):
    """Return (event_note, email_subject, email_body) for an outage."""
    has_power = power_start is not None and power_end is not None
    lines = []
    if has_power:
        lines.append(f'Power: out {_fmt_ts(power_start)} -> back {_fmt_ts(power_end)} '
                     f'({_fmt_dur(power_end - power_start)})')
    else:
        lines.append('Power: no power outage detected (Pi stayed up)')
    net_line = (f'Internet: unreachable from {_fmt_ts(net_start)} (last seen online) '
                f'-> back {_fmt_ts(net_end)} ({_fmt_dur(net_end - net_start)})')
    lines.append(net_line)
    if has_power:
        after = net_end - power_end
        if after >= 120:
            lines.append(f'Internet was still down after power returned: '
                         f'{_fmt_ts(power_end)} -> {_fmt_ts(net_end)} ({_fmt_dur(after)})')
        else:
            lines.append('Internet came back as soon as power did.')
        lines.append('While the Pi was off its internet state is unknown; the router '
                     'may have been out too.')
    note = ' | '.join(lines)
    if has_power:
        subject = (f'Outage ended: power out {_fmt_dur(power_end - power_start)}, '
                   f'internet out {_fmt_dur(net_end - net_start)}')
    else:
        subject = f'Outage ended: internet out {_fmt_dur(net_end - net_start)}'
    body = '\n'.join(lines) + (
        '\n\n"Out" times are the last time the Pi was seen online/alive (checked every '
        f'{CHECK_INTERVAL_SECS}s), so they are accurate to about a minute. '
        'A reboot looks the same as a power loss.')
    return note, subject, body


class ConnectivityWatch:
    def __init__(self, log_event_fn, notify_fn, debug=False):
        self.log_event = log_event_fn   # (event_type, notes)
        self.notify = notify_fn         # (subject, body)
        self.debug = debug
        self.state = _load()
        self.boot_id = _boot_id()
        self._boot_mono = time.monotonic()
        self._init_boot()

    def _init_boot(self):
        s = self.state
        if s.get('boot_id') and self.boot_id and s['boot_id'] != self.boot_id:
            # System rebooted since last run: Pi was down from its last heartbeat until now.
            # Keep an earlier pending power window if we rebooted again before reporting.
            if 'power_start' not in s and s.get('last_alive'):
                s['power_start'] = s['last_alive']
        s['boot_id'] = self.boot_id
        _save(s)

    def tick(self):
        s = self.state
        up = _internet_up()
        synced = _clock_synced()
        waited_too_long = (time.monotonic() - self._boot_mono) > CLOCK_SYNC_GIVEUP_SECS
        clock_ok = synced or waited_too_long
        now = time.time()

        if not clock_ok:
            return  # fake-hwclock time: never write timestamps or evaluate outages

        if not up:
            # Heartbeat only (Pi alive, internet down): leaves last_online untouched.
            s['last_alive'] = now
            _save(s)
            return

        # Internet is up and the clock is trustworthy.
        last_online = s.get('last_online')
        if last_online and (now - last_online) >= OUTAGE_MIN_MINUTES * 60:
            power_start = s.get('power_start')
            power_end = None
            if power_start is not None:
                power_end = now - _uptime_secs()  # real boot time
                if power_end < power_start:       # sanity (e.g. giveup path with bad clock)
                    power_start = power_end = None
            # Clear + persist first so a crash can't cause duplicate emails.
            s.pop('power_start', None)
            s['last_online'] = s['last_alive'] = now
            _save(s)
            note, subject, body = build_report(last_online, now, power_start, power_end)
            try:
                self.log_event('INTERNET_RESTORED', note)
            except Exception as e:
                print(f'connectivity: event log failed: {e}', flush=True)
            try:
                self.notify(subject, body)
            except Exception as e:
                print(f'connectivity: notify failed: {e}', flush=True)
            return

        s['last_online'] = s['last_alive'] = now
        s.pop('power_start', None)  # short gap: not reportable
        _save(s)

    def run_forever(self):
        while True:
            try:
                self.tick()
            except Exception as e:
                print(f'connectivity: tick error: {e}', flush=True)
            time.sleep(CHECK_INTERVAL_SECS)


def start(log_event_fn, notify_fn, debug=False):
    w = ConnectivityWatch(log_event_fn, notify_fn, debug)
    threading.Thread(target=w.run_forever, daemon=True, name='connectivity-watch').start()
    return w
