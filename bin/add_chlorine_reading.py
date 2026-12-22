#!/usr/bin/env python3
"""
Log a measured chlorine reading (test strip or titration) next to the model's
estimate at the same moment. These pairs are the data a seasonal correction will
eventually be fitted to; see docs/chlorine-estimate.md.

The live ppm estimate is NOT changed unless you pass --anchor.

Usage:
    bin/add_chlorine_reading.py 0.5-1.0 --dilution 1:3        # 1 part tank, 3 parts water
    bin/add_chlorine_reading.py 0.5-1.0 --sample 25            # sample was 25% of the mix
    bin/add_chlorine_reading.py 3 --dilution 1:1 --where "top of tank"
    bin/add_chlorine_reading.py 4 --method titration --anchor
    bin/add_chlorine_reading.py 2 --ago 3h --note "after rain"
    bin/add_chlorine_reading.py --list
"""
import argparse
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor.chlorine import read_readings, record_reading


def parse_range(text):
    m = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*(?:[-–]\s*(\d+(?:\.\d+)?))?\s*', text)
    if not m:
        raise argparse.ArgumentTypeError("use e.g. 3 or 0.5-1.0")
    lo = float(m.group(1))
    hi = float(m.group(2)) if m.group(2) else None
    return lo, hi


def parse_dilution(text):
    """'1:3' (tank:water) or a plain multiplier like '4'."""
    m = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)\s*', text)
    if m:
        a, b = float(m.group(1)), float(m.group(2))
        if a <= 0:
            raise argparse.ArgumentTypeError("tank part must be > 0")
        return (a + b) / a
    try:
        return float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("use 1:3 or a multiplier like 4")


def parse_ago(text):
    m = re.fullmatch(r'(\d+(?:\.\d+)?)\s*([mhd])', text.strip().lower())
    if not m:
        raise argparse.ArgumentTypeError("use e.g. 90m, 6h, 2d")
    return timedelta(**{{'m': 'minutes', 'h': 'hours', 'd': 'days'}[m.group(2)]: float(m.group(1))})


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('reading', nargs='?', type=parse_range,
                    help='what the strip/titration showed: 3 or 0.5-1.0 (ppm, before undoing dilution)')
    g = ap.add_mutually_exclusive_group()
    g.add_argument('--dilution', type=parse_dilution, default=1.0,
                   help='1:3 (1 part tank, 3 parts water) or a multiplier like 4')
    g.add_argument('--sample', type=float, metavar='PCT',
                   help='tank water was PCT percent of the mix (25 = 1:3)')
    ap.add_argument('--method', default='strip', choices=['strip', 'titration', 'other'])
    ap.add_argument('--where', default='', help='sample location, e.g. "top of tank", "house tap"')
    ap.add_argument('--ago', type=parse_ago, default=None, help='measured this long ago')
    ap.add_argument('--note', default='')
    ap.add_argument('--anchor', action='store_true',
                    help='also set the live ppm estimate to this reading')
    ap.add_argument('--list', action='store_true', help='list recorded readings and exit')
    args = ap.parse_args()

    if args.list:
        rows = read_readings()
        if not rows:
            print('No readings recorded.')
            return 0
        print(f"{'when':17} {'method':9} {'measured':>12} {'model':>6} {'resid':>6}  where / note")
        for r in rows:
            rng = f"{r['ppm_low']:.1f}-{r['ppm_high']:.1f}" if r['ppm_low'] != r['ppm_high'] \
                else f"{r['ppm_mid']:.1f}"
            model = f"{r['model_ppm']:.1f}" if r.get('model_ppm') is not None else '-'
            res = f"{r['residual']:+.1f}" if r.get('residual') is not None else '-'
            extra = ' / '.join(x for x in (r.get('location'), r.get('note')) if x)
            print(f"{r['ts'][:16]:17} {r['method']:9} {rng:>12} {model:>6} {res:>6}  {extra}")
        return 0

    if args.reading is None:
        ap.print_usage()
        return 1
    dilution = 100.0 / args.sample if args.sample else args.dilution
    if args.sample and not 0 < args.sample <= 100:
        print('Error: --sample must be between 0 and 100', file=sys.stderr)
        return 1
    lo, hi = args.reading
    ts = datetime.now() - args.ago if args.ago else None
    try:
        r = record_reading(lo, hi, dilution=dilution, method=args.method,
                           location=args.where, ts=ts, note=args.note, anchor=args.anchor)
    except ValueError as e:
        print(f'Error: {e}', file=sys.stderr)
        return 1

    rng = f"{r['ppm_low']:.1f}-{r['ppm_high']:.1f}" if r['ppm_low'] != r['ppm_high'] else f"{r['ppm_mid']:.1f}"
    print(f"Recorded {args.method}: strip {lo:g}{'-%g' % hi if hi else ''} x{dilution:g} "
          f"= {rng} ppm (mid {r['ppm_mid']:.1f}) at {r['ts'][:16]}")
    if r['model_ppm'] is not None:
        print(f"  model said {r['model_ppm']:.1f} ppm -> residual {r['residual']:+.1f}")
    else:
        print('  no model estimate available for that time')
    print('  estimate ' + ('SET to measured value' if r['anchored'] else 'unchanged (use --anchor to set it)'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
