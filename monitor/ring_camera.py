"""
Shared Ring camera snapshot fetcher with file-based cache.

The JPEG is cached to RING_CACHE_FILE on disk, shared across all processes
(gunicorn workers, monitor daemon, email notifier). A lock file prevents
multiple processes from hitting the Ring API simultaneously.

Cache TTL is controlled by RING_CACHE_MINUTES in config.py.
"""
import asyncio
import fcntl
import json
import logging
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Separate cache for vehicle count (updated from Ring snapshots, read by epaper)
_VEHICLE_COUNT_CACHE = Path.home() / '.config' / 'pumphouse' / 'vehicle_count.json'
_VEHICLE_COUNT_TTL   = 2 * 3600  # seconds

# Directory for ML model files (lazy-downloaded on first vehicle-count call)
_MODELS_DIR   = Path(__file__).parent.parent / 'models'
_YOLO_CFG     = _MODELS_DIR / 'yolov4-tiny.cfg'
_YOLO_WEIGHTS = _MODELS_DIR / 'yolov4-tiny.weights'
_COCO_NAMES   = _MODELS_DIR / 'coco.names'

def _yolov8_onnx_path() -> Path:
    """Return the configured YOLOv8 ONNX path, falling back to yolov8n if the preferred model is missing."""
    from monitor.config import YOLO_MODEL
    preferred = _MODELS_DIR / f'{YOLO_MODEL}.onnx'
    fallback  = _MODELS_DIR / 'yolov8n.onnx'
    return preferred if preferred.exists() else fallback

# COCO class indices that count as "vehicles"
_VEHICLE_CLASSES = {2, 3, 5, 7}  # car, motorcycle, bus, truck

# Archive: every daytime snapshot saved for manual review
_RING_ARCHIVE_DIR  = Path.home() / '.config' / 'pumphouse' / 'ring_archive'
_RING_ARCHIVE_DAYS = 30  # days to keep

_MODEL_URLS = {
    _YOLO_CFG:     'https://raw.githubusercontent.com/AlexeyAB/darknet/master/cfg/yolov4-tiny.cfg',
    _YOLO_WEIGHTS: 'https://github.com/AlexeyAB/darknet/releases/download/yolov4/yolov4-tiny.weights',
    _COCO_NAMES:   'https://raw.githubusercontent.com/AlexeyAB/darknet/master/data/coco.names',
}


def get_snapshot(token_file: Path, camera_name: str = '', force_refresh: bool = False) -> Optional[bytes]:
    """
    Return a Ring camera JPEG as bytes, using a file-based shared cache.
    All processes (gunicorn workers, monitor daemon) share the same cache file
    so Ring is only called once per RING_CACHE_MINUTES regardless of load.
    Returns None if the token file is missing or Ring is unreachable.
    Pass force_refresh=True to bypass the cache (e.g. for email notifications).
    """
    from monitor.config import RING_CACHE_FILE, RING_CACHE_MINUTES

    cache_ttl = RING_CACHE_MINUTES * 60
    lock_file = RING_CACHE_FILE.with_suffix('.lock')

    # Fast path: cache file is fresh — no lock needed
    if not force_refresh and RING_CACHE_FILE.exists():
        age = time.time() - RING_CACHE_FILE.stat().st_mtime
        if age < cache_ttl:
            return RING_CACHE_FILE.read_bytes()

    # Cache is stale or missing — acquire lock and fetch
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, 'w') as lf:
        try:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Another process is fetching — wait for it then return whatever exists
            fcntl.flock(lf, fcntl.LOCK_EX)
            fcntl.flock(lf, fcntl.LOCK_UN)
            return RING_CACHE_FILE.read_bytes() if RING_CACHE_FILE.exists() else None

        try:
            # Re-check after acquiring lock (another process may have just fetched)
            if RING_CACHE_FILE.exists():
                age = time.time() - RING_CACHE_FILE.stat().st_mtime
                if age < cache_ttl:
                    return RING_CACHE_FILE.read_bytes()

            data = _fetch_from_ring(token_file, camera_name)
            if data is None:
                logger.warning('Ring fetch attempt 1 failed; retrying in 5s')
                time.sleep(5)
                data = _fetch_from_ring(token_file, camera_name)

            if data:
                result = _count_vehicles(data)
                vehicle_count = result[0] if result is not None else None
                avg_conf      = result[1] if result is not None else None
                boxes         = result[2] if result is not None else None
                if vehicle_count is not None:
                    _write_count_cache(vehicle_count)
                data = _stamp_timestamp(data, vehicle_count, avg_conf, boxes)
                data = _add_exif_metadata(data, vehicle_count, avg_conf, boxes)
                RING_CACHE_FILE.write_bytes(data)
                logger.info('Ring snapshot fetched and cached (%d bytes, vehicles=%s, conf=%s)',
                            len(data), vehicle_count,
                            f'{avg_conf:.2f}' if avg_conf is not None else 'n/a')
            else:
                if RING_CACHE_FILE.exists():
                    age_s = int(time.time() - RING_CACHE_FILE.stat().st_mtime)
                    logger.warning('Ring snapshot fetch failed after retry; serving stale cache (%ds old)', age_s)
                    return _stamp_stale(RING_CACHE_FILE.read_bytes(), age_s)
                logger.warning('Ring snapshot fetch returned nothing after retry; no cache to fall back on')
            return data
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def get_vehicle_count() -> Optional[int]:
    """
    Return the most recently cached vehicle count.

    Refreshes by running YOLO on the existing Ring snapshot cache file —
    no Ring API call is made here. Skips refresh between midnight and 8am.
    Returns None if no count is available at all.
    """
    now = datetime.now()
    cached_count, cached_ts = _read_count_cache()

    # Midnight–8am: stale is fine, don't wake up the camera
    if now.hour < 8:
        return cached_count

    # Still fresh?
    if cached_ts is not None and (time.time() - cached_ts) < _VEHICLE_COUNT_TTL:
        return cached_count

    # Try to refresh from the existing Ring snapshot (no new API call)
    try:
        from monitor.config import RING_CACHE_FILE
        if not RING_CACHE_FILE.exists():
            return cached_count
        result = _count_vehicles(RING_CACHE_FILE.read_bytes())
        if result is not None:
            count = result[0]
            _write_count_cache(count)
            return count
    except Exception as e:
        logger.warning('Vehicle count refresh failed (%s: %s)', type(e).__name__, e)

    return cached_count


def _read_count_cache():
    """Return (count, timestamp) from the vehicle count cache, or (None, None)."""
    try:
        data = json.loads(_VEHICLE_COUNT_CACHE.read_text())
        return data.get('count'), data.get('ts')
    except Exception:
        return None, None


def _write_count_cache(count: int) -> None:
    _VEHICLE_COUNT_CACHE.parent.mkdir(parents=True, exist_ok=True)
    _VEHICLE_COUNT_CACHE.write_text(json.dumps({'count': count, 'ts': time.time()}))


def _fetch_from_ring(token_file: Path, camera_name: str) -> Optional[bytes]:
    """Fetch a raw JPEG from the Ring API. No caching."""
    if not token_file.exists():
        logger.warning('Ring token file not found: %s', token_file)
        return None

    try:
        token_data = json.loads(token_file.read_text())
    except Exception as e:
        logger.error('Ring token unreadable (%s: %s)', type(e).__name__, e)
        return None

    async def _fetch() -> Optional[bytes]:
        from ring_doorbell import Auth, Ring

        def _save(new_token: dict) -> None:
            token_file.write_text(json.dumps(new_token))

        auth = Auth('pumphouse/1.0', token_data, _save)
        ring = Ring(auth)
        try:
            logger.debug('Ring: creating session')
            await ring.async_create_session()
            logger.debug('Ring: session created; updating data')
            await ring.async_update_data()
            devices = ring.video_devices()
            logger.info('Ring: found %d video device(s): %s',
                        len(devices), [d.name for d in devices])
            if not devices:
                logger.warning('Ring: no video devices found — account may have no cameras')
                return None
            cam = devices[0]
            if camera_name:
                match = next((d for d in devices if d.name == camera_name), None)
                if match is None:
                    logger.warning('Ring: camera %r not found in [%s]; using first device %r',
                                   camera_name,
                                   ', '.join(d.name for d in devices),
                                   cam.name)
                else:
                    cam = match
            logger.debug('Ring: requesting snapshot from %r', cam.name)
            data = await cam.async_get_snapshot()
            if data:
                logger.debug('Ring: snapshot received (%d bytes) from %r', len(data), cam.name)
            else:
                logger.warning('Ring: async_get_snapshot returned empty/None for camera %r', cam.name)
            return data
        finally:
            await auth.async_close()

    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(_fetch())
        finally:
            loop.close()
            asyncio.set_event_loop(None)
    except Exception as e:
        logger.error('Ring snapshot error (%s: %s)', type(e).__name__, e)
        return None


def _stamp_timestamp(jpeg_bytes: bytes, vehicle_count: Optional[int] = None,
                     avg_conf: Optional[float] = None,
                     boxes: Optional[list] = None) -> bytes:
    """
    Draw bounding boxes and overlay timestamp/count.
    Falls back to the original bytes if cv2 is unavailable or decoding fails.
    """
    try:
        import cv2
        import numpy as np
    except ImportError:
        return jpeg_bytes

    data = np.frombuffer(jpeg_bytes, dtype=np.uint8)
    img  = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        return jpeg_bytes

    h, w = img.shape[:2]

    # Draw bounding boxes for each kept detection
    if boxes:
        box_scale = max(0.40, w / 3000)
        color = (0, 230, 0)
        for (bx, by, bw, bh, bconf) in boxes:
            cv2.rectangle(img, (bx, by), (bx + bw, by + bh), color, 2)
            cv2.putText(img, f'{bconf:.2f}', (bx, max(by - 4, 12)),
                        cv2.FONT_HERSHEY_SIMPLEX, box_scale, color, 1, cv2.LINE_AA)

    time_str = datetime.now().strftime('%-I:%M %p')
    if vehicle_count is not None:
        _num_words = ['Zero','One','Two','Three','Four','Five',
                      'Six','Seven','Eight','Nine','Ten']
        _vc_word = _num_words[vehicle_count] if 0 <= vehicle_count < len(_num_words) else str(vehicle_count)
        cars_str = f'{_vc_word} car{"s" if vehicle_count != 1 else ""}'
        if avg_conf is not None and vehicle_count > 0:
            label = f'{time_str}  {cars_str} ({avg_conf:.2f})'
        else:
            label = f'{time_str}  {cars_str}'
    else:
        label = time_str
    font  = cv2.FONT_HERSHEY_SIMPLEX
    scale = max(0.65, w / 2200)
    thick = max(1, round(scale * 2))

    (tw, th), baseline = cv2.getTextSize(label, font, scale, thick)
    margin = max(8, round(w * 0.006))
    x = margin
    y = h - margin

    pad = margin // 2
    overlay = img.copy()
    cv2.rectangle(overlay, (x - pad, y - th - pad), (x + tw + pad, y + baseline + pad),
                  (0, 0, 0), cv2.FILLED)
    cv2.addWeighted(overlay, 0.45, img, 0.55, 0, img)
    cv2.putText(img, label, (x, y), font, scale, (255, 255, 255), thick, cv2.LINE_AA)

    _, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return buf.tobytes()


def _stamp_stale(jpeg_bytes: bytes, age_s: int) -> bytes:
    """Overlay 'stale Xm' in the bottom-right corner of a JPEG."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return jpeg_bytes

    data = np.frombuffer(jpeg_bytes, dtype=np.uint8)
    img  = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        return jpeg_bytes

    h, w  = img.shape[:2]
    age_m = age_s // 60
    label = f'stale {age_m}m' if age_m >= 1 else 'stale'
    font  = cv2.FONT_HERSHEY_SIMPLEX
    scale = max(0.5, w / 2200)
    thick = max(1, round(scale * 2))

    (tw, th), baseline = cv2.getTextSize(label, font, scale, thick)
    margin = max(8, round(w * 0.006))
    x = w - tw - margin
    y = h - margin

    pad = margin // 2
    overlay = img.copy()
    cv2.rectangle(overlay, (x - pad, y - th - pad), (x + tw + pad, y + baseline + pad),
                  (0, 0, 0), cv2.FILLED)
    cv2.addWeighted(overlay, 0.45, img, 0.55, 0, img)
    cv2.putText(img, label, (x, y), font, scale, (0, 165, 255), thick, cv2.LINE_AA)  # orange

    _, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return buf.tobytes()


def _ensure_models() -> bool:
    """Download YOLOv4-tiny model files if not already present. Returns True if ready."""
    _MODELS_DIR.mkdir(parents=True, exist_ok=True)
    for path, url in _MODEL_URLS.items():
        if not path.exists():
            logger.info('Downloading %s from %s', path.name, url)
            try:
                urllib.request.urlretrieve(url, path)
                logger.info('Downloaded %s (%d bytes)', path.name, path.stat().st_size)
            except Exception as e:
                logger.error('Failed to download %s (%s: %s)', path.name, type(e).__name__, e)
                return False
    return True


def _suppress_contained_boxes(boxes: list, containment_threshold: float = 0.80) -> list:
    """
    Remove boxes where >= containment_threshold of the box's area falls inside another box.
    Handles the case where YOLO detects both a full car and a sub-region (e.g. license plate),
    which would have low IoU (so NMS misses it) but high containment.
    When a box is suppressed, the larger enclosing box is kept.
    """
    if len(boxes) <= 1:
        return boxes
    suppress = set()
    for i, (xi, yi, wi, hi, *_) in enumerate(boxes):
        area_i = wi * hi
        if area_i <= 0:
            suppress.add(i)
            continue
        for j, (xj, yj, wj, hj, *_) in enumerate(boxes):
            if i == j or j in suppress:
                continue
            # Intersection of box i and box j
            ix1, iy1 = max(xi, xj), max(yi, yj)
            ix2, iy2 = min(xi + wi, xj + wj), min(yi + hi, yj + hj)
            if ix2 <= ix1 or iy2 <= iy1:
                continue
            inter = (ix2 - ix1) * (iy2 - iy1)
            if inter / area_i >= containment_threshold:
                suppress.add(i)  # box i is mostly inside box j — suppress the smaller one
                logger.debug('Suppressed contained box %d (%.0f%% inside box %d)', i, 100*inter/area_i, j)
                break
    return [b for i, b in enumerate(boxes) if i not in suppress]


def _count_vehicles(jpeg_bytes: bytes) -> Optional[tuple]:
    """
    Count vehicles using YOLO confidence alone (no background subtraction).
    Returns (count, avg_conf, boxes) or None if inference fails.

    boxes: list of (x, y, w, h, conf) for detections kept after NMS,
    confidence gating, and driveway-zone filtering.
    avg_conf: mean conf of kept detections, or None if count == 0.
    """
    from monitor.config import YOLO_CONF_THRESHOLD

    try:
        import cv2
        import numpy as np
    except ImportError:
        return None

    data = np.frombuffer(jpeg_bytes, dtype=np.uint8)
    img  = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        logger.warning('Vehicle count: failed to decode JPEG')
        return None

    onnx_path = _yolov8_onnx_path()
    if onnx_path.exists():
        result = _count_vehicles_yolov8(img, YOLO_CONF_THRESHOLD)
        if result is None:
            logger.warning('%s inference failed; falling back to YOLOv4-tiny', onnx_path.stem)
            result = _count_vehicles_yolov4(img, YOLO_CONF_THRESHOLD)
    else:
        result = _count_vehicles_yolov4(img, YOLO_CONF_THRESHOLD)

    if result is None:
        return None

    _, _, candidate_boxes = result  # [x, y, w, h, conf]

    from monitor.config import YOLO_DRIVEWAY_ZONE
    img_h, img_w = img.shape[:2]
    zx1 = int(YOLO_DRIVEWAY_ZONE[0] * img_w); zy1 = int(YOLO_DRIVEWAY_ZONE[1] * img_h)
    zx2 = int(YOLO_DRIVEWAY_ZONE[2] * img_w); zy2 = int(YOLO_DRIVEWAY_ZONE[3] * img_h)

    # Require box center to fall within the driveway zone
    kept = []
    for box in candidate_boxes:
        x, y, w, h, conf = box
        cx, cy = x + w // 2, y + h // 2
        if not (zx1 <= cx <= zx2 and zy1 <= cy <= zy2):
            logger.debug('Ignoring detection at (%d,%d) outside driveway zone', cx, cy)
            continue
        kept.append((x, y, w, h, conf))

    # Suppress boxes that are mostly inside a larger box (e.g. license plate inside car)
    kept = _suppress_contained_boxes(kept)

    count    = len(kept)
    avg_conf = sum(b[4] for b in kept) / count if count > 0 else None

    logger.info('Vehicle count: %d (candidates=%d, kept=%d)',
                count, len(candidate_boxes), count)
    return count, avg_conf, kept


def save_to_archive(jpeg_bytes: bytes) -> Optional[Path]:
    """
    Save jpeg_bytes to the dated archive folder for manual review.
    Called on every daytime snapshot regardless of occupancy or vehicle count.
    Files are named HHMM.jpg inside YYYY-MM-DD/ subdirectories.
    Returns the saved path, or None on failure.
    """
    try:
        now = datetime.now()
        day_dir = _RING_ARCHIVE_DIR / now.strftime('%Y-%m-%d')
        day_dir.mkdir(parents=True, exist_ok=True)
        path = day_dir / now.strftime('%H%M.jpg')
        path.write_bytes(jpeg_bytes)
        logger.info('Archived Ring snapshot: %s (%d bytes)', path.name, len(jpeg_bytes))
        _prune_archive()
        return path
    except Exception as e:
        logger.warning('Failed to archive Ring snapshot (%s: %s)', type(e).__name__, e)
        return None


def _prune_archive() -> None:
    """Delete archive day-folders older than _RING_ARCHIVE_DAYS."""
    try:
        import shutil
        from datetime import timedelta
        cutoff = datetime.now().date() - timedelta(days=_RING_ARCHIVE_DAYS)
        if not _RING_ARCHIVE_DIR.exists():
            return
        for day_dir in _RING_ARCHIVE_DIR.iterdir():
            if not day_dir.is_dir():
                continue
            try:
                if datetime.strptime(day_dir.name, '%Y-%m-%d').date() < cutoff:
                    shutil.rmtree(day_dir)
                    logger.info('Pruned old archive: %s', day_dir.name)
            except ValueError:
                pass
    except Exception as e:
        logger.warning('Archive prune error (%s: %s)', type(e).__name__, e)


def _apply_clahe(img):
    """Apply CLAHE to the L channel in LAB space to normalize glare and low-light areas."""
    import cv2
    from monitor.config import YOLO_CLAHE_ENABLED, YOLO_CLAHE_CLIP_LIMIT, YOLO_CLAHE_TILE_SIZE
    if not YOLO_CLAHE_ENABLED:
        return img
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=YOLO_CLAHE_CLIP_LIMIT,
                             tileGridSize=(YOLO_CLAHE_TILE_SIZE, YOLO_CLAHE_TILE_SIZE))
    l = clahe.apply(l)
    return cv2.cvtColor(cv2.merge([l, a, b]), cv2.COLOR_LAB2BGR)


def _count_vehicles_yolov8(img, conf_threshold: float) -> Optional[tuple]:
    """YOLOv8s inference via onnxruntime. Returns (count, avg_conf, boxes) or None on failure.
    boxes is a list of [x, y, w, h, conf] for detections kept after NMS."""
    _NMS = 0.60
    try:
        import onnxruntime as ort
        import numpy as np
        import cv2

        img = _apply_clahe(img)
        sess = ort.InferenceSession(str(_yolov8_onnx_path()),
                                    providers=['CPUExecutionProvider'])

        h0, w0 = img.shape[:2]
        inp = cv2.resize(img, (640, 640))
        inp = cv2.cvtColor(inp, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        inp = inp.transpose(2, 0, 1)[np.newaxis]

        outputs = sess.run(None, {sess.get_inputs()[0].name: inp})
        preds = outputs[0][0].T  # [8400, 84]

        raw_boxes, confidences = [], []
        for row in preds:
            class_scores = row[4:]
            class_id = int(class_scores.argmax())
            conf = float(class_scores[class_id])
            if conf >= conf_threshold and class_id in _VEHICLE_CLASSES:
                cx, cy, bw, bh = row[:4]
                x = int((cx - bw / 2) * w0 / 640)
                y = int((cy - bh / 2) * h0 / 640)
                w = int(bw * w0 / 640)
                h = int(bh * h0 / 640)
                raw_boxes.append([x, y, w, h])
                confidences.append(conf)

        indices = cv2.dnn.NMSBoxes(raw_boxes, confidences,
                                   score_threshold=conf_threshold, nms_threshold=_NMS)
        flat  = list(indices.flatten()) if hasattr(indices, 'flatten') else list(indices)
        kept  = [[*raw_boxes[i], confidences[i]] for i in flat]
        avg_conf = sum(b[4] for b in kept) / len(kept) if kept else 0.0
        logger.info('Vehicle count (YOLOv8n): %d after NMS (raw=%d, avg_conf=%.2f, threshold=%.2f)',
                    len(kept), len(raw_boxes), avg_conf, conf_threshold)
        return len(kept), avg_conf, kept
    except Exception as e:
        logger.error('YOLOv8n vehicle count error (%s: %s)', type(e).__name__, e)
        return None


def _count_vehicles_yolov4(img, conf_threshold: float) -> Optional[tuple]:
    """YOLOv4-tiny inference via cv2.dnn. Returns (count, avg_conf, boxes) or None on failure.
    boxes is a list of [x, y, w, h, conf] for detections kept after NMS."""
    _NMS = 0.60
    try:
        import cv2
        import numpy as np

        img = _apply_clahe(img)
        if not _ensure_models():
            return None

        net = cv2.dnn.readNetFromDarknet(str(_YOLO_CFG), str(_YOLO_WEIGHTS))
        net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
        net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)

        h, w = img.shape[:2]
        blob = cv2.dnn.blobFromImage(img, 1/255.0, (608, 608), swapRB=True, crop=False)
        net.setInput(blob)
        outputs = net.forward(net.getUnconnectedOutLayersNames())

        raw_boxes, confidences = [], []
        for output in outputs:
            for det in output:
                scores = det[5:]
                class_id = int(scores.argmax())
                conf = float(scores[class_id])
                if conf >= conf_threshold and class_id in _VEHICLE_CLASSES:
                    cx, cy, bw, bh = (det[:4] * [w, h, w, h]).astype(int)
                    raw_boxes.append([cx - bw // 2, cy - bh // 2, bw, bh])
                    confidences.append(conf)

        indices = cv2.dnn.NMSBoxes(raw_boxes, confidences,
                                   score_threshold=conf_threshold, nms_threshold=_NMS)
        flat  = list(indices.flatten()) if hasattr(indices, 'flatten') else list(indices)
        kept  = [[*raw_boxes[i], confidences[i]] for i in flat]
        avg_conf = sum(b[4] for b in kept) / len(kept) if kept else 0.0
        logger.info('Vehicle count (YOLOv4-tiny): %d after NMS (raw=%d, avg_conf=%.2f, threshold=%.2f)',
                    len(kept), len(raw_boxes), avg_conf, conf_threshold)
        return len(kept), avg_conf, kept
    except Exception as e:
        logger.error('YOLOv4-tiny vehicle count error (%s: %s)', type(e).__name__, e)
        return None


def _add_exif_metadata(jpeg_bytes: bytes, vehicle_count: Optional[int],
                       avg_conf: Optional[float] = None,
                       boxes: Optional[list] = None) -> bytes:
    """Embed vehicle count and YOLO confidence in the JPEG UserComment EXIF tag."""
    try:
        import io
        from PIL import Image

        img = Image.open(io.BytesIO(jpeg_bytes))
        exif = img.getexif()
        if vehicle_count is not None:
            comment = f'vehicles={vehicle_count}'
            if avg_conf is not None:
                comment += f',conf={avg_conf:.2f}'
            if boxes:
                comment += ',boxes=' + ';'.join(
                    ':'.join(str(int(v)) for v in b[:4]) for b in boxes)
        else:
            comment = 'vehicles=unknown'
        exif[0x9286] = comment.encode()
        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=88, exif=exif.tobytes())
        return buf.getvalue()
    except Exception as e:
        logger.warning('EXIF metadata write failed (%s: %s); returning unmodified bytes',
                       type(e).__name__, e)
        return jpeg_bytes


def _parse_exif_comment(jpeg_bytes: bytes) -> dict:
    """Return the key=value pairs from the EXIF UserComment tag as a dict."""
    try:
        import io
        from PIL import Image
        img = Image.open(io.BytesIO(jpeg_bytes))
        comment = img.getexif().get(0x9286)
        if comment:
            if isinstance(comment, bytes):
                comment = comment.decode('utf-8', errors='ignore')
            return dict(part.split('=', 1) for part in comment.split(',') if '=' in part)
    except Exception:
        pass
    return {}


def read_vehicle_count_from_exif(jpeg_bytes: bytes) -> Optional[int]:
    """Read the vehicle count from the JPEG EXIF UserComment tag."""
    val = _parse_exif_comment(jpeg_bytes).get('vehicles')
    if val is not None and val.isdigit():
        return int(val)
    return None


def read_vehicle_conf_from_exif(jpeg_bytes: bytes) -> Optional[float]:
    """Read the avg YOLO confidence from the JPEG EXIF UserComment tag."""
    try:
        val = _parse_exif_comment(jpeg_bytes).get('conf')
        if val is not None:
            return float(val)
    except Exception:
        pass
    return None


def read_vehicle_boxes_from_exif(jpeg_bytes: bytes) -> list:
    """[(x, y, w, h)] of the counted vehicles, in image pixels. Empty if none."""
    try:
        val = _parse_exif_comment(jpeg_bytes).get('boxes') or ''
        return [tuple(int(v) for v in b.split(':')) for b in val.split(';') if b]
    except Exception:
        return []


def get_cache_mtime() -> Optional[float]:
    """Return the mtime of the cache file, or None if it doesn't exist."""
    from monitor.config import RING_CACHE_FILE
    return RING_CACHE_FILE.stat().st_mtime if RING_CACHE_FILE.exists() else None
