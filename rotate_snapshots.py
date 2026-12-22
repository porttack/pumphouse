#!/usr/bin/env python3
"""
Monthly rotation for snapshots.csv and events.csv.

Keeps the last 60 days of data in each live file.
Older rows are archived by month to:
    ~/.local/share/pumphouse/snapshots-YYYY-MM.csv.gz
    ~/.local/share/pumphouse/events-YYYY-MM.csv.gz

Usage:
    rotate_snapshots.py             # rotate
    rotate_snapshots.py --dry-run   # report what would happen; write nothing

Safety properties:
  * Idempotent: rows already present in an archive are not added again, so a
    run that died between the archive write and the live-file rewrite can
    simply be re-run.
  * Archive columns: if an existing archive has a different header than the
    live file (columns added since), the archive is rewritten with the union
    of both headers; old rows get blanks. Rows are never misaligned.
  * Archives are written to a temp file and swapped in with os.replace.
  * The live file is also swapped in atomically, and only if it has not grown
    since it was read (the monitor appends to it). If it changed, the live
    rewrite is skipped and nothing is lost; the next run finishes the job.
"""
import argparse
import csv
import gzip
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

DATA_DIR  = Path.home() / '.local' / 'share' / 'pumphouse'
KEEP_DAYS = 60


def _row_key(row, fieldnames):
    """Hashable identity of a row, independent of column order/missing columns."""
    return json.dumps([row.get(c) or '' for c in fieldnames])


def _read_archive(path):
    """Return (fieldnames, rows) for an existing .csv.gz archive, or ([], [])."""
    if not path.exists():
        return [], []
    with gzip.open(path, 'rt', newline='') as gz:
        reader = csv.DictReader(gz)
        return list(reader.fieldnames or []), list(reader)


def rotate(live_file: Path, prefix: str, dry_run: bool):
    tag = '[dry-run] ' if dry_run else ''
    if not live_file.exists():
        print(f"  Skipping {live_file.name}: not found")
        return

    cutoff = datetime.now() - timedelta(days=KEEP_DAYS)
    size_at_read = live_file.stat().st_size

    with open(live_file, newline='') as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        all_rows = list(reader)

    if not fieldnames or not all_rows:
        print(f"  {live_file.name}: empty, nothing to rotate")
        return

    keep_rows = []
    by_month  = defaultdict(list)

    for row in all_rows:
        if None in row:  # more fields than header: refuse rather than corrupt
            print(f"  ABORT {live_file.name}: row with extra fields at "
                  f"{row.get('timestamp')!r}; not rotating")
            return
        try:
            ts = datetime.fromisoformat(row['timestamp'])
        except (KeyError, ValueError, TypeError):
            keep_rows.append(row)
            continue

        if ts >= cutoff:
            keep_rows.append(row)
        else:
            by_month[ts.strftime('%Y-%m')].append(row)

    archived_total = sum(len(v) for v in by_month.values())
    if archived_total == 0:
        print(f"  {live_file.name}: no rows older than {KEEP_DAYS} days")
        return

    print(f"  {live_file.name}: {len(all_rows)} rows, "
          f"{archived_total} older than {KEEP_DAYS} days "
          f"(cutoff {cutoff:%Y-%m-%d %H:%M}), {len(keep_rows)} stay live")

    for month_key, rows in sorted(by_month.items()):
        archive_path = DATA_DIR / f'{prefix}-{month_key}.csv.gz'
        old_fields, old_rows = _read_archive(archive_path)

        # Union of columns, existing archive order first.
        out_fields = list(old_fields) + [c for c in fieldnames if c not in old_fields]
        header_note = ''
        if old_fields and out_fields != old_fields:
            added = [c for c in out_fields if c not in old_fields]
            header_note = f"  [header widened by {len(added)}: {', '.join(added)}]"

        seen = {_row_key(r, out_fields) for r in old_rows}
        new_rows = []
        dupes = 0
        for r in rows:
            k = _row_key(r, out_fields)
            if k in seen:
                dupes += 1
                continue
            seen.add(k)
            new_rows.append(r)

        print(f"    {archive_path.name}: +{len(new_rows)} new "
              f"({dupes} already archived, {len(old_rows)} existing){header_note}")

        if dry_run or (not new_rows and out_fields == old_fields):
            continue

        tmp = archive_path.with_name(archive_path.name + '.tmp')
        with gzip.open(tmp, 'wt', newline='') as gz:
            writer = csv.DictWriter(gz, fieldnames=out_fields, restval='')
            writer.writeheader()
            writer.writerows(old_rows)
            writer.writerows(new_rows)
        os.replace(tmp, archive_path)

    if dry_run:
        print(f"  {tag}would rewrite {live_file.name} to {len(keep_rows)} rows")
        return

    # Rewrite the live file atomically, but only if the monitor hasn't appended
    # since we read it. If it has, leave the live file alone: the archives are
    # already deduped, so the next run just completes the trim.
    tmp = live_file.with_name(live_file.name + '.rotate.tmp')
    with open(tmp, 'w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, restval='')
        writer.writeheader()
        writer.writerows(keep_rows)

    if live_file.stat().st_size != size_at_read:
        tmp.unlink()
        print(f"  {live_file.name}: changed while rotating; live file left untouched "
              f"(archives are up to date, will trim next run)")
        return

    os.replace(tmp, live_file)
    print(f"  {live_file.name}: {archived_total} archived, {len(keep_rows)} remain")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--dry-run', action='store_true',
                        help='Report what would be archived; write nothing')
    args = parser.parse_args()

    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} Rotating data files "
          f"(keeping last {KEEP_DAYS} days)"
          f"{' [DRY RUN]' if args.dry_run else ''}...")
    rotate(DATA_DIR / 'snapshots.csv', 'snapshots', args.dry_run)
    rotate(DATA_DIR / 'events.csv',    'events',    args.dry_run)
    return 0


if __name__ == '__main__':
    sys.exit(main())
