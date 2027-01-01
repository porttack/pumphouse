"""
Tall version of the e-paper JPG for the Large iPhone widget: the normal image
with a rolling reservations calendar underneath (current week + next five).

The calendar alone is also shown at the top of the dashboard
(/api/calendar.jpg, login required).

Served by /api/epaper.jpg?size=large, which needs the widget key (or a login)
because the calendar shows which future nights the house is empty. No guest
names or income are drawn.

Markers:
  - green bar along the bottom: booked within the last RECENT_DAYS days
  - red X: canceled within the last RECENT_DAYS days, on nights not since rebooked
"""
import csv
import io
import os
import secrets
from datetime import date, timedelta

from PIL import Image, ImageDraw, ImageFont

from monitor.config import CANCELED_RESERVATIONS_FILE, DATA_DIR, RESERVATIONS_FILE

WIDGET_KEY_FILE = DATA_DIR / 'widget_key'
RECENT_DAYS = 3
WEEKS = 6

# Canvas in 1000px-wide units; an iPhone Large widget is about 338x354 pt.
_W, _H = 1000, 1048
_PANEL_H = 560          # the calendar by itself (dashboard)

_BG, _FREE = '#111111', '#1a1a1a'
# Same per-type colors as the dashboard calendar (templates/status.html)
_TYPE_BG = {'airbnb': '#4a1422', 'vrbo': '#00312e', 'guest': '#1e3a5f',
            'owner': '#4a2e00', 'maintenance': '#4a4000'}
_TYPE_FG = {'airbnb': '#e87090', 'vrbo': '#40c8a8', 'guest': '#7ab0e8',
            'owner': '#e8a030', 'maintenance': '#e8d030'}
_NEW, _CANCELED = '#9be15d', '#ff5a4f'
_FONT = '/usr/share/fonts/truetype/dejavu/DejaVuSans%s.ttf'


def widget_key() -> str:
    """Return the secret that unlocks the calendar image, creating it once."""
    try:
        return WIDGET_KEY_FILE.read_text().strip()
    except FileNotFoundError:
        pass
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DATA_DIR / f'widget_key.{os.getpid()}.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(secrets.token_urlsafe(24))
    try:
        os.link(tmp, WIDGET_KEY_FILE)   # fails if another worker got there first
    except FileExistsError:
        pass
    finally:
        tmp.unlink()
    return WIDGET_KEY_FILE.read_text().strip()


def _read_rows(path):
    try:
        with open(path, newline='') as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def _stay(row):
    try:
        return date.fromisoformat(row['Check-In']), date.fromisoformat(row['Checkout'])
    except (KeyError, TypeError, ValueError):
        return None


def _is_recent(value, today):
    """True if value ('YYYY-MM-DD[ HH:MM:SS]') is within the last RECENT_DAYS."""
    try:
        d = date.fromisoformat((value or '')[:10])
    except ValueError:
        return False
    return 0 <= (today - d).days <= RECENT_DAYS


def _kind(res_type):
    if 'Maintenance' in res_type:
        return 'maintenance'
    if 'Owner' in res_type:
        return 'owner'
    t = res_type.lower()
    return t if t in ('airbnb', 'vrbo') else 'guest'


def calendar_days(reservations, canceled, today):
    """
    Return (days, canceled_nights).

    days[d] holds any of 'in' / 'mid' / 'out' -> (type, is_new).
    canceled_nights is the set of recently canceled nights that are still empty.
    """
    days, booked = {}, set()
    for r in reservations:
        status = (r.get('Status') or '').lower()
        stay = _stay(r)
        if not stay or not any(s in status for s in ('confirmed', 'checked in', 'checked out')):
            continue
        checkin, checkout = stay
        mark = (_kind(r.get('Type') or ''), _is_recent(r.get('Booked Date'), today))
        days.setdefault(checkin, {})['in'] = mark
        d = checkin
        while d < checkout:
            booked.add(d)
            if d != checkin:
                days.setdefault(d, {})['mid'] = mark
            d += timedelta(days=1)
        days.setdefault(checkout, {})['out'] = mark

    canceled_nights = set()
    for r in canceled:
        stay = _stay(r)
        if not stay or not _is_recent(r.get('Canceled Date'), today):
            continue
        d = stay[0]
        while d < stay[1]:
            canceled_nights.add(d)
            d += timedelta(days=1)
    return days, canceled_nights - booked


def _draw_cell(w, h, info, is_canceled, label, font):
    cell = Image.new('RGB', (w, h), _FREE)
    c = ImageDraw.Draw(cell)
    fg = '#888888'

    # (x0, x1, (type, is_new)) for each colored part of the cell
    if 'mid' in info:
        parts = [(0, w, info['mid'])]
    elif 'in' in info and 'out' in info:     # turn day: out | free | in
        parts = [(0, w // 3, info['out']), (w - w // 3, w, info['in'])]
    elif 'in' in info:
        parts = [(w // 2, w, info['in'])]
    elif 'out' in info:
        parts = [(0, w // 2, info['out'])]
    else:
        parts = []

    for x0, x1, (kind, is_new) in parts:
        c.rectangle([x0, 0, x1 - 1, h], fill=_TYPE_BG[kind])
        if is_new:
            c.rectangle([x0, h - 9, x1 - 1, h], fill=_NEW)
        fg = _TYPE_FG[kind] if len(parts) == 1 else '#bbbbbb'

    if is_canceled:
        c.line([8, 8, w - 9, h - 9], fill=_CANCELED, width=4)
        c.line([8, h - 9, w - 9, 8], fill=_CANCELED, width=4)
        fg = '#ffffff'

    c.text((w / 2, h / 2), label, font=font, fill=fg, anchor='mm',
           stroke_width=3 if is_canceled else 0, stroke_fill=_FREE)
    return cell


def render_calendar(today=None, height=_PANEL_H) -> Image.Image:
    """The calendar and legend alone, _W pixels wide."""
    today = today or date.today()
    days, canceled_nights = calendar_days(
        _read_rows(RESERVATIONS_FILE), _read_rows(CANCELED_RESERVATIONS_FILE), today)

    f_day = ImageFont.truetype(_FONT % '', 34)
    f_bold = ImageFont.truetype(_FONT % '-Bold', 34)
    f_small = ImageFont.truetype(_FONT % '', 23)

    img = Image.new('RGB', (_W, height), _BG)
    draw = ImageDraw.Draw(img)

    left, col_w = 20, 960 / 7
    y = 10
    for i, name in enumerate(['Su', 'Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa']):
        draw.text((left + col_w * (i + 0.5), y + 16), name, font=f_small,
                  fill='#888888', anchor='mm')
    y += 38
    row_h = (height - y - 52) / WEEKS

    start = today - timedelta(days=(today.weekday() + 1) % 7)   # Sunday-first
    for n in range(7 * WEEKS):
        d = start + timedelta(days=n)
        row, col = divmod(n, 7)
        box = [round(left + col * col_w) + 3, round(y + row * row_h) + 3,
               round(left + (col + 1) * col_w) - 3, round(y + (row + 1) * row_h) - 3]
        size = (box[2] - box[0], box[3] - box[1])
        label = d.strftime('%b %-d') if (d.day == 1 or n == 0) else str(d.day)
        cell = _draw_cell(*size, days.get(d, {}), d in canceled_nights, label,
                          f_bold if d == today else f_day)
        if d < today:
            cell = Image.blend(cell, Image.new('RGB', size, _BG), 0.6)
        img.paste(cell, (box[0], box[1]))
        if d == today:
            draw.rectangle(box, outline='#e0e0e0', width=4)

    # Legend
    x, mid_y = 20, height - 25
    for key, name in [('airbnb', 'Airbnb'), ('vrbo', 'VRBO'), ('guest', 'Guest'),
                      ('owner', 'Owner'), ('maintenance', 'Maint.'),
                      ('new', 'New'), ('canceled', 'Canceled')]:
        swatch = [x, mid_y - 11, x + 22, mid_y + 11]
        if key == 'new':
            draw.rectangle([x, mid_y + 3, x + 22, mid_y + 11], fill=_NEW)
        elif key == 'canceled':
            draw.line(swatch, fill=_CANCELED, width=4)
            draw.line([x, mid_y + 11, x + 22, mid_y - 11], fill=_CANCELED, width=4)
        else:
            draw.rectangle(swatch, fill=_TYPE_BG[key], outline=_TYPE_FG[key], width=2)
        draw.text((x + 30, mid_y), name, font=f_small, fill='#aaaaaa', anchor='lm')
        x += 30 + draw.textlength(name, font=f_small) + 24

    return img


def _jpeg(img) -> io.BytesIO:
    out = io.BytesIO()
    img.save(out, format='JPEG', quality=90)
    out.seek(0)
    return out


def calendar_jpeg() -> io.BytesIO:
    return _jpeg(render_calendar())


def add_calendar(jpeg_buf, today=None) -> io.BytesIO:
    """Return a new JPEG: the image in jpeg_buf with the calendar underneath."""
    top = Image.open(jpeg_buf).convert('RGB')
    top = top.resize((_W, round(top.height * _W / top.width)), Image.LANCZOS)
    img = Image.new('RGB', (_W, _H), _BG)
    img.paste(top, (0, 0))
    img.paste(render_calendar(today, _H - top.height), (0, top.height))
    return _jpeg(img)
