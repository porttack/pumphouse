#!/home/pi/src/pumphouse/venv/bin/python3
"""Weekly restore test: download a small sample from the latest backup, check it,
throw it away.

The sample is events.csv plus random files under /home/pi, so different parts of
the repository get read over time. `restic restore --verify` checks the restored
contents against the repository. Appends one row to restore_test.csv, which the
/backup page shows, and sends an ntfy push on failure.

This runs on the Pi with the Pi's own password, so it does NOT prove the backup
can be restored from another computer.
"""
import csv
import json
import random
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from restic_backup import HOME, load_env, sh

LOG_CSV = HOME / '.local/share/pumphouse/restore_test.csv'
FIELDS = ['ts', 'status', 'snapshot', 'files', 'bytes', 'error']
ALWAYS = str(HOME / '.local/share/pumphouse/events.csv')
SAMPLE_FILES = 25
MAX_FILE = 2_000_000


def pick(files):
    """files: {path: size}. Returns the paths to restore."""
    if ALWAYS not in files:
        raise RuntimeError(f'{ALWAYS} is missing from the snapshot')
    pool = [p for p, size in files.items()
            if p != ALWAYS and p.startswith(f'{HOME}/') and size <= MAX_FILE
            and not set(p) & set('*?[]\\\n')]   # restic reads these as patterns
    return [ALWAYS] + random.sample(pool, min(SAMPLE_FILES, len(pool)))


def run(row):
    env = load_env()
    snaps = json.loads(sh(['restic', 'snapshots', '--json'], env=env).stdout)
    snap = max(snaps, key=lambda s: s['time'])['id']
    row['snapshot'] = snap[:8]
    files = {}
    for line in sh(['restic', 'ls', '--json', snap], env=env).stdout.splitlines():
        n = json.loads(line)
        if n.get('type') == 'file':
            files[n['path']] = n.get('size', 0)
    chosen = pick(files)
    (HOME / '.cache').mkdir(exist_ok=True)   # excluded from backups
    with tempfile.TemporaryDirectory(prefix='restore-test-', dir=HOME / '.cache') as tmp:
        cmd = ['restic', 'restore', snap, '--no-cache', '--verify', '--target', tmp]
        for p in chosen:
            cmd += ['--include', p]
        sh(cmd, env=env)
        for p in chosen:
            out = Path(tmp) / p.lstrip('/')
            if not out.is_file() or out.stat().st_size != files[p]:
                raise RuntimeError(f'not restored correctly: {p}')
    row.update(status='ok', files=len(chosen), bytes=sum(files[p] for p in chosen))


def main():
    row = {'ts': datetime.now().isoformat(timespec='seconds')}
    try:
        run(row)
    except Exception as e:
        row['status'] = 'FAIL'
        row['error'] = (getattr(e, 'stderr', '') or str(e)).strip()[-300:]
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
        send_notification('Backup restore test FAILED', row['error'][:500],
                          priority='high', tags=['warning'])
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
