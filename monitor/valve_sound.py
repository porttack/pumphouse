"""
Listen for each electric valve's motor when it is told to move.

A working valve whines for a few seconds: a rise in 1-6 kHz noise. The audio
listener (monitor.dosatron) feeds this the mic stream; it watches the relay pins,
so it hears every opening however it was triggered. Results go to
valve_tests.jsonl and the audio of each test is kept in valve_clips/.

Calibrated 2027-01-01 on the spin-down purge valve: 11 openings scored 4.1-14.6 dB,
two silent bypass switches 0.5 and -3.6 dB. A closing is often masked by water
noise, so a silent one is 'unclear', never 'not_heard'.
"""
import json
import logging
import subprocess
import threading
import wave
from collections import deque
from datetime import datetime
from pathlib import Path

import numpy as np

DATA_DIR = Path.home() / '.local' / 'share' / 'pumphouse' / 'dosatron'
RESULTS_FILE = DATA_DIR / 'valve_tests.jsonl'
CLIPS_DIR = DATA_DIR / 'valve_clips'
KEEP_CLIPS = 60

RATE = 44100
FRAME = RATE // 4               # 0.25 s
BAND = (1000, 6000)             # Hz
THRESHOLD_DB = 3.0
BEFORE = 10.0                   # seconds of quiet compared against
AFTER = 14.0                    # the motor starts 0-10 s after the command
MIN_AFTER = 5.0                 # less than this is too short to judge
HOLD = 12                       # frames: the rise must last about 3 s
POLL_SECS = 1.0

PINS = {'supply': 19, 'bypass': 26, 'purge': 13}
FLOAT_PIN = 27                  # wired straight to the supply valve; low = calling

_window = np.hanning(FRAME)
_freqs = np.fft.rfftfreq(FRAME, 1 / RATE)
_mask = (_freqs >= BAND[0]) & (_freqs < BAND[1])


def frame_db(samples):
    """Energy in BAND of one FRAME of samples scaled to -1..1."""
    return 10 * np.log10((np.abs(np.fft.rfft(samples * _window))[_mask] ** 2).sum() + 1e-12)


def score(energies, at, after):
    """dB by which the loudest sustained stretch in [at, at+after) tops the level before.

    energies: one value per 0.25 s frame; at: frame index of the change.
    None if there is too little audio on either side.
    """
    before = energies[max(0, at - int(BEFORE * 4)):max(0, at - 2)]
    span = energies[at:at + int(after * 4)]
    if len(before) < 16 or len(span) < int(MIN_AFTER * 4):
        return None
    sustained = max(np.percentile(span[i:i + HOLD], 20) for i in range(len(span) - HOLD + 1))
    return float(sustained - np.median(before))


def verdict(action, db):
    if db is not None and db >= THRESHOLD_DB:
        return 'heard'
    return 'not_heard' if db is not None and action == 'open' else 'unclear'


def _read_pin(pin):
    try:
        out = subprocess.run(['gpio', '-g', 'read', str(pin)],
                             capture_output=True, text=True, timeout=1, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return out if out in ('0', '1') else None


def read_valves():
    """{valve: True if commanded open}; relays and the float switch are active low."""
    pins = {k: _read_pin(p) for k, p in PINS.items()}
    state = {k: None if v is None else v == '0' for k, v in pins.items()}
    if state['supply'] is False:
        state['supply'] = _read_pin(FLOAT_PIN) == '0'
    return state


class ValveWatcher:
    def __init__(self, read=read_valves, log=None):
        self._read = read
        self._log = log or logging.getLogger(__name__)
        keep = int((BEFORE + AFTER + 5) * 4)
        self._energies = deque(maxlen=keep)
        self._audio = deque(maxlen=keep)
        self._rest = np.empty(0, dtype=np.int16)
        self._n = 0                 # frames heard so far
        self._state = {}
        self._tests = []
        self._next_poll = 0

    def feed(self, raw):
        """Add mic audio (16-bit mono). Call with every chunk."""
        data = np.concatenate([self._rest, np.frombuffer(raw, dtype=np.int16)])
        while len(data) >= FRAME:
            frame, data = data[:FRAME], data[FRAME:]
            self._audio.append(frame)
            self._energies.append(frame_db(frame / 32768.0))
            self._n += 1
            if self._n >= self._next_poll:
                self._next_poll = self._n + int(POLL_SECS * 4)
                self._poll()
            for test in [t for t in self._tests if self._n >= t['at'] + int(t['after'] * 4)]:
                self._tests.remove(test)
                self._finish(test)
        self._rest = data

    def _poll(self):
        changed = []
        for valve, is_open in self._read().items():
            if is_open is None:
                continue
            if valve in self._state and self._state[valve] != is_open:
                changed.append((valve, 'open' if is_open else 'close'))
            self._state[valve] = is_open
        for valve, action in changed:
            # the command came up to one poll before we saw it
            at = self._n - int(POLL_SECS * 4)
            shared = False
            for t in self._tests:
                if t['valve'] == valve:         # it moved back: stop listening there
                    t['after'] = min(t['after'], (at - t['at']) / 4)
                else:                           # two valves at once: can't tell which
                    t['shared'] = shared = True
            self._tests.append({'valve': valve, 'action': action, 'at': at, 'after': AFTER,
                                'shared': shared or len(changed) > 1, 'ts': datetime.now()})
            self._log.info('VALVE %s %s: listening', valve, action)

    def _finish(self, test):
        first = self._n - len(self._energies)       # frame number of energies[0]
        at = test['at'] - first
        db = score(list(self._energies), at, test['after'])
        result = 'unclear' if test['shared'] else verdict(test['action'], db)
        clip = f'{test["valve"]}_{test["action"]}_{test["ts"]:%Y%m%d_%H%M%S}.ogg'
        record = {'ts': test['ts'].isoformat(timespec='seconds'), 'valve': test['valve'],
                  'action': test['action'], 'result': result,
                  'db': None if db is None else round(db, 1), 'clip': clip}
        audio = list(self._audio)[max(0, at - int(BEFORE * 4)):]
        self._log.info('VALVE %s %s: %s (%s dB)', test['valve'], test['action'], result, record['db'])
        threading.Thread(target=_save, args=(record, np.concatenate(audio), self._log),
                         daemon=True).start()


def _save(record, samples, log):
    try:
        CLIPS_DIR.mkdir(parents=True, exist_ok=True)
        with open(RESULTS_FILE, 'a') as f:
            f.write(json.dumps(record) + '\n')
        wav = CLIPS_DIR / (record['clip'] + '.wav')
        with wave.open(str(wav), 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(samples.tobytes())
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(wav), '-c:a', 'libopus',
                        '-b:a', '48k', str(CLIPS_DIR / record['clip'])], check=True, timeout=120)
        wav.unlink()
        clips = sorted(CLIPS_DIR.glob('*.ogg'), key=lambda p: p.stat().st_mtime)
        for old in clips[:-KEEP_CLIPS]:
            old.unlink()
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning('Could not save valve test: %s', exc)


def read_results(path=RESULTS_FILE):
    """All recorded tests, oldest first."""
    results = []
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                results.append(json.loads(line))
            except ValueError:
                pass
    return results


def health(results, valve):
    """(status, latest test that decided it). status: healthy, unhealthy or untested."""
    for r in reversed(results):
        if r.get('valve') == valve and r.get('result') in ('heard', 'not_heard'):
            return ('healthy' if r['result'] == 'heard' else 'unhealthy'), r
    return 'untested', None
