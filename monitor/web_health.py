"""
Pi health page — Flask blueprint, mounted at /health (auth required).

Current state of the Pi plus trends from system_health.log, which
system_health_monitor.sh appends to every 5 minutes. It runs on the Pi, so it is
for diagnosis; the Cloudflare worker is what reports that the Pi is down.
"""
import csv
import html
import re
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from flask import Blueprint, Response

from monitor import valve_sound, valves
from monitor.passkeys import requires_auth

health_bp = Blueprint('health', __name__)

LOG = Path(__file__).resolve().parent.parent / 'system_health.log'
TAIL_BYTES = 6_000_000          # comfortably more than 30 days
SERVICES = ['pumphouse-monitor', 'pumphouse-web', 'pumphouse-audio',
            'pumphouse-timelapse', 'cloudflared']
HOT_C = 75                      # listed as a hot spell
LIMIT_C = 80                    # the Pi 4 starts slowing itself
THROTTLE_NOW = {0x1: 'under-voltage', 0x2: 'frequency capped',
                0x4: 'throttled', 0x8: 'soft temperature limit'}

LINE = re.compile(r'^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] Temp=([\d.]+)')
LOAD = re.compile(r'\| Load=\s*([\d.]+)')
TOP = re.compile(r'\| Top=([^|]*)')
WRITTEN = re.compile(r'\| Written=(\d+)')
ERRORS = re.compile(r'\| Errors=(\d+)')


def parse(lines, since):
    """Samples newer than `since` from health log lines (warning lines are skipped)."""
    out = []
    for line in lines:
        m = LINE.match(line)
        if not m:
            continue
        ts = datetime.fromisoformat(m[1])
        if ts < since:
            continue
        load, top, written, errors = (r.search(line) for r in (LOAD, TOP, WRITTEN, ERRORS))
        out.append({'ts': ts, 'temp': float(m[2]),
                    'load': float(load[1]) if load else None,
                    'top': top[1].strip() if top else '',
                    'written': int(written[1]) if written else None,
                    'errors': int(errors[1]) if errors else None})
    return out


def hot_spells(samples):
    """Runs of samples at or above HOT_C (gaps up to 10 min), newest first."""
    spells = []
    for s in samples:
        if s['temp'] < HOT_C:
            continue
        if spells and s['ts'] - spells[-1]['end'] <= timedelta(minutes=10):
            spell = spells[-1]
        else:
            spell = {'start': s['ts'], 'peak': 0, 'top': ''}
            spells.append(spell)
        spell['end'] = s['ts']
        if s['temp'] > spell['peak']:
            spell['peak'], spell['top'] = s['temp'], s['top']
    return spells[::-1]


def written_per_day(samples):
    """{date: GB written}, from differences in the cumulative counter."""
    days, prev = {}, None
    for s in samples:
        if s['written'] is None:
            continue
        if prev is not None and s['written'] >= prev:   # smaller = card was replaced
            d = s['ts'].date()
            days[d] = days.get(d, 0) + (s['written'] - prev) / 1e6 * 1.024
        prev = s['written']
    return days


def buckets(samples, key, start, step, n):
    """Highest value of `key` in each of n time buckets (None where no data)."""
    out = [None] * n
    for s in samples:
        i = int((s['ts'] - start) / step)
        if 0 <= i < n and s[key] is not None:
            out[i] = s[key] if out[i] is None else max(out[i], s[key])
    return out


def chart(values, start, step, unit, lo, hi, limit=None, tick='%-I %p', ticks=6):
    """One-series SVG line chart with gaps, gridlines and a tooltip per bucket."""
    w, h, left, bottom, top = 860, 180, 38, 20, 8
    n, pw, ph = len(values), w - left - 4, h - bottom - top
    hi = max([hi] + [v for v in values if v is not None])
    lo = min([lo] + [v for v in values if v is not None])
    hi = lo + 4 * -(-(hi - lo) // 4)      # whole-number gridlines
    x = lambda i: left + pw * (i + .5) / n
    y = lambda v: top + ph * (1 - (v - lo) / (hi - lo))
    parts = []
    for k in range(5):
        v = lo + (hi - lo) * k / 4
        parts.append(f'<line class="grid" x1="{left}" x2="{w - 4}" y1="{y(v):.1f}" y2="{y(v):.1f}"/>'
                     f'<text x="{left - 6}" y="{y(v) + 4:.1f}" text-anchor="end">{v:.3g}</text>')
    for k in range(ticks):
        i = k * n // ticks
        at = left + pw * i / n
        parts.append(f'<line class="grid" x1="{at:.1f}" x2="{at:.1f}" y1="{top}" y2="{top + ph}"/>'
                     f'<text x="{at:.1f}" y="{h - 4}">{(start + step * i):{tick}}</text>')
    if limit is not None:
        parts.append(f'<line class="limit" x1="{left}" x2="{w - 4}" y1="{y(limit):.1f}" y2="{y(limit):.1f}"/>'
                     f'<text class="lim" x="{w - 6}" y="{y(limit) - 4:.1f}" text-anchor="end">'
                     f'slows down at {limit}{unit}</text>')
    path, pen = '', 'M'
    for i, v in enumerate(values):
        if v is None:
            pen = 'M'
            continue
        path += f'{pen}{x(i):.1f},{y(v):.1f}'
        if pen == 'M':
            path += 'h0.1'      # makes a lone point visible
        pen = 'L'
    parts.append(f'<path class="line" d="{path}"/>')
    for i, v in enumerate(values):
        if v is not None:
            parts.append(f'<rect class="hit" x="{left + pw * i / n:.1f}" y="{top}" width="{pw / n:.2f}" '
                         f'height="{ph}"><title>{(start + step * i):%a %b %-d %-I:%M %p}: '
                         f'{v:.3g}{unit}</title></rect>')
    return f'<div class="card"><svg viewBox="0 0 {w} {h}" role="img">{"".join(parts)}</svg></div>'


def _run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ''


def current_state():
    temp = _run(['vcgencmd', 'measure_temp']).partition('=')[2].partition("'")[0]
    flags = _run(['vcgencmd', 'get_throttled']).partition('=')[2]
    flags = int(flags, 16) if flags else None
    disk = shutil.disk_usage('/')
    states = _run(['systemctl', 'is-active', *SERVICES]).split()
    return {
        'temp': float(temp) if temp else None,
        'now_flags': None if flags is None else [t for b, t in THROTTLE_NOW.items() if flags & b],
        'past_flags': [t for b, t in THROTTLE_NOW.items() if flags and flags & (b << 16)],
        'load': Path('/proc/loadavg').read_text().split()[:3],
        'free_gb': disk.free / 1e9, 'used_pct': 100 * disk.used / disk.total,
        'services': dict(zip(SERVICES, states)),
    }


def read_samples(since):
    if not LOG.exists():
        return []
    with open(LOG, 'rb') as f:
        f.seek(max(0, LOG.stat().st_size - TAIL_BYTES))
        return parse(f.read().decode('utf-8', 'replace').splitlines(), since)


SOUND = {'healthy': ('good', '✓ Healthy'), 'unhealthy': ('bad', '✗ Unhealthy'),
         'untested': ('note', 'Not tested yet')}


def sound_cell(results, key):
    status, last = valve_sound.health(results, key)
    css, label = SOUND[status]
    if not last:
        return f'<td class="{css}">{label}</td>'
    heard = 'motor heard' if last['result'] == 'heard' else 'no motor sound'
    return (f'<td class="{css}">{label}<div class="note">{heard} on {html.escape(last["action"])}, '
            f'{datetime.fromisoformat(last["ts"]):%b %-d %-I:%M %p}</div></td>')


def valve_table(items, results=()):
    rows = ''.join(
        f'<tr><td>{html.escape(v["name"])}<div class="note">{html.escape(v["basis"])}</div></td>'
        f'<td>{v["installed"]:%b %-d, %Y}</td><td class="n">≈ {v["count"]:,}</td>'
        f'{sound_cell(results, v["key"])}</tr>' for v in items)
    return ('<div class="card"><table><tr><th>Valve</th><th>Installed</th><th>Times opened</th><th>Sound check</th></tr>'
            f'{rows or "<tr><td colspan=4>Could not read the logs</td></tr>"}</table>'
            '<p class="note">All three are normally closed. Counts up to Jan 1, 2027 are estimates; '
            'later openings are counted from the logs. The pumphouse mic listens for the motor each '
            'time a valve is told to move; a silent opening marks it unhealthy.</p></div>')


def render(now, state, samples, valve_items=(), valve_results=()):
    day_start, month_start = now - timedelta(hours=24), now - timedelta(days=30)
    day = [s for s in samples if s['ts'] >= day_start]
    errors = next((s['errors'] for s in reversed(samples) if s['errors'] is not None), None)

    down = [k for k, v in state['services'].items() if v != 'active']
    problems = [f'{k} is not running' for k in down] + (state['now_flags'] or [])
    if errors:
        problems.append(f'{errors} storage error messages since boot')
    if state['free_gb'] < 5:
        problems.append('disk nearly full')
    if not samples or now - samples[-1]['ts'] > timedelta(minutes=15):
        problems.append('health log has stopped updating')
    problems += [f'{v["name"]} made no sound when opened' for v in valve_items
                 if valve_sound.health(valve_results, v['key'])[0] == 'unhealthy']
    banner = (f'<div class="banner bad"><b>⚠ Needs attention</b><span>{html.escape("; ".join(problems))}</span></div>'
              if problems else '<div class="banner good"><b>✓ Healthy</b><span>nothing wrong right now</span></div>')

    def tile(big, small):
        return f'<div class="tile"><b>{big}</b><span>{small}</span></div>'

    tiles = ''.join([
        tile('—' if state['temp'] is None else f'{state["temp"]:.0f}°C', 'CPU temperature'),
        tile(state['load'][0], f'load now · {state["load"][1]} (5 min) · {state["load"][2]} (15 min) · 4 cores'),
        tile('—' if state['now_flags'] is None else (', '.join(state['now_flags']) or 'none'),
             'throttling now' + (f' · since boot: {", ".join(state["past_flags"])}' if state['past_flags'] else '')),
        tile(f'{state["free_gb"]:.0f} GB', f'free · {state["used_pct"]:.0f}% used'),
        tile('—' if errors is None else str(errors), 'storage errors since boot'),
        tile(f'{len(SERVICES) - len(down)}/{len(SERVICES)}', 'services running'),
    ])
    services = ''.join(
        f'<tr><td>{html.escape(k)}</td><td class="{"good" if v == "active" else "bad"}">'
        f'{"✓" if v == "active" else "✗"} {html.escape(v)}</td></tr>' for k, v in state['services'].items())

    # whole calendar days, so the same time of day lines up from one day to the next
    week_start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=6)
    week = [s for s in samples if s['ts'] >= week_start]

    def charts(start, step, n, tick, rows, ticks=6):
        return (f'<h3>Temperature (°C)</h3>{chart(buckets(rows, "temp", start, step, n), start, step, "°C", 30, 90, LIMIT_C, tick, ticks)}'
                f'<h3>Load average, 1 minute</h3>{chart(buckets(rows, "load", start, step, n), start, step, "", 0, 4, None, tick, ticks)}')

    spells = hot_spells(samples)
    spell_rows = ''.join(
        f'<tr><td>{s["start"]:%a %b %-d, %-I:%M %p}</td>'
        f'<td class="n">{(s["end"] - s["start"]).total_seconds() / 60 + 5:.0f} min</td>'
        f'<td class="n">{s["peak"]:.0f}°C</td><td>{html.escape(s["top"]) or "not recorded"}</td></tr>'
        for s in spells[:20]) or f'<tr><td colspan="4">None at {HOT_C}°C or above</td></tr>'
    writes = written_per_day(samples)
    write_rows = ''.join(
        f'<tr><td>{d:%a %b %-d}{" (so far)" if d == now.date() else ""}</td><td class="n">{gb:.1f} GB</td></tr>'
        for d, gb in sorted(writes.items(), reverse=True)[:14]) or '<tr><td>Collecting data</td></tr>'

    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="300">
<title>Pi Health</title>
<style>
:root{{--bg:#f9f9f7;--fg:#0b0b0b;--mut:#6b6b70;--card:#fcfcfb;--bd:#e3e3e0;--line:#2a78d6;--ok:#006300;--bad:#d03b3b}}
@media(prefers-color-scheme:dark){{:root{{--bg:#0d0d0d;--fg:#fff;--mut:#9a9aa2;--card:#1a1a19;--bd:#2c2c2a;--line:#3987e5;--ok:#0ca30c;--bad:#e66767}}}}
body{{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif}}
main{{max-width:900px;margin:0 auto}}h1{{font-size:1.4rem;margin:.2rem 0 1rem}}
h2{{font-size:1rem;margin:1.6rem 0 .5rem;color:var(--mut);text-transform:uppercase;letter-spacing:.04em}}
h3{{font-size:.9rem;margin:.8rem 0 .3rem}}a{{color:var(--line)}}
.tiles{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}}
.tile,.card{{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:10px 12px}}
.tile b{{display:block;font-size:1.3rem}}.tile span,.note{{color:var(--mut);font-size:.8rem}}
.card{{overflow-x:auto}}svg{{display:block;width:100%;height:auto;min-width:560px}}
svg text{{fill:var(--mut);font-size:11px}}.grid{{stroke:var(--bd)}}
.line{{fill:none;stroke:var(--line);stroke-width:2;stroke-linejoin:round;stroke-linecap:round}}
.limit{{stroke:var(--bad);stroke-dasharray:4 4}}svg text.lim{{fill:var(--fg)}}
.hit{{fill:transparent}}.hit:hover{{fill:var(--mut);fill-opacity:.25}}
table{{border-collapse:collapse;width:100%;font-size:.88rem}}th,td{{padding:5px 8px;text-align:left;border-bottom:1px solid var(--bd)}}
th{{color:var(--mut)}}td.n{{text-align:right;font-variant-numeric:tabular-nums}}
.banner{{display:flex;flex-wrap:wrap;gap:4px 14px;align-items:baseline;padding:12px 14px;border-radius:10px;border:1px solid var(--bd);margin-bottom:12px}}
.banner.good{{border-color:var(--ok)}}.banner.bad{{border-color:var(--bad)}}
.good{{color:var(--ok)}}.bad{{color:var(--bad)}}
</style></head><body><main>
<h1>Pi health</h1>
{banner}
<div class="tiles">{tiles}</div>
<h2>Electric valves</h2>
{valve_table(valve_items, valve_results)}
<h2>Last 24 hours</h2>
{charts(day_start, timedelta(minutes=5), 288, '%-I %p', day)}
<h2>Last 7 days (highest reading each 15 minutes)</h2>
{charts(week_start, timedelta(minutes=15), 672, '%a %b %-d', week, 7)}
<h2>Last 30 days (highest reading each hour)</h2>
{charts(month_start, timedelta(hours=1), 720, '%b %-d', samples)}
<h2>Hot spells, last 30 days</h2>
<div class="card"><table><tr><th>Started</th><th>Lasted</th><th>Peak</th><th>Busiest process at the peak</th></tr>{spell_rows}</table></div>
<h2>Written to the card per day</h2>
<div class="card"><table>{write_rows}</table></div>
<h2>Services</h2>
<div class="card"><table>{services}</table></div>
<p class="note">From system_health.log, sampled every 5 minutes. See also <a href="/backup">backups</a> and
<a href="/internet">internet uptime</a>.</p>
</main></body></html>"""


@health_bp.route('/health')
@requires_auth
def health_page():
    now = datetime.now()
    try:
        valve_items = valves.summary()
    except (OSError, KeyError, ValueError, csv.Error):
        valve_items = []        # a bad log file must not take the health page down
    return Response(render(now, current_state(), read_samples(now - timedelta(days=30)), valve_items,
                           valve_sound.read_results()),
                    mimetype='text/html')
