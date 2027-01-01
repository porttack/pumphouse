"""
The three electric valves (all normally closed): install dates and how often each
has opened.

A count is an estimate up to COUNT_FROM plus the openings found in events.csv and
snapshots.csv since then. To record a replacement, set that valve's `installed`
and `since` to the new date and `base` to 0.

The supply valve is also wired straight to the float switch, so it opens when
either the float calls or the Pi override is on. Openings that start and end
between two log rows are missed.
"""
import csv
import gzip
from datetime import date

from monitor.config import EVENTS_FILE, SNAPSHOTS_FILE

COUNT_FROM = '2027-01-01'

# key, name, relay GPIO (BCM), install date, openings before `since`
VALVES = [
    {'key': 'supply', 'name': 'Supply valve', 'pin': 19,
     'installed': date(2025, 8, 27), 'since': COUNT_FROM, 'base': 480,
     'basis': '355 openings logged in 2026, same daily rate assumed back to install'},
    {'key': 'bypass', 'name': 'Bypass valve', 'pin': 26,
     'installed': date(2025, 11, 25), 'since': COUNT_FROM, 'base': 215,
     'basis': 'logged from Nov 28, 2025, three days after install'},
    {'key': 'purge', 'name': 'Spin-down purge valve', 'pin': 13,
     'installed': date(2025, 11, 25), 'since': COUNT_FROM, 'base': 515,
     'basis': '511 logged purges (383 of them on Dec 12, 2025, a software bug) '
              'plus a few before logging began'},
]


def _rows(path):
    """Rows of a log and of its monthly archives that reach past COUNT_FROM."""
    archives = [p for p in sorted(path.parent.glob(f'{path.stem}-*.csv.gz'))
                if p.name[len(path.stem) + 1:][:7] >= COUNT_FROM[:7]]
    for p in [*archives, path]:
        if p.exists():
            with (gzip.open if p.suffix == '.gz' else open)(p, 'rt', newline='') as f:
                yield from csv.DictReader(f)


def openings(rows):
    """{key: [timestamps]} of closed-to-open changes in time-ordered log rows.

    The first reading of a signal only sets its state; it is not an opening.
    """
    found = {v['key']: [] for v in VALVES}
    state = {'bypass': None, 'override': None, 'float': None}
    supply = None
    for r in rows:
        ts = r['timestamp']
        for key, col in (('bypass', 'relay_bypass'), ('override', 'relay_supply_override')):
            value = (r.get(col) or '').upper()
            if value in ('ON', 'OFF'):
                if key == 'bypass' and value == 'ON' and state[key] is False:
                    found['bypass'].append(ts)
                state[key] = value == 'ON'
        level = (r.get('float_state') or '').upper()
        if level:
            state['float'] = 'CALLING' in level
        if state['float'] or state['override']:
            if supply is False:
                found['supply'].append(ts)
            supply = True
        elif state['float'] is False and state['override'] is False:
            supply = False
        if r.get('event_type') == 'PURGE' or r.get('notes') == 'Purge triggered':
            found['purge'].append(ts)
    return found


def summary():
    """VALVES with `count` (openings since install) filled in."""
    rows = sorted([*_rows(EVENTS_FILE), *_rows(SNAPSHOTS_FILE)], key=lambda r: r['timestamp'])
    found = openings(rows)
    return [{**v, 'count': v['base'] + sum(ts >= v['since'] for ts in found[v['key']])}
            for v in VALVES]
