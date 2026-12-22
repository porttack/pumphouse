#!/usr/bin/env python3
"""Compare live system config against the copies tracked in this repo.

Checks:
  * live crontab        vs terraform/cron/crontab.example
  * installed units     vs terraform/services/pumphouse-*.service
    (/etc/systemd/system; root-only units are read via `sudo -n`)
  * cloudflared units   vs terraform/cloudflare/pi-systemd/ (tunnel token masked)

Exit 0 if everything matches, 1 on drift (details printed). Run it after
editing the crontab or a unit, or from cron to get warned.
"""
import difflib
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
EXAMPLE = REPO / 'terraform' / 'cron' / 'crontab.example'
SERVICES = REPO / 'terraform' / 'services'
CF_SERVICES = REPO / 'terraform' / 'cloudflare' / 'pi-systemd'
UNIT_DIR = Path('/etc/systemd/system')
TOKEN_RE = re.compile(r'--token \S+')


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def jobs(text):
    """Cron job lines with $VARS expanded; comments, blanks, assignments dropped."""
    env, out = {}, []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        m = re.match(r'^([A-Z_]+)=(.*)$', line)
        if m:
            val = m.group(2)
            for k in sorted(env, key=len, reverse=True):
                val = val.replace('$' + k, env[k])
            env[m.group(1)] = val
            continue
        for k in sorted(env, key=len, reverse=True):
            line = line.replace('$' + k, env[k])
        out.append(re.sub(r'\s+', ' ', line))
    return sorted(out)


def show(label, a, b, a_name, b_name):
    print(f'DRIFT: {label}')
    for l in difflib.unified_diff(a, b, a_name, b_name, lineterm=''):
        print('   ', l)


def main():
    drift = False

    live = run(['crontab', '-l'])
    if live is None:
        print('WARN: could not read live crontab')
        drift = True
    else:
        a, b = jobs(live), jobs(EXAMPLE.read_text())
        if a != b:
            show('crontab', b, a, 'repo crontab.example', 'live crontab')
            drift = True

    for repo_unit in sorted(SERVICES.glob('*.service')):
        inst = UNIT_DIR / repo_unit.name
        text = run(['cat', str(inst)]) or run(['sudo', '-n', 'cat', str(inst)])
        if text is None:
            print(f'WARN: cannot read installed {inst}')
            drift = True
        elif text.splitlines() != repo_unit.read_text().splitlines():
            show(repo_unit.name, repo_unit.read_text().splitlines(),
                 text.splitlines(), 'repo', 'installed')
            drift = True

    for repo_unit in sorted(CF_SERVICES.glob('cloudflared*')):
        if repo_unit.suffix not in ('.service', '.timer'):
            continue
        inst = UNIT_DIR / repo_unit.name
        text = run(['cat', str(inst)])
        if text is None:
            print(f'WARN: cannot read installed {inst}')
            drift = True
            continue
        text = TOKEN_RE.sub('--token <TUNNEL_TOKEN>', text)
        if text.splitlines() != repo_unit.read_text().splitlines():
            show(repo_unit.name, repo_unit.read_text().splitlines(),
                 text.splitlines(), 'repo', 'installed')
            drift = True

    installed = {p.name for p in UNIT_DIR.glob('pumphouse-*.service')}
    for name in sorted(installed - {p.name for p in SERVICES.glob('*.service')}):
        print(f'DRIFT: {name} is installed but not tracked in terraform/services/')
        drift = True

    print('config drift: found' if drift else 'config drift: none')
    return 1 if drift else 0


if __name__ == '__main__':
    sys.exit(main())
