#!/usr/bin/env python3
"""
Sunset timelapse daemon for pumphouse.

Runs continuously, waking each day to capture RTSP frames in a window
around sunset, then assembling them into an MP4 with ffmpeg.
The latest video is served by the web dashboard at /timelapse.

Location: Newport, OR  (44.6368 N, 124.0535 W)
"""
import os
import sys
import time
import logging
import subprocess
import shutil
import threading
from datetime import datetime, timedelta, date
from pathlib import Path
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
LOCATION_NAME  = "Newport, OR"
LOCATION_TZ    = "America/Los_Angeles"
LOCATION_LAT   = 44.6368
LOCATION_LON   = -124.0535

CAMERA_IP      = "192.168.1.81"
CAMERA_PORT    = 554

TIMELAPSE_DIR  = Path("/home/pi/timelapses")

FRAME_INTERVAL   = 20    # base seconds between captured frames
SLOWDOWN_FACTOR  = 4     # capture this many times more frames (divide interval by this)
                         # e.g. factor=4, interval=20 → 5s/frame → 1440 frames/2hr → 60s at 24fps
WINDOW_BEFORE    = 120   # minutes before sunset to start capture
WINDOW_AFTER     = 60    # minutes after sunset to stop capture
RETENTION_DAYS   = 30    # keep every day's timelapse for this many days
WEEKLY_YEARS     = 3     # after RETENTION_DAYS, keep one per ISO week for this many years
KEEP_MIN_STARS   = 4     # always keep videos with avg rating >= this (None to disable)
OUTPUT_FPS       = 24    # output video frame rate
OUTPUT_CRF       = 30    # H.264 quality (lower = better). 33 before 2026-12-30; lowered to offset veryfast
# Encoding runs on one core at low priority with a light preset, to keep the Pi
# cool. On 360 frames (2026-12-30): ~1/3 the CPU time of the x264 defaults on
# four cores, about the same wall time.
ENCODE_PRESET    = 'veryfast'
ENCODE_NICE      = ['nice', '-n', '10']
DECODE_LIMITS    = ['-threads', '1', '-filter_threads', '1']   # go before -i
ENCODE_LIMITS    = ['-preset', ENCODE_PRESET, '-threads', '1']
PREVIEW_INTERVAL = 2400  # seconds between partial preview assemblies (40 min)
CROP_BOTTOM      = 120   # pixels to remove from the bottom of each frame at capture time
                         # (source/video pixels, not display pixels; 0 = no crop)
                         # Camera is 1080p (1920×1080); 120px ≈ 11% of frame height.
                         # Removes the fire circle area for privacy.
SNAPSHOT_MINUTES_BEFORE_SUNSET = 25   # minutes before sunset to grab the snapshot JPEG
SNAPSHOT_DIR     = TIMELAPSE_DIR / 'snapshots'

# Zoom crop: bottom half of frame, horizontal 35%–85%
# Source frame after CROP_BOTTOM removal: 1920×960
ZOOM_CROP        = 'crop=960:480:672:480'   # w:h:x:y  (50% width × 50% height)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    handlers=[
        logging.FileHandler(TIMELAPSE_DIR / 'timelapse.log'),
        logging.StreamHandler(sys.stdout),
    ]
)
log = logging.getLogger('timelapse')


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def load_secrets() -> dict:
    """Load all key=value pairs from ~/.config/pumphouse/secrets.conf."""
    secrets = Path.home() / '.config' / 'pumphouse' / 'secrets.conf'
    cfg: dict = {}
    if secrets.exists():
        with open(secrets) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, v = line.split('=', 1)
                cfg[k.strip()] = v.strip()
    return cfg


def load_camera_creds():
    """Load CAMERA_USER / CAMERA_PASS from ~/.config/pumphouse/secrets.conf."""
    cfg = load_secrets()
    return cfg.get('CAMERA_USER', 'admin'), cfg.get('CAMERA_PASS', '')


def get_sunset(for_date=None):
    """Return the sunset datetime (timezone-aware) for the given date."""
    from astral import LocationInfo
    from astral.sun import sun
    tz = ZoneInfo(LOCATION_TZ)
    loc = LocationInfo(LOCATION_NAME, "Oregon", LOCATION_TZ, LOCATION_LAT, LOCATION_LON)
    if for_date is None:
        for_date = date.today()
    s = sun(loc.observer, date=for_date, tzinfo=tz)
    return s['sunset']


def assemble_timelapse(frames_dir, output_path, fps=OUTPUT_FPS):
    """
    Assemble all JPEG frames in frames_dir into an H.264 MP4.
    Skips the last frame (may still be mid-write by ffmpeg).
    Uses a thread-unique temp file so concurrent calls don't collide;
    atomically renames on success so the web server never serves a
    partially-written video. Returns True on success.
    """
    frames = sorted(frames_dir.glob('frame_*.jpg'))
    n = len(frames) - 1   # exclude the frame currently being written
    if n < 2:
        return False

    pattern = str(frames_dir / 'frame_%04d.jpg')
    tmp = output_path.with_suffix(f'.tmp{threading.get_ident()}.mp4')
    cmd = [
        *ENCODE_NICE, 'ffmpeg', '-y', *DECODE_LIMITS,
        '-framerate', str(fps),
        '-i', pattern,
        '-frames:v', str(n),   # only the completed frames
        '-c:v', 'libx264', *ENCODE_LIMITS,
        '-vf', 'scale=in_range=full:out_range=tv,format=yuv420p',
        '-crf', str(OUTPUT_CRF),
        '-movflags', '+faststart',
        str(tmp),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        log.error(f"Assembly failed: {result.stderr[-400:]}")
        tmp.unlink(missing_ok=True)
        return False
    tmp.rename(output_path)
    mb = output_path.stat().st_size / 1024 / 1024
    log.info(f"{'Preview' if n < len(frames) else 'Final'}: "
             f"{output_path.name} ({n} frames, {mb:.1f} MB)")
    return True


def _generate_zoom(source: Path) -> None:
    """Generate a zoomed crop variant of a finished timelapse MP4.
    Output is source_stem + '_zoom.mp4', e.g. 2026-03-04_1808_zoom.mp4.
    Skips silently if the zoom file already exists."""
    zoom_path = source.with_name(source.stem + '_zoom.mp4')
    if zoom_path.exists():
        return
    tmp = zoom_path.with_suffix('.tmp.mp4')
    cmd = [
        *ENCODE_NICE, 'ffmpeg', '-y', *DECODE_LIMITS, '-i', str(source),
        '-vf', ZOOM_CROP + ',scale=in_range=full:out_range=tv,format=yuv420p',
        '-c:v', 'libx264', '-crf', str(OUTPUT_CRF), *ENCODE_LIMITS,
        '-movflags', '+faststart',
        str(tmp),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        log.error(f"Zoom generation failed for {source.name}: {result.stderr[-200:]}")
        tmp.unlink(missing_ok=True)
        return
    tmp.rename(zoom_path)
    mb = zoom_path.stat().st_size / 1024 / 1024
    log.info(f"Zoom: {zoom_path.name} ({mb:.1f} MB)")


def _load_ratings():
    """Return ratings dict from ratings.json, or {} on any error."""
    import json as _json
    path = TIMELAPSE_DIR / 'ratings.json'
    try:
        with open(path) as f:
            return _json.load(f)
    except Exception:
        return {}


def _avg_rating(ratings, date_str):
    """Return average star rating for date_str, or 0 if unrated."""
    r = ratings.get(date_str, {})
    count = r.get('count', 0)
    return r.get('sum', 0) / count if count else 0


def cleanup_old(retention_days=RETENTION_DAYS, weekly_years=WEEKLY_YEARS,
                keep_min_stars=KEEP_MIN_STARS):
    """
    Tiered retention:
      - ≤ retention_days old        → keep all
      - retention_days..weekly_years → keep oldest file of each ISO week
      - older than weekly_years      → delete
    If keep_min_stars is set, any video with avg rating >= that value is
    always kept regardless of age (set to None to disable).
    Handles both YYYY-MM-DD_HHMM.mp4 and legacy YYYY-MM-DD.mp4 names.
    """
    import re as _re
    from datetime import date as _date

    today = _date.today()
    cutoff_daily  = today - timedelta(days=retention_days)
    cutoff_weekly = today - timedelta(days=weekly_years * 365)

    ratings = _load_ratings() if keep_min_stars is not None else {}

    # Collect all dated MP4s → {date: Path}
    dated = {}
    for pattern in ('????-??-??_????.mp4', '????-??-??.mp4'):
        for f in TIMELAPSE_DIR.glob(pattern):
            m = _re.match(r'(\d{4}-\d{2}-\d{2})', f.name)
            if not m:
                continue
            try:
                d = _date.fromisoformat(m.group(1))
            except ValueError:
                continue
            # Prefer new-style name if both exist for same date
            if d not in dated or '_' in f.name:
                dated[d] = f

    # For weekly zone: find the oldest file in each ISO week to keep
    keep_per_week = {}  # (iso_year, iso_week) → oldest date
    for d in sorted(dated):
        if cutoff_weekly <= d < cutoff_daily:
            key = d.isocalendar()[:2]
            if key not in keep_per_week:
                keep_per_week[key] = d

    from monitor.logger import log_event
    from monitor.config import EVENTS_FILE

    for d, f in dated.items():
        if d >= cutoff_daily:
            continue  # within daily window — keep
        if keep_min_stars is not None and _avg_rating(ratings, d.isoformat()) >= keep_min_stars:
            continue  # highly rated — keep regardless of age
        if d < cutoff_weekly:
            f.unlink()
            reason = f"Deleted timelapse {f.name}: older than {weekly_years} years"
            log.info(f"Removed (>{weekly_years}yr): {f.name}")
            log_event(EVENTS_FILE, 'TIMELAPSE_DELETED', None, None, None, None, None, None, None, reason)
            continue
        # Weekly zone: keep only the oldest of each ISO week
        key = d.isocalendar()[:2]
        if keep_per_week.get(key) != d:
            f.unlink()
            reason = f"Deleted timelapse {f.name}: weekly dedup (kept {dated[keep_per_week[key]].name})"
            log.info(f"Removed (weekly dedup): {f.name}")
            log_event(EVENTS_FILE, 'TIMELAPSE_DELETED', None, None, None, None, None, None, None, reason)


def run_todays_timelapse(start_dt=None, end_dt=None, frames_root=None):
    """
    Capture frames via RTSP for the sunset window (or a custom window when
    start_dt/end_dt are provided), assembling a preview MP4 every
    PREVIEW_INTERVAL seconds (in a background thread so frame capture is
    never paused). Final assembly runs after ffmpeg exits.

    start_dt / end_dt : timezone-aware datetimes for a custom window (e.g.
                        moonset / eclipse). When omitted the window is computed
                        from today's sunset as usual.
    frames_root       : override the parent directory for captured frames.
                        Defaults to /tmp/timelapse-frames (tmpfs, no SD wear).
                        Pass TIMELAPSE_DIR / 'frames' for long captures that
                        would exceed the 1.9 GB tmpfs limit.
    """
    tz = ZoneInfo(LOCATION_TZ)
    now = datetime.now(tz)
    custom = start_dt is not None and end_dt is not None

    if custom:
        start_time = start_dt
        end_time   = end_dt
        label_hhmm = start_dt.strftime('%H%M')
        log.info(f"Custom window: {start_time.strftime('%H:%M')}–{end_time.strftime('%H:%M %Z')}")
    else:
        sunset     = get_sunset(now.date())
        start_time = sunset - timedelta(minutes=WINDOW_BEFORE)
        end_time   = sunset + timedelta(minutes=WINDOW_AFTER)
        label_hhmm = sunset.strftime('%H%M')
        log.info(f"Sunset: {sunset.strftime('%H:%M %Z')}  "
                 f"Window: {start_time.strftime('%H:%M')}–{end_time.strftime('%H:%M')}")

    duration = int((end_time - start_time).total_seconds())

    # Sleep until the window opens
    wait = (start_time - datetime.now(tz)).total_seconds()
    if wait > 0:
        log.info(f"Sleeping {wait/60:.0f} min until capture starts …")
        time.sleep(wait)

    user, password = load_camera_creds()
    rtsp_url = (
        f"rtsp://{user}:{password}@{CAMERA_IP}:{CAMERA_PORT}"
        f"/cam/realmonitor?channel=1&subtype=0"
    )

    date_str   = start_time.strftime('%Y-%m-%d')
    _frames_root = Path(frames_root) if frames_root else Path('/tmp') / 'timelapse-frames'
    frames_dir = _frames_root / f'{date_str}_{label_hhmm}'  # unique per run; tmpfs or disk
    output     = TIMELAPSE_DIR / f'{date_str}_{label_hhmm}.mp4'
    frames_dir.mkdir(parents=True, exist_ok=True)

    effective_interval = max(1, FRAME_INTERVAL // SLOWDOWN_FACTOR)
    expected = duration // effective_interval
    log.info(f"Capturing ~{expected} frames (1/{effective_interval}s, "
             f"{SLOWDOWN_FACTOR}x slowdown) for {duration//60} min")

    vf = (f'scale=iw:ih,fps=1/{effective_interval},crop=iw:ih-{CROP_BOTTOM}:0:0'
          if CROP_BOTTOM > 0 else f'scale=iw:ih,fps=1/{effective_interval}')

    def _build_cmd(start_number, remaining):
        return [
            'ffmpeg', '-y',
            '-rtsp_transport', 'tcp',
            '-timeout', '15000000',          # socket I/O timeout (us) so a dead stream errors out
            '-probesize', '10000000',
            '-analyzeduration', '10000000',
            '-i', rtsp_url,
            '-vf', vf,
            '-t', str(int(remaining)),
            '-q:v', '2',
            '-start_number', str(start_number),
            str(frames_dir / 'frame_%04d.jpg'),
        ]

    def _run_preview():
        frames = sorted(frames_dir.glob('frame_*.jpg'))
        log.info(f"Preview assembly ({len(frames)} frames so far) …")
        assemble_timelapse(frames_dir, output)

    preview_threads = []
    STALL_SECS = 300      # kill ffmpeg if no new frame for this long
    STARTUP_GRACE = 120   # allow time to connect before stall checking
    deadline = time.time() + duration + 60   # hard wall-clock limit

    try:
        next_preview = time.time() + PREVIEW_INTERVAL
        exit_code = None
        while True:
            n_frames = len(list(frames_dir.glob('frame_*.jpg')))
            remaining = deadline - 60 - time.time()
            if remaining < 30:
                break
            proc = subprocess.Popen(_build_cmd(n_frames + 1, remaining),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            started = last_progress = time.time()
            last_count = n_frames

            # Poll until ffmpeg finishes; each preview runs in its own thread
            # using a unique temp file, so triggers are never skipped
            while proc.poll() is None:
                time.sleep(5)
                now_t = time.time()
                count = len(list(frames_dir.glob('frame_*.jpg')))
                if count != last_count:
                    last_count, last_progress = count, now_t
                stalled = (now_t - max(last_progress, started + STARTUP_GRACE)) > STALL_SECS \
                    if now_t - started > STARTUP_GRACE else False
                if stalled or now_t > deadline:
                    log.error(f"ffmpeg {'stalled (no new frames for '+str(STALL_SECS)+'s)' if stalled else 'overran deadline'}"
                              f" at {count} frames — killing")
                    proc.kill()
                    proc.wait()
                    break
                if now_t >= next_preview:
                    t = threading.Thread(target=_run_preview, daemon=True)
                    t.start()
                    preview_threads.append(t)
                    next_preview = now_t + PREVIEW_INTERVAL

            exit_code = proc.returncode
            if exit_code == 0 or time.time() > deadline - 60:
                break
            log.warning(f"ffmpeg exit={exit_code}; retrying in 10s to continue capture")
            time.sleep(10)

        frames = sorted(frames_dir.glob('frame_*.jpg'))
        log.info(f"Capture done: {len(frames)} frames (ffmpeg exit={exit_code})")

        if len(frames) < 5:
            log.error("Too few frames — skipping final assembly")
            return

        # Final assembly (main thread); join previews first so cleanup
        # doesn't delete frames out from under a still-running thread
        for t in preview_threads:
            t.join(timeout=120)
        log.info("Final assembly …")
        assemble_timelapse(frames_dir, output)
        _generate_zoom(output)

        # Save a snapshot JPEG from the assembled frames using a fixed time offset.
        # Custom windows (e.g. moonset): midpoint of window; never overwrite an
        # existing snapshot so a later sunset run can always claim the date image.
        #
        # NOTE: CLIP-based snapshot selection was removed from this path because
        # loading the CLIP model (~500 MB) immediately after a 180-minute capture
        # session caused an OOM reboot on Pi 4.  Instead, the best-frames background
        # job (triggered from the web UI or pick_best.start_pick_best) runs CLIP
        # safely in a lower-priority detached thread well after assembly completes.
        # Use "Set key snapshot" in the best-frames viewer to promote a CLIP pick.
        SNAPSHOT_DIR.mkdir(exist_ok=True)
        snapshot_path = SNAPSHOT_DIR / f'{date_str}.jpg'
        if frames and (not custom or not snapshot_path.exists()):
            if custom:
                offset_secs = duration // 2
            else:
                offset_secs = (WINDOW_BEFORE - SNAPSHOT_MINUTES_BEFORE_SUNSET) * 60
            frame_idx = max(0, min(int(offset_secs / effective_interval), len(frames) - 2))
            shutil.copy2(str(frames[frame_idx]), str(snapshot_path))
            log.info(f"Saved snapshot: frame {frame_idx} → {snapshot_path.name}")

        cleanup_old(RETENTION_DAYS)
        if not custom:
            _send_timelapse_email(snapshot_path, date_str)
        _purge_timelapse_cache()

    finally:
        for t in preview_threads:
            t.join(timeout=120)
        if frames_dir.exists():
            shutil.rmtree(frames_dir)
            log.info("Cleaned up frames")

    # After frames are cleaned up (freeing ~320 MB of tmpfs), start the
    # best-frames CLIP job from the finished MP4.  This is safe because
    # _run_job only extracts ~75 frames at 1fps (~11 MB), not the full 2160.
    # When done, promote CLIP's top pick to replace the fixed-offset snapshot.
    if not custom:
        _start_auto_clip(date_str, output, snapshot_path)
        _start_auto_score(date_str)


# ---------------------------------------------------------------------------
# Post-assembly sunset scoring
# ---------------------------------------------------------------------------
def _start_auto_score(date_str: str) -> None:
    """
    Run score_sunset.py --no-clip --write for today's date in a daemon thread,
    after the timelapse is fully assembled and frames have been cleaned up.
    Uses --no-clip so it's fast (~30 s) and low-memory; CLIP can be run manually.
    """
    def _worker():
        import subprocess as _sp
        try:
            script = Path(__file__).parent / 'scripts' / 'score_sunset.py'
            venv_python = Path(__file__).parent / 'venv' / 'bin' / 'python3'
            python = str(venv_python) if venv_python.exists() else 'python3'
            result = _sp.run(
                [python, str(script), '--no-clip', '--write', date_str],
                capture_output=True, text=True, timeout=120,
            )
            if result.returncode == 0:
                log.info(f"Auto score {date_str}: {result.stdout.strip().splitlines()[-1] if result.stdout.strip() else 'ok'}")
            else:
                log.warning(f"Auto score {date_str} failed: {result.stderr.strip()[-200:]}")
        except Exception as exc:
            log.warning(f"Auto score {date_str} error: {exc}")

    t = threading.Thread(target=_worker, daemon=True, name=f'auto-score-{date_str}')
    t.start()


# ---------------------------------------------------------------------------
# Post-assembly CLIP best-frame selection
# ---------------------------------------------------------------------------
def _start_auto_clip(date_str: str, mp4_path: Path, snapshot_path: Path) -> None:
    """
    Spin up the best-frames background job (CLIP + OpenCV) in a daemon thread.
    Called only AFTER the raw frames have been cleaned up, so CLIP loads into
    ~320 MB of newly freed RAM instead of competing with the full frame set.

    When the job finishes, CLIP's highest-scoring frame is copied over the
    fixed-offset snapshot so the thumbnail and timelapse email attachment are
    upgraded automatically.  Any failure is logged and silently ignored —
    the fixed-offset snapshot is always saved first.
    """
    def _worker():
        try:
            from monitor.pick_best import start_pick_best, get_status, BEST_DIR
            import time
            from pathlib import Path as _Path

            result = start_pick_best(date_str, str(mp4_path))
            log.info(f"Auto best-frames job: {result}")
            if result == 'already_running':
                return   # web UI triggered it first; let it run

            # Wait up to 5 minutes for completion
            for _ in range(100):
                time.sleep(3)
                st = get_status(date_str)
                if st['status'] in ('done', 'error'):
                    break

            st = get_status(date_str)
            if st['status'] != 'done':
                log.warning(f"Auto best-frames: {st}")
                return

            cl_frames = st.get('clip_frames', [])
            if not cl_frames:
                log.info("Auto best-frames: no CLIP frames, keeping fixed-offset snapshot")
                return

            best    = max(cl_frames, key=lambda f: f['score'])
            src     = _Path(BEST_DIR) / date_str / best['file']
            if src.exists():
                shutil.copy2(str(src), str(snapshot_path))
                log.info(f"Snapshot upgraded to CLIP pick: {best['file']} ({best['score']:.0%})")
        except Exception as exc:
            log.warning(f"Auto best-frames failed: {exc}")

    t = threading.Thread(target=_worker, daemon=True, name=f'auto-clip-{date_str}')
    t.start()


# ---------------------------------------------------------------------------
# Timelapse completion email
# ---------------------------------------------------------------------------
def _send_timelapse_email(snapshot_path: Path, date_str: str) -> None:
    """Send a timelapse-complete email with the snapshot inline, if configured."""
    try:
        from monitor.config import ENABLE_TIMELAPSE_EMAIL, TIMELAPSE_EMAIL_LINK, DASHBOARD_URL
        if not ENABLE_TIMELAPSE_EMAIL:
            return
    except Exception as e:
        log.warning(f"Timelapse email: could not load config: {e}")
        return

    # Gallons from latest snapshot row
    gallons = None
    try:
        import csv as _csv
        from monitor.config import DEFAULT_SNAPSHOTS_FILE
        with open(DEFAULT_SNAPSHOTS_FILE) as f:
            rows = list(_csv.DictReader(f))
        if rows:
            gallons = float(rows[-1]['tank_gallons'])
    except Exception:
        pass

    # Weather description from NWS
    weather_desc = None
    try:
        import json as _json, urllib.request as _ureq
        req = _ureq.Request(
            'https://api.weather.gov/stations/KONP/observations/latest',
            headers={'User-Agent': 'pumphouse/1.0'},
        )
        with _ureq.urlopen(req, timeout=5) as r:
            weather_desc = _json.loads(r.read())['properties'].get('textDescription') or None
    except Exception:
        pass

    gal_part = f'{int(gallons):,} gal - ' if gallons is not None else ''
    subject  = f'{gal_part}{weather_desc}' if weather_desc else f'{gal_part}Sunset'
    message      = f"Today's sunset timelapse is ready for {date_str}."

    try:
        from monitor.email_notifier import send_email_notification
        send_email_notification(
            subject=subject,
            message=message,
            priority='default',
            dashboard_url=DASHBOARD_URL,
            chart_url=f"{DASHBOARD_URL}api/epaper.jpg?tenant=no",
            inline_image_path=str(snapshot_path) if snapshot_path.exists() else None,
            inline_image_link=TIMELAPSE_EMAIL_LINK,
            include_status=True,
        )
        log.info(f"Timelapse email sent: {subject}")
        try:
            from monitor.logger import log_event
            from monitor.config import EVENTS_FILE
            log_event(EVENTS_FILE, 'TIMELAPSE_EMAIL', None, None,
                      gallons, None, None, None, None, subject)
        except Exception as le:
            log.warning(f"Event log failed: {le}")
    except Exception as e:
        log.error(f"Timelapse email failed: {e}")


# ---------------------------------------------------------------------------
# Cloudflare cache purge
# ---------------------------------------------------------------------------
def _purge_timelapse_cache() -> None:
    """Purge Cloudflare's cached copies of the timelapse page and assets."""
    import json as _json, urllib.request as _ureq, urllib.error as _uerr

    cfg = load_secrets()
    zone_id  = cfg.get('CLOUDFLARE_ZONE_ID', '')
    api_token = cfg.get('CLOUDFLARE_KV_API_TOKEN', '')
    if not zone_id or not api_token:
        log.warning("Cloudflare cache purge skipped: CLOUDFLARE_ZONE_ID or "
                    "CLOUDFLARE_KV_API_TOKEN not set in secrets.conf")
        return

    urls = [
        'https://onblackberryhill.com/timelapse',
        'https://onblackberryhill.com/timelapse/latest.mp4',
        'https://onblackberryhill.com/timelapse/latest.jpg',
    ]
    payload = _json.dumps({'files': urls}).encode()
    req = _ureq.Request(
        f'https://api.cloudflare.com/client/v4/zones/{zone_id}/purge_cache',
        data=payload,
        headers={
            'Authorization': f'Bearer {api_token}',
            'Content-Type': 'application/json',
        },
        method='POST',
    )
    try:
        with _ureq.urlopen(req, timeout=10) as r:
            body = _json.loads(r.read())
        if body.get('success'):
            log.info("Cloudflare cache purged for timelapse URLs")
        else:
            log.warning(f"Cloudflare purge returned errors: {body.get('errors')}")
    except _uerr.HTTPError as e:
        log.error(f"Cloudflare cache purge HTTP error {e.code}: {e.read()[:200]}")
    except Exception as e:
        log.error(f"Cloudflare cache purge failed: {e}")


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def main():
    TIMELAPSE_DIR.mkdir(parents=True, exist_ok=True)

    log.info(f"Sunset timelapse daemon starting")
    log.info(f"Location : {LOCATION_NAME}  ({LOCATION_LAT}N, {abs(LOCATION_LON)}W)")
    effective_interval = max(1, FRAME_INTERVAL // SLOWDOWN_FACTOR)
    log.info(f"Interval : {FRAME_INTERVAL}s / {SLOWDOWN_FACTOR}x = {effective_interval}s effective  |  "
             f"window ±{WINDOW_BEFORE} min  |  keep {RETENTION_DAYS} days")
    log.info(f"Output   : {TIMELAPSE_DIR}")

    tz = ZoneInfo(LOCATION_TZ)

    while True:
        try:
            now    = datetime.now(tz)
            sunset = get_sunset(now.date())
            window_end = sunset + timedelta(minutes=WINDOW_AFTER)

            if now > window_end:
                # Past today's window — schedule for tomorrow
                tomorrow_sunset = get_sunset(now.date() + timedelta(days=1))
                next_start = tomorrow_sunset - timedelta(minutes=WINDOW_BEFORE)
                wait = (next_start - datetime.now(tz)).total_seconds()
                log.info(f"Past today's window. Next start: "
                         f"{next_start.strftime('%Y-%m-%d %H:%M %Z')} "
                         f"({wait/3600:.1f} h)")
                # Wake up a minute early to avoid drift
                time.sleep(max(wait - 60, 60))
            else:
                # Run in a subprocess so all memory (CLIP, etc.) is freed on exit
                venv_python = Path(__file__).parent / 'venv' / 'bin' / 'python3'
                python = str(venv_python) if venv_python.exists() else sys.executable
                cmd = [python, __file__, '--run-today']
                log.info(f"Spawning worker: {' '.join(cmd)}")
                result = subprocess.run(cmd)
                if result.returncode != 0:
                    log.error(f"Worker exited with code {result.returncode}")
                # Short pause before recalculating
                time.sleep(300)

        except Exception as e:
            log.error(f"Unhandled error: {e}", exc_info=True)
            time.sleep(60)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Pumphouse timelapse daemon / one-shot capture')
    parser.add_argument('--once', action='store_true',
                        help='Run a single one-shot capture then exit (daemon mode otherwise)')
    parser.add_argument('--run-today', action='store_true',
                        help='Compute today\'s sunset window, run one capture with full '
                             'post-processing (email, CLIP, scoring), then exit. '
                             'Used by the scheduler to run each day in a fresh process.')
    parser.add_argument('--start', metavar='HH:MM',
                        help='Start time for --once mode in local time, e.g. 05:00')
    parser.add_argument('--end', metavar='HH:MM',
                        help='End time for --once mode in local time, e.g. 07:00')
    parser.add_argument('--disk', action='store_true',
                        help='Write frames to disk instead of tmpfs (required for captures > ~4 hrs)')
    args = parser.parse_args()

    if args.run_today:
        TIMELAPSE_DIR.mkdir(parents=True, exist_ok=True)
        run_todays_timelapse()
    elif args.once:
        if not args.start or not args.end:
            parser.error('--once requires --start and --end')
        tz = ZoneInfo(LOCATION_TZ)
        today = datetime.now(tz).date()
        def _hhmm(s):
            h, m = map(int, s.split(':'))
            return datetime(today.year, today.month, today.day, h, m, tzinfo=tz)
        start_dt = _hhmm(args.start)
        end_dt   = _hhmm(args.end)
        frames_root = TIMELAPSE_DIR / 'frames' if args.disk else None
        log.info(f"One-shot timelapse: {start_dt.strftime('%H:%M')}–{end_dt.strftime('%H:%M %Z')}"
                 f"  frames={'disk' if args.disk else 'tmpfs'}")
        TIMELAPSE_DIR.mkdir(parents=True, exist_ok=True)
        run_todays_timelapse(start_dt=start_dt, end_dt=end_dt, frames_root=frames_root)
    else:
        main()
