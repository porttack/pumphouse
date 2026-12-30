"""Read-only check for pending OS package upgrades (shown as a dashboard banner).

Never installs anything: upgrading is always the owner's choice.
"""
import os
import subprocess
import threading
import time

_CACHE_SECONDS = 3600
_lock = threading.Lock()
_cache = {'ts': 0.0, 'data': None}


def _compute():
    out = subprocess.run(['apt', 'list', '--upgradable'], capture_output=True,
                         text=True, timeout=30,
                         env={**os.environ, 'LC_ALL': 'C'}).stdout
    lines = [l for l in out.splitlines() if '/' in l and 'upgradable' in l]
    security = [l for l in lines if 'security' in l.split('[')[0]]
    return {
        'total': len(lines),
        'security': len(security),
        'packages': [l.split('/')[0] + (' (security)' if l in security else '')
                     for l in lines],
        'reboot_required': os.path.exists('/var/run/reboot-required'),
    }


def get_pending_updates():
    """Return {'total','security','packages','reboot_required'} (cached 1h), or None on error."""
    now = time.time()
    with _lock:
        if _cache['data'] is not None and now - _cache['ts'] < _CACHE_SECONDS:
            return _cache['data']
        try:
            _cache['data'] = _compute()
        except Exception:
            _cache['data'] = None
        _cache['ts'] = now
        return _cache['data']
