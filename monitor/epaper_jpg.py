#!/usr/bin/env python3
"""
Color JPEG version of the e-paper display image.

Generates a 1000x488 JPEG (4× the 250×122 e-paper resolution) with:
  - Camera background in the graph area (timelapse frame, snapshot, or RTSP)
  - White line chart (no fill)
  - White text overlays directly on the image (no backing boxes)
  - Light header area with navy gallons/percent text

Camera background priority:
  1. Today's timelapse snapshot JPEG — or yesterday's if the clock is before 05:00
     (/home/pi/timelapses/snapshots/YYYY-MM-DD.jpg)
  2. Latest frame from today's active timelapse capture directory
     (/tmp/timelapse-frames/YYYY-MM-DD/)
  3. Single RTSP frame — only if timelapse is NOT currently running,
     to avoid competing with an active capture
  4. Most recent snapshot of any date (last resort)

Run standalone to write a test image:
    python3 -m monitor.epaper_jpg [output.jpg]
    python3 -m monitor.epaper_jpg           # defaults to /tmp/epaper_test.jpg
"""
import csv
import io
import os
import pathlib
import subprocess
import time
from datetime import datetime, timedelta

from PIL import Image, ImageDraw, ImageEnhance, ImageFont

from monitor.config import (
    RESERVATIONS_FILE, DEFAULT_SNAPSHOTS_FILE,
    CAMERA_PASS,
    CAMERA_USER,
    EPAPER_CONSERVE_WATER_THRESHOLD,
    EPAPER_DEFAULT_HOURS_OTHER,
    EPAPER_DEFAULT_HOURS_TENANT,
    EPAPER_FORECAST_DAYS,
    EPAPER_MIN_GRAPH_RANGE_PCT,
    EPAPER_MAX_GRAPH_PCT,
    EPAPER_LOW_WATER_HOURS,
    EPAPER_LOW_WATER_HOURS_THRESHOLD,
    EPAPER_OWNER_STAY_TYPES,
    TANK_FULL_GALLONS,
    TANK_URL,
)
from monitor.relay import get_all_relay_status
from monitor.config import water_mode
from monitor.occupancy import (
    get_checkin_datetime,
    get_next_reservation,
    is_occupied,
    load_reservations,
)
from monitor.tank import get_tank_data
from monitor.weather_api import current_weather_desc, current_weather_code, forecast_weather_codes
from monitor.weather_icons import draw_weather_icon_color

# ── Camera / timelapse paths ───────────────────────────────────────────────
_FRAME_BASE    = pathlib.Path('/tmp/timelapse-frames')
_SNAPSHOT_DIR  = pathlib.Path('/home/pi/timelapses/snapshots')
_CAMERA_IP     = '192.168.1.81'
_CAMERA_PORT   = 554
_CROP_BOTTOM   = 120  # keep in sync with sunset_timelapse.py
# A frame directory is considered "active" if its newest frame is younger than this
_ACTIVE_THRESHOLD_SECONDS = 600  # 10 minutes

# ── Camera background helpers ──────────────────────────────────────────────

def _fit_image(img: Image.Image, w: int, h: int) -> Image.Image:
    """Center-crop and resize img to exactly (w, h)."""
    cam_aspect   = img.width / img.height
    graph_aspect = w / h
    if cam_aspect > graph_aspect:
        new_w = int(img.height * graph_aspect)
        x_off = (img.width - new_w) // 2
        img = img.crop((x_off, 0, x_off + new_w, img.height))
    else:
        new_h = int(img.width / graph_aspect)
        y_off = img.height - new_h   # anchor to bottom of frame
        img = img.crop((0, y_off, img.width, img.height))
    return img.resize((w, h), Image.LANCZOS)


def _grab_rtsp_frame() -> Image.Image | None:
    """Grab one JPEG frame from the RTSP stream, return as PIL Image or None."""
    rtsp = (f'rtsp://{CAMERA_USER}:{CAMERA_PASS}@{_CAMERA_IP}:{_CAMERA_PORT}'
            f'/cam/realmonitor?channel=1&subtype=0')
    cmd = [
        'ffmpeg', '-y', '-rtsp_transport', 'tcp',
        '-i', rtsp, '-vframes', '1',
        '-vf', f'crop=iw:ih-{_CROP_BOTTOM}:0:0',
        '-f', 'image2pipe', '-vcodec', 'mjpeg', 'pipe:1',
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=15)
        if result.returncode == 0 and result.stdout:
            return Image.open(io.BytesIO(result.stdout)).convert('RGB')
    except Exception:
        pass
    return None


def _get_camera_background(graph_w: int, graph_h: int) -> Image.Image | None:
    """
    Return an RGB PIL Image (graph_w × graph_h) for the graph background, or None.

    Priority:
      1. Today's snapshot (or yesterday's between midnight–05:00)
      2. Latest frame from an active timelapse capture
      3. Single RTSP frame (only when timelapse is NOT currently running)
      4. Most recent snapshot of any date
    """
    now = datetime.now()
    # Before 5 am use yesterday's snapshot — today's won't exist yet
    snap_date = (now - timedelta(days=1)).date() if now.hour < 5 else now.date()
    snap_path = _SNAPSHOT_DIR / f'{snap_date}.jpg'
    if snap_path.exists():
        try:
            return _fit_image(Image.open(snap_path).convert('RGB'), graph_w, graph_h)
        except Exception:
            pass

    # Check for an active timelapse capture (dirs named YYYY-MM-DD_HHMM)
    timelapse_running = False
    latest_frame: pathlib.Path | None = None
    today_prefix = now.strftime('%Y-%m-%d')
    if _FRAME_BASE.exists():
        today_dirs = sorted(_FRAME_BASE.glob(f'{today_prefix}_*'))
        if today_dirs:
            frames = sorted(today_dirs[-1].glob('frame_*.jpg'))
            if frames:
                newest = frames[-1]
                if time.time() - newest.stat().st_mtime < _ACTIVE_THRESHOLD_SECONDS:
                    timelapse_running = True
                    latest_frame = newest
    if latest_frame:
        try:
            return _fit_image(Image.open(latest_frame).convert('RGB'), graph_w, graph_h)
        except Exception:
            pass

    # Live RTSP only when safe to do so
    if not timelapse_running:
        frame = _grab_rtsp_frame()
        if frame:
            return _fit_image(frame, graph_w, graph_h)

    # Last resort: any snapshot on disk
    if _SNAPSHOT_DIR.exists():
        snaps = sorted(_SNAPSHOT_DIR.glob('????-??-??.jpg'))
        if snaps:
            try:
                return _fit_image(Image.open(snaps[-1]).convert('RGB'), graph_w, graph_h)
            except Exception:
                pass

    return None


# ── Extra series for scale >= 2 ────────────────────────────────────────────
_PPM_COLOR      = (225, 150, 255)   # violet — distinct from the tank line
_INFLOW_COLOR   = (  0, 140, 160)   # teal — water confirmed
_DRY_COLOR      = (220, 150, 150)   # pale red — pump pressurised, no water seen


def _draw_inflow_bars(draw, rows, hours, left, right, base, height, s, font, net):
    """Estimated gallons into the tank per hour. Pale red = what pressure time
    alone would have claimed but neither audio nor the tank sensor backs up."""
    from monitor.filter_flow import flow_gpm, flow_windows, removed_unix, weighted_windows
    now = time.time()
    start = now - hours * 3600
    n = max(hours, 1)
    got, raw = [0.0] * n, [0.0] * n

    def add(buckets, a, b, gallons):
        if b <= a:
            return
        for i in range(max(0, int((a - start) // 3600)), min(n, int((b - start) // 3600) + 1)):
            lo = start + i * 3600
            overlap = max(0.0, min(b, lo + 3600) - max(a, lo))
            buckets[i] += gallons * overlap / (b - a)

    removed = removed_unix()
    for r in rows:   # dosatron era: the logged click/bypass gallons
        try:
            t = datetime.fromisoformat(r['timestamp']).timestamp()
            if t >= start and (removed is None or t <= removed):
                g = float(r['gallons_in'] or 0)
                add(got, t - 900, t, g)
                add(raw, t - 900, t, g)
        except Exception:
            continue
    if removed is not None:
        gpm = flow_gpm()
        for a, b, w in weighted_windows(max(start, removed), now):
            add(got, a, b, (b - a) / 60.0 * gpm * w)
        for a, b in flow_windows(max(start, removed), now, False):
            add(raw, a, b, (b - a) / 60.0 * gpm)

    full = max(max(raw), 60.0)   # floor so a lone trickle isn't drawn full height
    width = right - left
    for i in range(n):
        x0 = left + int(i * width / n)
        x1 = max(x0, left + int((i + 1) * width / n) - 1)
        for value, color in ((raw[i], _DRY_COLOR), (got[i], _INFLOW_COLOR)):
            if value >= 1:
                draw.rectangle([x0, base - max(1, int(value / full * height)), x1, base], fill=color)
    draw.line([(left, base + 1), (right, base + 1)], fill=(190, 195, 210), width=1)
    if net is not None:   # tank change over the graph window, not the sum of the bars
        draw.text((s(2), base - height), f'{net:+.0f}', font=font,
                  fill=_INFLOW_COLOR if net >= 0 else (170, 50, 50))


def _draw_ppm_line(draw, hours, left, right, top, bottom, s, font):
    """Modelled chlorine ppm over the graph window, scaled on a right-hand axis."""
    from monitor.chlorine import read_ppm_history
    now = time.time()
    start = now - hours * 3600
    pts = read_ppm_history(start, now)
    if len(pts) < 2:
        return
    hi = int(max(p for _, p in pts) // 10 + 1) * 10
    xy = [(left + 1 + int((t - start) / (now - start) * (right - left - 2)),
           bottom - 1 - int(p / hi * (bottom - top - 2))) for t, p in pts]
    draw.line(xy, fill=_PPM_COLOR, width=max(1, s(1)), joint='curve')
    axis = (125, 60, 165)
    for value, y in ((hi, top), (hi // 2, (top + bottom) // 2 - s(5)), (0, bottom - s(10))):
        draw.text((right + s(3), y), f'{value}', font=font, fill=axis)
    draw.text((right + s(3), top + s(10)), 'ppm', font=font, fill=axis)


def _draw_car_thumbnail(img, jpeg_bytes, x, y, max_w, max_h):
    """Paste the part of the Ring snapshot that holds all the counted cars,
    with their boxes, scaled to fit max_w x max_h. Returns the area covered."""
    from monitor.ring_camera import read_vehicle_boxes_from_exif
    boxes = read_vehicle_boxes_from_exif(jpeg_bytes)
    if not boxes or max_h < 20:
        return
    photo = Image.open(io.BytesIO(jpeg_bytes)).convert('RGB')
    left   = min(b[0] for b in boxes)
    top    = min(b[1] for b in boxes)
    right  = max(b[0] + b[2] for b in boxes)
    bottom = max(b[1] + b[3] for b in boxes)
    margin = max(4, (right - left) // 40)
    left, top = max(0, left - margin), max(0, top - margin)
    right, bottom = min(photo.width, right + margin), min(photo.height, bottom + margin)
    crop = photo.crop((left, top, right, bottom))
    ratio = min(max_w / crop.width, max_h / crop.height)
    crop = crop.resize((max(1, int(crop.width * ratio)), max(1, int(crop.height * ratio))),
                       Image.LANCZOS)
    d = ImageDraw.Draw(crop)   # redraw: the snapshot's own lines vanish when shrunk
    for bx, by, bw, bh in boxes:
        d.rectangle([(bx - left) * ratio, (by - top) * ratio,
                     (bx + bw - left) * ratio, (by + bh - top) * ratio],
                    outline=(0, 230, 0), width=2)
    img.paste(crop, (x, y))
    return (x, y, x + crop.width, y + crop.height)


# ── Main render function ───────────────────────────────────────────────────

def render_epaper_jpg(
    *,
    hours_explicit: int | None = None,
    tenant_override: str | None = None,   # "yes" | "no" | None
    occupied_override: str | None = None, # "yes" | "no" | None
    threshold_override: int | None = None,
    public_mode: bool = False,  # strip checkin/checkout info (for public /water page)
    scale: int = 4,
    snapshots_csv: str = DEFAULT_SNAPSHOTS_FILE,
    reservations_csv = None,
    use_estimate: bool = False,  # show the live dosatron estimate as the current depth
    min_range_pct: float | None = None,  # override the min Y-axis span (default from config)
    show_cars: bool = False,  # Ring photo of the cars: only for logged-in/maintenance viewers
) -> io.BytesIO:
    """
    Render a color JPEG of the e-paper display and return it as a BytesIO buffer.

    All parameters mirror the /api/epaper.bmp query params.  Default scale=4
    produces a 1000×488 image.
    """
    scale = max(1, min(8, scale))

    # ── Cache (8 minutes, same policy as epaper_bmp) ─────────────────────
    _cache_max_age  = 8 * 60
    # Only the standard graph windows are cached (one file each), so arbitrary
    # ?hours=N values can't create unlimited cache files or force a re-render.
    _CACHEABLE_HOURS = (6, 12, 24, 72, 120)
    _is_cacheable   = (occupied_override is None and threshold_override is None
                       and not use_estimate and min_range_pct is None
                       and (hours_explicit is None or hours_explicit in _CACHEABLE_HOURS))
    if _is_cacheable:
        _parts = []
        if tenant_override:
            _parts.append(f'tenant-{tenant_override}')
        # public_mode strips check-in/out info, so it must never share a cache
        # file with the normal render (or the public image could leak it).
        if public_mode:
            _parts.append('public')
        if hours_explicit is not None:
            _parts.append(f'h{hours_explicit}')
        if scale != 4:
            _parts.append(f's{scale}')
        # Has a camera photo in it, so it must never be served to anyone else.
        if show_cars:
            _parts.append('cars')
        _cache_file = 'epaper_jpg_cache' + ('_' + '_'.join(_parts) if _parts else '') + '.jpg'
    else:
        _cache_file = None
    if _cache_file:
        try:
            _cache_mtime = os.path.getmtime(_cache_file)
            if time.time() - _cache_mtime < _cache_max_age:
                # Also invalidate if today's snapshot is newer than the cache —
                # this fires once each day right after the timelapse is assembled.
                _now = datetime.now()
                _snap_date = (_now - timedelta(days=1)).date() if _now.hour < 5 else _now.date()
                _snap = _SNAPSHOT_DIR / f'{_snap_date}.jpg'
                if not _snap.exists() or _snap.stat().st_mtime <= _cache_mtime:
                    with open(_cache_file, 'rb') as _cf:
                        return io.BytesIO(_cf.read())
                # snapshot is newer — fall through and regenerate
        except OSError:
            pass

    def s(v: float) -> int:
        return int(v * scale)

    WIDTH, HEIGHT = 250 * scale, 122 * scale

    # ── Fonts ────────────────────────────────────────────────────────────
    try:
        _bold = '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'
        _reg  = '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'
        font_large  = ImageFont.truetype(_bold, s(22))
        font_small  = ImageFont.truetype(_reg,  s(11))
        font_tiny   = ImageFont.truetype(_reg,  s(9))
    except (IOError, OSError):
        font_large = font_small = font_tiny = ImageFont.load_default()

    # ── Snapshot history ─────────────────────────────────────────────────
    rows: list[dict] = []
    try:
        with open(snapshots_csv) as f:
            rows = list(csv.DictReader(f))
    except Exception:
        pass

    # ── Live tank data (fall back to latest snapshot) ────────────────────
    tank_gallons: float | None = None
    tank_pct:     float | None = None
    live_reading_ts = None
    float_state = None
    try:
        live = get_tank_data(TANK_URL, timeout=30)
        if live['status'] == 'success' and live['gallons'] is not None:
            tank_gallons    = live['gallons']
            tank_pct        = (tank_gallons / TANK_FULL_GALLONS) * 100
            live_reading_ts = live.get('last_updated')
        float_state = live.get('float_state')
    except Exception:
        pass

    if tank_gallons is None and rows:
        try:
            tank_gallons = float(rows[-1]['tank_gallons'])
            tank_pct     = (tank_gallons / TANK_FULL_GALLONS) * 100
        except Exception:
            pass

    # Live dosatron estimate (last sensor fetch + clicks since) as the current
    # depth — lets /water show the fill rising in real time between sensor reads.
    if use_estimate:
        try:
            import json as _json
            from monitor.config import DOS_ESTIMATE_FILE
            _e = _json.loads(DOS_ESTIMATE_FILE.read_text())
            if (datetime.now() - datetime.fromisoformat(_e['timestamp'])).total_seconds() < 300:
                tank_gallons = float(_e['gallons'])
                tank_pct     = (tank_gallons / TANK_FULL_GALLONS) * 100
        except Exception:
            pass

    # ── Occupancy ────────────────────────────────────────────────────────
    if reservations_csv is None:
        reservations_csv = RESERVATIONS_FILE
    reservations   = load_reservations(reservations_csv)
    occupancy      = is_occupied(reservations)
    next_res       = get_next_reservation(reservations)
    is_occupied_now = occupancy['occupied']
    is_owner = False
    if is_occupied_now and occupancy.get('current_reservation'):
        res_type = occupancy['current_reservation'].get('Type', '')
        is_owner = any(ot in res_type for ot in EPAPER_OWNER_STAY_TYPES)
    is_tenant = is_occupied_now and not is_owner

    if occupied_override == 'yes':
        is_occupied_now = True
    elif occupied_override == 'no':
        is_occupied_now = False
        is_tenant       = False
    if tenant_override == 'yes':
        is_tenant       = True
        is_occupied_now = True
    elif tenant_override == 'no':
        is_tenant = False

    # ── Hours window ─────────────────────────────────────────────────────
    if hours_explicit is not None:
        hours = hours_explicit
    elif is_tenant:
        hours = EPAPER_DEFAULT_HOURS_TENANT
    else:
        hours = EPAPER_DEFAULT_HOURS_OTHER
        if (EPAPER_LOW_WATER_HOURS_THRESHOLD is not None
                and tank_pct is not None
                and tank_pct <= EPAPER_LOW_WATER_HOURS_THRESHOLD):
            hours = EPAPER_LOW_WATER_HOURS

    low_threshold = (threshold_override
                     if threshold_override is not None
                     else EPAPER_CONSERVE_WATER_THRESHOLD)
    tank_is_low   = (low_threshold is not None
                     and tank_pct is not None
                     and tank_pct <= low_threshold)

    # ── Graph layout (identical to epaper_bmp) ───────────────────────────
    sep_y = s(28)

    # Measure y-axis label width with a placeholder draw
    _probe = ImageDraw.Draw(Image.new('RGB', (1, 1)))
    y_label_w = max(
        _probe.textbbox((0, 0), '100%', font=font_small)[2],
        _probe.textbbox((0, 0), '0%',   font=font_small)[2],
    )

    # Larger renders add a chlorine ppm line (right axis) and a water-in bar row.
    # Not on the public view.
    extras       = scale >= 2 and not public_mode
    graph_left   = y_label_w + s(6)
    graph_right  = WIDTH     - s(24 if extras else 4)
    graph_top    = s(32)
    graph_bottom = HEIGHT    - s(30 if extras else 22)   # room for sparkline row(s)
    graph_w      = graph_right  - graph_left
    graph_h      = graph_bottom - graph_top

    # ── Base image ───────────────────────────────────────────────────────
    BG      = (245, 246, 250)
    img     = Image.new('RGB', (WIDTH, HEIGHT), BG)
    draw    = ImageDraw.Draw(img)

    # ── Header ───────────────────────────────────────────────────────────
    TEXT_DARK = (18, 38, 80)
    TEXT_SUB  = (70, 95, 140)
    SEPARATOR = (110, 130, 170)

    if tank_gallons is not None:
        gal_text = f'{int(tank_gallons):,} gal'
        pct_text = f'{tank_pct:.0f}%'
        draw.text((s(4), s(2)), gal_text, font=font_large, fill=TEXT_DARK)
        pct_bbox = draw.textbbox((0, 0), pct_text, font=font_large)
        pct_w    = pct_bbox[2] - pct_bbox[0]
        draw.text((WIDTH - pct_w - s(4), s(2)), pct_text, font=font_large, fill=TEXT_DARK)
        gal_bbox = draw.textbbox((s(4), s(2)), gal_text, font=font_large)
        gap_cx   = (gal_bbox[2] + (WIDTH - pct_w - s(4))) // 2
        for li, line in enumerate(['available', 'water']):
            lb = draw.textbbox((0, 0), line, font=font_small)
            draw.text((gap_cx - (lb[2] - lb[0]) // 2, s(1) + li * s(12)),
                      line, font=font_small, fill=TEXT_SUB)
    else:
        draw.text((s(4), s(2)), 'No data', font=font_large, fill=TEXT_DARK)

    draw.line([(0, sep_y), (WIDTH - 1, sep_y)], fill=SEPARATOR, width=scale)

    # ── Camera background ────────────────────────────────────────────────
    cam = _get_camera_background(graph_w, graph_h)
    if cam is not None:
        cam = ImageEnhance.Brightness(cam).enhance(0.72)
        img.paste(cam, (graph_left, graph_top))
    else:
        # Plain dark fallback so text is still readable
        draw.rectangle([graph_left, graph_top, graph_right, graph_bottom],
                       fill=(30, 45, 80))

    # ── Graph border ─────────────────────────────────────────────────────
    draw.rectangle([graph_left, graph_top, graph_right, graph_bottom],
                   outline=(80, 105, 160), width=scale)

    # ── Snapshot data for graph ──────────────────────────────────────────
    graph_gallons:  list[float] = []
    graph_occupied: list[bool]  = []
    graph_bypass:   list[bool]  = []
    try:
        cutoff = datetime.now() - timedelta(hours=hours)
        for row in rows:
            try:
                if datetime.fromisoformat(row['timestamp']) >= cutoff:
                    graph_gallons.append(float(row['tank_gallons']))
                    graph_occupied.append(row.get('occupied', '').upper() == 'YES')
                    graph_bypass.append(row.get('relay_bypass', '').upper() == 'ON')
            except Exception:
                continue
    except Exception:
        pass

    # Extend the line to the live estimate so the current depth shows on the
    # graph, not just the last (up to 15-min-old) snapshot. Only under
    # use_estimate, and only if it differs from the last plotted snapshot.
    if use_estimate and tank_gallons is not None:
        if not graph_gallons or abs(graph_gallons[-1] - tank_gallons) >= 1.0:
            graph_gallons.append(tank_gallons)
            graph_occupied.append(is_occupied_now)
            try:
                graph_bypass.append(get_all_relay_status().get('bypass') == 'ON')
            except Exception:
                graph_bypass.append(graph_bypass[-1] if graph_bypass else False)

    # ── Y-axis range ─────────────────────────────────────────────────────
    g_min_raw  = min(graph_gallons) if len(graph_gallons) >= 2 else 0.0
    g_max_raw  = max(graph_gallons) if len(graph_gallons) >= 2 else 0.0
    _mrp       = min_range_pct if min_range_pct is not None else EPAPER_MIN_GRAPH_RANGE_PCT
    min_range  = TANK_FULL_GALLONS * (_mrp / 100)
    max_gallon = TANK_FULL_GALLONS * (EPAPER_MAX_GRAPH_PCT / 100)
    if g_max_raw - g_min_raw < min_range:
        mid       = (g_min_raw + g_max_raw) / 2
        g_min_raw = mid - min_range / 2
        g_max_raw = mid + min_range / 2
    g_min  = g_min_raw - (g_max_raw - g_min_raw) * 0.05
    g_max  = min(g_max_raw + (g_max_raw - g_min_raw) * 0.05, max_gallon)
    if g_max - g_min < min_range:   # top was capped — push bottom down
        g_min = g_max - min_range
    g_range = g_max - g_min

    # ── Y-axis labels ────────────────────────────────────────────────────
    AXIS_COLOR  = (25, 45, 95)
    y_max_label = f'{int(round(g_max_raw / TANK_FULL_GALLONS * 100))}%'
    y_min_label = f'{int(round(g_min_raw / TANK_FULL_GALLONS * 100))}%'
    draw.text((graph_left - y_label_w - s(3), graph_top    - s(1)),  y_max_label, font=font_small, fill=AXIS_COLOR)
    draw.text((graph_left - y_label_w - s(3), graph_bottom - s(11)), y_min_label, font=font_small, fill=AXIS_COLOR)
    # Gallons under the top % and above the bottom %, so the axis reads in gallons too
    _gal_x   = graph_left - y_label_w - s(3)
    _gal_h   = draw.textbbox((0, 0), '0', font=font_tiny)[3]
    draw.text((_gal_x, graph_top - s(1) + s(11)),             f'{g_max_raw:.0f}', font=font_tiny, fill=AXIS_COLOR)
    draw.text((_gal_x, graph_bottom - s(11) - _gal_h - s(2)), f'{g_min_raw:.0f}', font=font_tiny, fill=AXIS_COLOR)

    # ── Flow sparkline + label (pressure high % past 24h) ────────────────
    _FLOW_BAR_COLOR  = ( 50, 90, 170)   # dark blue on light BG
    _FLOW_TEXT_COLOR = ( 10, 100, 110)  # teal — distinct from navy axis labels
    _SPARK_H         = s(6)             # max bar height
    _spark_y_base    = graph_bottom + s(1) + _SPARK_H  # bars grow upward from here
    _label_y         = graph_bottom + s(17 if extras else 9)   # text row below sparkline(s)

    try:
        _now_ts    = datetime.now().timestamp()
        _graph_ago = _now_ts - hours * 3600
        _24h_ago   = _now_ts - 86400

        # Build hourly buckets matching the main graph duration
        _n_buckets: int = max(hours, 1)
        _spark:   list[tuple[float, float]] = [(0.0, 0.0)] * _n_buckets
        _bypass:  list[int] = [0] * _n_buckets  # count of bypass-ON snapshots per bucket
        _total_s: list[int] = [0] * _n_buckets  # count of all snapshots per bucket
        # Separate 24h buckets for pressure % trend (bypass excluded — meaningless for pressure)
        _trend24: list[tuple[float, float]] = [(0.0, 0.0)] * 24
        # Tank gallons buckets for GPH (bypass included — tank fills regardless)
        _6h_ago   = _now_ts - 21600
        _1h_ago   = _now_ts - 3600
        _2h_ago   = _now_ts - 7200
        _tank_6h:     list[tuple[float, float]] = []  # (ts, gallons) last 6h, bypass-inclusive
        _tank_1h:     list[tuple[float, float]] = []  # last 1h for full-flow detection
        _tank_prev1h: list[tuple[float, float]] = []  # 1h-2h ago for full-flow detection
        for _row in rows:
            try:
                _ts = datetime.fromisoformat(_row['timestamp']).timestamp()
                _is_bypass = _row.get('relay_bypass', '').upper() == 'ON'
                _hi = float(_row['pressure_high_seconds'])
                _du = float(_row['duration_seconds'])
                if _ts >= _graph_ago:
                    _b = min(int((_ts - _graph_ago) / 3600), _n_buckets - 1)
                    if _is_bypass:
                        _bypass[_b] += 1
                    else:
                        _h, _t = _spark[_b]
                        _spark[_b] = (_h + _hi, _t + _du)
                        _total_s[_b] += 1
                if _ts >= _24h_ago and not _is_bypass:
                    _b24 = min(int((_ts - _24h_ago) / 3600), 23)
                    _h, _t = _trend24[_b24]
                    _trend24[_b24] = (_h + _hi, _t + _du)
                if _ts >= _6h_ago and _row.get('tank_gallons'):
                    _gv = float(_row['tank_gallons'])
                    _tank_6h.append((_ts, _gv))
                    if _ts >= _1h_ago:
                        _tank_1h.append((_ts, _gv))
                    elif _ts >= _2h_ago:
                        _tank_prev1h.append((_ts, _gv))
            except Exception:
                continue

        _spark_pct    = [(_h / _t * 100) if _t > 0 else 0.0 for _h, _t in _spark]
        _bypass_flag  = [_bypass[i] > 0 for i in range(_n_buckets)]
        _pct_max      = max(_spark_pct) if any(_spark_pct) else 1.0
        _BYPASS_COLOR = (210, 140, 40)   # orange — same as the main line's occupied color

        # Draw sparkline bars aligned with main graph width
        _gw = graph_right - graph_left
        for _i, _pct in enumerate(_spark_pct):
            _bx  = graph_left + int(_i * _gw / _n_buckets)
            _bx2 = graph_left + int((_i + 1) * _gw / _n_buckets) - 1
            if _bypass_flag[_i]:
                # Bypass on: draw a thin line at the bottom — flow unknown
                draw.rectangle([_bx, _spark_y_base - max(1, s(1)), _bx2, _spark_y_base],
                                fill=_BYPASS_COLOR)
            else:
                _bh = max(1, int(_pct / _pct_max * _SPARK_H)) if _pct > 0 else 0
                if _bh:
                    draw.rectangle(
                        [_bx, _spark_y_base - _bh, _bx2, _spark_y_base],
                        fill=_FLOW_BAR_COLOR,
                    )

        # Pressure %: last 6h vs previous 6h (buckets 18-23 vs 12-17 of the 24h window)
        _last6  = _trend24[18:]
        _prev6  = _trend24[12:18]
        _ph6,  _pt6  = sum(h for h, _ in _last6), sum(t for _, t in _last6)
        _flow6       = (_ph6 / _pt6 * 100) if _pt6 > 0 else None
        _phf6, _ptf6 = sum(h for h, _ in _prev6), sum(t for _, t in _prev6)
        _pct_prev6   = (_phf6 / _ptf6 * 100) if _ptf6 > 0 else 0.0
        _pct_last6   = _flow6 or 0.0
        _arrow = '▲' if _pct_last6 > _pct_prev6 + 1.0 else ('▼' if _pct_last6 < _pct_prev6 - 1.0 else '=')

        # GPH: net fill over last 6h (bypass-inclusive)
        _gph_str = ''
        try:
            if len(_tank_6h) >= 2:
                _tank_6h.sort()
                _gal_delta = _tank_6h[-1][1] - _tank_6h[0][1]
                _hr_delta  = (_tank_6h[-1][0] - _tank_6h[0][0]) / 3600
                if _hr_delta > 0 and _gal_delta > 0:
                    _gph_str = f'  {_gal_delta / _hr_delta:.2g} gph'
        except Exception:
            pass

        # Full-flow detection: last 1h GPH >= 2x previous 1h GPH → green
        _full_flow = False
        try:
            if len(_tank_1h) >= 2 and len(_tank_prev1h) >= 2:
                _tank_1h.sort(); _tank_prev1h.sort()
                def _gph(pts):
                    _dt = (pts[-1][0] - pts[0][0]) / 3600
                    return (pts[-1][1] - pts[0][1]) / _dt if _dt > 0 else None
                _g1 = _gph(_tank_1h); _g0 = _gph(_tank_prev1h)
                if _g1 is not None and _g0 is not None and _g0 > 0 and _g1 >= 2 * _g0:
                    _full_flow = True
        except Exception:
            pass

        if _full_flow and _gph_str:
            _gph_str += ' ▲'
        _flow_label = f'{_flow6:.1f}% {_arrow}{_gph_str}' if _flow6 is not None else '—'
    except Exception:
        _flow_label = None

    if extras:
        try:
            _draw_inflow_bars(draw, rows, hours, graph_left, graph_right,
                              _spark_y_base + s(8), s(7), s, font_tiny,
                              tank_gallons - graph_gallons[0]
                              if tank_gallons is not None and graph_gallons else None)
        except Exception:
            pass

    # Smaller text over the photo and along the bottom row at 2x+, where there's resolution to spare.
    font_over, font_over_tiny = font_small, font_tiny
    if scale >= 2:
        try:
            font_over      = ImageFont.truetype(_reg, s(8))
            font_over_tiny = ImageFont.truetype(_reg, s(7))
        except OSError:
            pass

    # ── X-axis labels ────────────────────────────────────────────────────
    hours_label = f'{hours // 24}d ago' if hours % 24 == 0 else f'{hours}h ago'
    hl_bbox = draw.textbbox((0, 0), hours_label, font=font_over)
    hl_w    = hl_bbox[2] - hl_bbox[0]
    draw.text((graph_left + s(1), _label_y), hours_label, font=font_over, fill=AXIS_COLOR)
    try:
        if live_reading_ts:
            now_label = live_reading_ts.strftime('%-m/%d %-I:%M %p')
        else:
            last_ts   = datetime.fromisoformat(rows[-1]['timestamp'])
            data_age  = float(rows[-1].get('tank_data_age_seconds', 0))
            now_label = (last_ts - timedelta(seconds=data_age)).strftime('%-m/%d %-I:%M %p')
    except Exception:
        now_label = 'now'
    nl_bbox = draw.textbbox((0, 0), now_label, font=font_over)
    nl_w    = nl_bbox[2] - nl_bbox[0]
    draw.text((graph_right - nl_w - s(1), _label_y),
              now_label, font=font_over, fill=AXIS_COLOR)


    # Re-center flow label in the gap between the two x-axis labels
    try:
        _gap_left  = graph_left + s(1) + hl_w + s(2)
        _gap_right = graph_right - nl_w - s(1) - s(2)
        _fl_bbox   = draw.textbbox((0, 0), _flow_label, font=font_over_tiny)
        _fl_w      = _fl_bbox[2] - _fl_bbox[0]
        _fl_h      = _fl_bbox[3] - _fl_bbox[1]
        _fl_x      = _gap_left + (_gap_right - _gap_left - _fl_w) // 2
        _fl_y      = _label_y + (draw.textbbox((0,0), 'X', font=font_over)[3] - _fl_h) // 2
        _label_color = (30, 150, 60) if _full_flow else _FLOW_TEXT_COLOR
        _bypass_live = rows and rows[-1].get('relay_bypass', '').upper() == 'ON'
        if _bypass_live and _gph_str and _flow6 is not None:
            _prefix   = f'{_flow6:.1f}% {_arrow}'
            _prefix_w = draw.textbbox((0, 0), _prefix, font=font_over_tiny)[2]
            draw.text((_fl_x, _fl_y), _prefix, font=font_over_tiny, fill=_label_color)
            draw.text((_fl_x + _prefix_w, _fl_y), _gph_str, font=font_over_tiny, fill=_BYPASS_COLOR)
        else:
            draw.text((_fl_x, _fl_y), _flow_label, font=font_over_tiny, fill=_label_color)
    except Exception:
        pass

    # ── Adaptive smoothing: large window when flat, raw when changing ─────
    # Each snapshot is ~15 min; window=11 → ~2.5 hr when tank is quiet.
    # When the window range exceeds the noise threshold (real movement),
    # fall back to the raw value so genuine trends aren't blurred.
    _SMOOTH_WINDOW   = 11   # points (~2.5 hr)
    _NOISE_THRESHOLD = 15   # gallons — above this → real movement, use raw
    if len(graph_gallons) >= _SMOOTH_WINDOW:
        smoothed = []
        half = _SMOOTH_WINDOW // 2
        for i in range(len(graph_gallons)):
            lo = max(0, i - half)
            hi = min(len(graph_gallons), i + half + 1)
            window_vals = graph_gallons[lo:hi]
            if max(window_vals) - min(window_vals) > _NOISE_THRESHOLD:
                smoothed.append(graph_gallons[i])   # real change — use raw
            else:
                smoothed.append(sum(window_vals) / len(window_vals))
        graph_gallons = smoothed

    # ── Data line (no fill) ───────────────────────────────────────────────
    # Original two-color scheme (orange=occupied, green=unoccupied) is unchanged.
    # Bypass doesn't get a new hue - it darkens whichever of the two applies, so
    # the line reads as "the same state, just in bypass" rather than a third
    # unrelated color competing with the duty-cycle sparkline's orange=bypass.
    _COLOR_OCCUPIED           = (210, 140,  40)  # warm orange-amber — occupied
    _COLOR_UNOCCUPIED         = ( 80, 200, 100)  # fresh green — unoccupied
    _COLOR_OCCUPIED_BYPASS    = (130,  85,  25)  # darker orange — occupied + bypass
    _COLOR_UNOCCUPIED_BYPASS  = ( 45, 120,  60)  # darker green — unoccupied + bypass
    tank_segments = []   # kept so the line can be redrawn over the car photo
    if len(graph_gallons) >= 2:
        points = []
        for i, g in enumerate(graph_gallons):
            x     = graph_left + 1 + int(i * (graph_w - 2) / (len(graph_gallons) - 1))
            y_val = graph_bottom - 1 - int((g - g_min) / g_range * (graph_h - 2))
            points.append((x, y_val))
        for i in range(len(points) - 1):
            byp = graph_bypass[i] if i < len(graph_bypass) else False
            occ = graph_occupied[i] if i < len(graph_occupied) else False
            if occ:
                color = _COLOR_OCCUPIED_BYPASS if byp else _COLOR_OCCUPIED
            else:
                color = _COLOR_UNOCCUPIED_BYPASS if byp else _COLOR_UNOCCUPIED
            draw.line([points[i], points[i + 1]], fill=color, width=2 * scale)
            tank_segments.append(([points[i], points[i + 1]], color))

    if extras:
        try:
            _draw_ppm_line(draw, hours, graph_left, graph_right, graph_top,
                           graph_bottom, s, font_tiny)
        except Exception:
            pass

    # ── Text overlays: white, no backing ────────────────────────────────
    WHITE = (255, 255, 255)
    pad   = s(2)
    py    = graph_top + pad

    outdoor_temp_f = None
    if rows:
        try:
            outdoor_temp_f = float(rows[-1].get('outdoor_temp_f', ''))
        except (ValueError, TypeError):
            pass

    if outdoor_temp_f is not None:
        text = f'Outside: {int(round(outdoor_temp_f))}\u00b0'
        tb   = draw.textbbox((0, 0), text, font=font_over)
        draw.text((graph_left + pad - tb[0], py - tb[1]), text, font=font_over, fill=WHITE)
        py += (tb[3] - tb[1]) + s(3)

    weather_desc = current_weather_desc()
    if weather_desc:
        wb = draw.textbbox((0, 0), weather_desc, font=font_over)
        draw.text((graph_left + pad - wb[0], py - wb[1]), weather_desc, font=font_over, fill=WHITE)
        py += (wb[3] - wb[1]) + s(3)

    # ── Forecast icons: top-right of graph (full colour, no backing needed) ─
    forecast_codes = forecast_weather_codes(EPAPER_FORECAST_DAYS) if EPAPER_FORECAST_DAYS else []
    # Replace today's daily forecast code with the live current code — the
    # daily code pessimistically covers the whole day; current is more accurate.
    if forecast_codes:
        live_code = current_weather_code()
        if live_code is not None:
            forecast_codes[0] = live_code
    if forecast_codes:
        icon_sz  = s(14)
        icon_gap = s(3)
        n        = len(forecast_codes)
        strip_w  = n * icon_sz + (n - 1) * icon_gap
        ix       = graph_right - strip_w - s(3)
        iy       = graph_top   + s(3)
        for i, code in enumerate(forecast_codes):
            cx = ix + i * (icon_sz + icon_gap) + icon_sz // 2
            cy = iy + icon_sz // 2
            draw_weather_icon_color(draw, code, cx, cy, icon_sz)

    # Status overlay: Override ON / float state / water mode (tenant=no view only)
    if tenant_override == 'no':
        try:
            _relay     = get_all_relay_status()
            _supply_on = _relay.get('supply_override') == 'ON'
            _bypass_on = _relay.get('bypass') == 'ON'
            if _supply_on:
                _status = 'Override ON'
            elif float_state == 'CALLING':
                _status = 'CALLING'
            elif float_state == 'FULL':
                _status = 'FULL'
            else:
                _status = None
            _mode = {'bypass': 'BYPASS', 'dosatron': 'DOSATRON',
                     'filter_only': 'FILTER'}[water_mode(_bypass_on)]
            _status = (_status + '/' + _mode) if _status else _mode
            _NUM_WORDS = ['Zero','One','Two','Three','Four','Five',
                          'Six','Seven','Eight','Nine','Ten']
            if _status:
                draw.text((graph_left + pad, py), _status, font=font_over_tiny, fill=WHITE)
                py += draw.textbbox((0, 0), _status, font=font_over_tiny)[3] + s(2)
            try:
                from monitor.ring_camera import get_snapshot, read_vehicle_count_from_exif
                from monitor.config import RING_TOKEN_FILE, RING_CAMERA_NAME
                _snap = get_snapshot(RING_TOKEN_FILE, RING_CAMERA_NAME)
                if _snap:
                    _vc = read_vehicle_count_from_exif(_snap)
                    if _vc is not None:
                        _vc_word = _NUM_WORDS[_vc] if 0 <= _vc < len(_NUM_WORDS) else str(_vc)
                        _vc_text = f'{_vc_word} car{"s" if _vc != 1 else ""}'
                        draw.text((graph_left + pad, py), _vc_text, font=font_over_tiny, fill=WHITE)
                        py += draw.textbbox((0, 0), _vc_text, font=font_over_tiny)[3] + s(2)
                    if show_cars and extras:
                        box = _draw_car_thumbnail(img, _snap, graph_left + pad, py,
                                                  s(56), graph_bottom - py - s(2))
                        if box:   # graph lines go on top of the photo
                            layer = Image.new('RGBA', img.size)
                            top = ImageDraw.Draw(layer)
                            for xy, color in tank_segments:
                                top.line(xy, fill=color, width=2 * scale)
                            _draw_ppm_line(top, hours, graph_left, graph_right,
                                           graph_top, graph_bottom, s, font_tiny)
                            part = layer.crop(box)
                            img.paste(part, box, part)
            except Exception:
                pass
        except Exception:
            pass

    # Occupancy text centred near graph bottom (owner/unoccupied mode only, not public)
    if not is_tenant and not public_mode:
        _DOW = ['M', 'Tu', 'W', 'Th', 'F', 'Sa', 'Su']

        def _day_suffix(dt: datetime) -> str:
            today = datetime.now().date()
            if dt.date() == today:
                return 'today '
            if dt.date() == today + timedelta(days=1):
                return 'tomorrow '
            return _DOW[dt.weekday()] + ' '

        if is_occupied_now and occupancy.get('checkout_date'):
            co       = occupancy['checkout_date']
            occ_text = 'occupied until ' + _day_suffix(co) + co.strftime('%-m/%d')
        elif is_occupied_now:
            occ_text = 'occupied'
        elif next_res:
            checkin_dt = get_checkin_datetime(next_res.get('Check-In'))
            if checkin_dt:
                occ_text = 'next checkin ' + _day_suffix(checkin_dt) + checkin_dt.strftime('%-m/%d')
            else:
                occ_text = 'unoccupied'
        else:
            occ_text = 'unoccupied'

        ob  = draw.textbbox((0, 0), occ_text, font=font_over)
        ow, oh = ob[2] - ob[0], ob[3] - ob[1]
        draw.text(
            (graph_left + (graph_w - ow) // 2 - ob[0],
             graph_bottom - oh - s(4) - ob[1]),
            occ_text, font=font_over, fill=WHITE,
        )

    # ── Estimated dosing (chlorine) tank depth — small corner readout, bottom-right
    # of the graph. Internal display only; intentionally not on the guest-facing
    # /api/epaper.bmp. See docs/dosing-tank-calibration.md.
    try:
        from monitor.dosatron import estimate_dosing_tank_depth
        _dos_depth = estimate_dosing_tank_depth(conservative=True)
    except Exception:
        _dos_depth = None
    _dos_y_top = graph_bottom - s(3)
    if _dos_depth is not None:
        _dos_text = f'{_dos_depth:.1f}'
        _db = draw.textbbox((0, 0), _dos_text, font=font_over_tiny)
        _dw, _dh = _db[2] - _db[0], _db[3] - _db[1]
        _dos_y_top = graph_bottom - _dh - s(3) - _db[1]
        draw.text(
            (graph_right - _dw - s(3) - _db[0], _dos_y_top),
            _dos_text, font=font_over_tiny, fill=WHITE,
        )

    # ── Estimated chlorine ppm — same corner, directly above the dosing tank
    # depth readout. Internal display only, same visibility as depth above.
    # UNVALIDATED rough model — see monitor/chlorine.py and config.py.
    try:
        from monitor.chlorine import read_chlorine_ppm_state, blend_ppm
        from monitor.dosatron import sum_flow_seconds
        from monitor.filter_flow import flow_gpm
        from monitor.config import CHLORINE_BYPASS_DEMAND_MULTIPLIER
        _ppm, _ppm_ts = read_chlorine_ppm_state()
        if water_mode(get_all_relay_status().get('bypass') == 'ON') != 'dosatron' and tank_gallons:
            _flow_s = sum_flow_seconds(_ppm_ts, time.time())
            _gal    = _flow_s / 60.0 * flow_gpm()
            _ppm    = blend_ppm(_ppm, _gal * CHLORINE_BYPASS_DEMAND_MULTIPLIER, tank_gallons, 0.0)
    except Exception:
        _ppm = None
    if _ppm is not None:
        _ppm_text = f'{_ppm:.1f}ppm'
        _pb = draw.textbbox((0, 0), _ppm_text, font=font_over_tiny)
        _pw, _ph = _pb[2] - _pb[0], _pb[3] - _pb[1]
        draw.text(
            (graph_right - _pw - s(3) - _pb[0], _dos_y_top - _ph - s(2) - _pb[1]),
            _ppm_text, font=font_over_tiny, fill=_PPM_COLOR if extras else WHITE,
        )

    # ── "Save Water" overlay (white text; shown to owner, non-tenant, and public) ────
    if tank_is_low and (not is_tenant or public_mode):
        warn_text = 'Save Water'
        wb = draw.textbbox((0, 0), warn_text, font=font_large)
        ww, wh = wb[2] - wb[0], wb[3] - wb[1]
        draw.text(
            (graph_left + (graph_w - ww) // 2 - wb[0],
             graph_top  + (graph_h - wh) // 2 - wb[1]),
            warn_text, font=font_large, fill=WHITE,
        )

    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=88)
    if _cache_file:
        try:
            with open(_cache_file, 'wb') as _cf:
                _cf.write(buf.getvalue())
        except Exception:
            pass
    buf.seek(0)
    return buf


# ── Standalone entry point ─────────────────────────────────────────────────

if __name__ == '__main__':
    import sys
    out = sys.argv[1] if len(sys.argv) > 1 else '/tmp/epaper_test.jpg'
    buf = render_epaper_jpg()
    with open(out, 'wb') as f:
        f.write(buf.read())
    print(f'Written → {out}  (1000×488)')
