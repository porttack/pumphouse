#!/home/pi/src/pumphouse/venv/bin/python3
"""Weekly integrity check: `restic check` on the repository structure, plus a
download of a random 5% of the stored data to confirm it reads back intact.

Appends one row to restic_check.csv, which the /backup page shows, and sends an
ntfy push on failure.
"""
import csv
import subprocess
import sys
import time
from datetime import datetime

from restic_backup import HOME, load_env, sh

LOG_CSV = HOME / '.local/share/pumphouse/restic_check.csv'
FIELDS = ['ts', 'status', 'duration_s', 'subset', 'error']
SUBSET = '5%'


def main():
    t0 = time.time()
    row = {'ts': datetime.now().isoformat(timespec='seconds'), 'subset': SUBSET}
    try:
        env = load_env()
        sh(['restic', 'unlock'], env=env, check=False)  # removes only stale locks
        sh(['nice', '-n', '15', 'restic', 'check', f'--read-data-subset={SUBSET}'], env=env)
        row['status'] = 'ok'
    except (OSError, subprocess.CalledProcessError) as e:
        row['status'] = 'FAIL'
        row['error'] = (getattr(e, 'stderr', '') or str(e)).strip()[-300:]
    row['duration_s'] = round(time.time() - t0)
    LOG_CSV.parent.mkdir(parents=True, exist_ok=True)
    new = not LOG_CSV.exists()
    with open(LOG_CSV, 'a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)
    print(row)
    if row['status'] != 'ok':
        sys.path.insert(0, str(HOME / 'src/pumphouse'))
        from monitor.ntfy import send_notification
        send_notification('Backup integrity check FAILED', row['error'][:500],
                          priority='high', tags=['warning'])
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
