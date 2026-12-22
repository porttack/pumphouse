#!/usr/bin/env python3
"""
Per-fill flow-rate log for filter-only mode. See monitor/fill_rate.py.

    bin/fill_rates.py                 # rebuild fill_rates.csv and list fills
    bin/fill_rates.py --all           # include non-filter-only fills too (display only)
    bin/fill_rates.py --mark 2026-12-22T10:25:13 clean --note "no water in use"
    bin/fill_rates.py --mark 2026-12-22T10:25:13 used  --note "laundry running"
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor.fill_rate import compute_fill_rates, save_flag, summary, update_fill_rates


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--all', action='store_true')
    ap.add_argument('--mark', nargs=2, metavar=('START_TS', 'clean|used'))
    ap.add_argument('--note', default=None)
    args = ap.parse_args()

    if args.mark:
        ts, kind = args.mark
        if kind not in ('clean', 'used'):
            print('second --mark arg must be clean or used', file=sys.stderr)
            return 1
        save_flag(ts, clean=(kind == 'clean'), note=args.note)
        print(f'Marked {ts} as {kind}.')
    elif args.note is not None:
        print('--note needs --mark', file=sys.stderr)
        return 1

    n = update_fill_rates()
    rows = compute_fill_rates(include_all_modes=args.all)
    if not rows:
        print('No filter-only fills recorded yet.')
        return 0
    print(f"{'start':19} {'min':>5} {'lag':>4} {'gal':>6} {'GPM win':>8} {'GPM flow':>9} "
          f"{'clean':>5} {'status':>9}  quality / note")
    for r in rows:
        mins = f"{int(r['window_s']) / 60:.1f}" if r['window_s'] != '' else '-'
        lag = f"{int(r['lag_s']) / 60:.0f}m" if r['lag_s'] != '' else '-'
        print(f"{r['start_ts']:19} {mins:>5} {lag:>4} {r['delta_gal'] or '-':>6} "
              f"{r['gpm_window'] or '-':>8} {r['gpm_flow'] or '-':>9} {r['clean'] or '-':>5} "
              f"{r['status']:>9}  {r['quality']} {r['note']}")
    s = summary(rows)
    print(f"\n{n} final fill(s). quality-ok: window max {s['ok_window']['max']} "
          f"median {s['ok_window']['median']} | flow max {s['ok_flow']['max']} "
          f"median {s['ok_flow']['median']} GPM (n={s['ok_window']['n']}); "
          f"clean-marked n={s['clean_window']['n']}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
