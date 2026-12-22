"""Read a rotated CSV (snapshots.csv / events.csv) as one continuous history.

rotate_snapshots.py moves rows older than 60 days out of the live file into
monthly archives (<prefix>-YYYY-MM.csv.gz) next to it. Anything that needs more
than ~60 days of history must read both; use iter_history() for that instead of
opening the live file directly.
"""
import csv
import gzip
from pathlib import Path


def _key(row):
    """Row identity independent of column order and blank-vs-missing columns."""
    return tuple(sorted((k, v) for k, v in row.items() if k and v not in ('', None)))


def iter_history(live_path, prefix):
    """Yield every row (as a dict) in chronological order: archives, then live file.

    live_path: the live CSV (str or Path); archives are looked up in its folder.
    prefix:    archive name prefix, 'snapshots' or 'events'.

    Rows that appear in both an archive and the live file (possible only if a
    rotation was interrupted between its two writes) are yielded once.
    Use contextlib.closing() if you may stop iterating early.
    """
    live_path = Path(live_path)
    archived = set()
    max_ts = ''

    for gz_path in sorted(live_path.parent.glob(f'{prefix}-*.csv.gz')):
        with gzip.open(gz_path, 'rt', newline='') as f:
            for row in csv.DictReader(f):
                archived.add(_key(row))
                ts = row.get('timestamp') or ''
                if ts > max_ts:
                    max_ts = ts
                yield row

    if not live_path.exists():
        return
    with open(live_path, newline='') as f:
        for row in csv.DictReader(f):
            if max_ts and (row.get('timestamp') or '') <= max_ts and _key(row) in archived:
                continue
            yield row
