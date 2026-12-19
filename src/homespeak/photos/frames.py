"""A screen frame from a photo: made on the server for the board it goes to, as one baseline JPEG within the
board's byte budget (the spare's Wi-Fi is weak: 20 KB). Landscape photos fill the screen, cropped around the
centre; a portrait one is shown whole on a blurred, darkened copy of itself. The bottom gets a soft dark band
for the overlay text the screen draws."""
from __future__ import annotations

import io
from datetime import datetime

BOARD_SIZE = {"sunton-4.3": (800, 480), "crowpanel-7": (800, 480), "waveshare-7b": (1024, 600)}
BUDGET = {"sunton-4.3": 20 * 1024, "crowpanel-7": 20 * 1024, "waveshare-7b": 30 * 1024}
BAND_PX = 120          # at 480 px high; scaled for taller boards
BAND_ALPHA = 0.55
QUALITIES = (80, 72, 64, 56, 48, 42, 36, 30)
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")


def board_size(board: str) -> tuple[int, int]:
    return BOARD_SIZE.get(board or "", (800, 480))


def budget(board: str) -> int:
    return BUDGET.get(board or "", 20 * 1024)


def _fill(img, w: int, h: int):
    from PIL import Image, ImageFilter
    src_w, src_h = img.size
    portrait = src_h > src_w
    if not portrait:
        scale = max(w / src_w, h / src_h)
        nw, nh = max(w, round(src_w * scale)), max(h, round(src_h * scale))
        big = img.resize((nw, nh), Image.LANCZOS)
        left, top = (nw - w) // 2, (nh - h) // 2
        return big.crop((left, top, left + w, top + h))
    # Portrait: whole, centred, on a blurred and darkened fill of itself.
    scale = max(w / src_w, h / src_h)
    back = img.resize((max(w, round(src_w * scale)), max(h, round(src_h * scale))), Image.BILINEAR)
    bl, bt = (back.width - w) // 2, (back.height - h) // 2
    back = back.crop((bl, bt, bl + w, bt + h)).filter(ImageFilter.GaussianBlur(24))
    back = Image.eval(back, lambda v: int(v * 0.45))
    fs = min(w / src_w, h / src_h)
    front = img.resize((max(1, round(src_w * fs)), max(1, round(src_h * fs))), Image.LANCZOS)
    back.paste(front, ((w - front.width) // 2, (h - front.height) // 2))
    return back


def _band(img, h: int):
    from PIL import Image
    band = round(BAND_PX * h / 480)
    w = img.width
    shade = Image.new("L", (1, band))
    for y in range(band):
        t = y / max(1, band - 1)
        shade.putpixel((0, y), int(255 * BAND_ALPHA * (t ** 1.4)))
    mask = Image.new("L", (w, h), 0)
    mask.paste(shade.resize((w, band)), (0, h - band))
    black = Image.new("RGB", (w, h), (0, 0, 0))
    return Image.composite(black, img, mask)


def encode(data: bytes, board: str, max_bytes: int | None = None, band: bool = True) -> bytes | None:
    """The frame for `board`, or None when even smoothed and at quality 30 it is over the budget (or the picture
    won't open)."""
    from PIL import Image, ImageFilter, ImageOps
    w, h = board_size(board)
    limit = max_bytes or budget(board)
    try:
        with Image.open(io.BytesIO(data)) as raw:
            if raw.format == "JPEG":
                raw.draft("RGB", (w, h))  # decode at a reduced scale when the preview is much bigger
            img = ImageOps.exif_transpose(raw).convert("RGB")
    except Exception:  # noqa: BLE001 - a picture Pillow can't read is skipped
        return None
    frame = _fill(img, w, h).filter(ImageFilter.UnsharpMask(radius=1.2, percent=40, threshold=2))
    if band:
        frame = _band(frame, h)
    # Quality first; a very busy picture (leaves, gravel) is then smoothed a little at a time, which costs less
    # than the blocks a lower quality would show.
    for blur, qualities in ((0.0, QUALITIES), (0.8, (50, 40, 30)), (1.4, (45, 35)), (2.2, (40, 30))):
        img = frame.filter(ImageFilter.GaussianBlur(blur)) if blur else frame
        for quality in qualities:
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, progressive=False, optimize=True, subsampling="4:2:0")
            out = buf.getvalue()
            if len(out) <= limit:
                return out
    return None


def taken_label(taken: datetime | None, now: datetime) -> str:
    """"June 2019"; with the day ("14 June 2026") when it is within the last year."""
    if taken is None:
        return ""
    naive_now = now.replace(tzinfo=None)
    t = taken.replace(tzinfo=None)
    if 0 <= (naive_now - t).days < 365:
        return f"{t.day} {MONTHS[t.month - 1]} {t.year}"
    return f"{MONTHS[t.month - 1]} {t.year}"
