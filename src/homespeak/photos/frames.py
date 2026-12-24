# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A screen frame from a photo: made on the server for the board it goes to, as one baseline JPEG within the
board's byte budget (BUDGET). Landscape photos fill the screen, cropped around the
centre; a portrait one is shown whole on a blurred, darkened copy of itself, or (`encode_pair`) beside a second
portrait, each cropped to half the screen. The bottom gets a soft dark band for the overlay text the screen
draws."""
from __future__ import annotations

import io
from datetime import datetime

BOARD_SIZE = {"sunton-4.3": (800, 480), "crowpanel-7": (800, 480), "waveshare-7b": (1024, 600),
              "rpi-hdmi-1024x600": (1024, 600)}
# Bytes per frame, under the firmware's 60 KB frame buffer (nightstand-screen core/doorbell.h kMaxFrameBytes). It was
# 20 KB for the spare's weak Wi-Fi, but 800x480 at 20 KB left nearly every photo at the bottom of the quality steps
# and then smoothed (the blur steps in _finish): Ryan, 2026-12-20, "all the photos look blurry". At 48 KB a busy
# photo keeps its detail at quality 64 or more; on the spare's Wi-Fi it is on the panel in about 3 s, within the
# 30 s the engine waits (PHOTO_ACK_TIMEOUT_S), once a minute. Frames from the SD card cost no Wi-Fi when shown.
# The Raspberry Pi screen gets the 7B's: the frame buffer on the screen (60 KB, MAX_FRAME_BYTES) is the same code; its
# photos from the cache are made for quality (CARD_QUALITIES) anyway.
BUDGET = {"sunton-4.3": 48 * 1024, "crowpanel-7": 48 * 1024, "waveshare-7b": 56 * 1024, "rpi-hdmi-1024x600": 56 * 1024}
BAND_PX = 120          # at 480 px high; scaled for taller boards
BAND_ALPHA = 0.55
QUALITIES = (80, 72, 64, 56, 48, 42, 36, 30)
# Frames for a screen's SD card (photos/sets.py) come over slowly, ahead of time, so they are made for quality, not
# for the Wi-Fi: the panel's size at quality 88, smaller only if a picture would pass CARD_MAX_BYTES. The firmware
# holds a card item of up to 256 KB sealed (homespeak-hardware core/card_cache.h kMaxItemBytes, its PSRAM read
# buffer); the seal adds 32 bytes. Ryan, 2026-12-20: "they can come over slowly".
CARD_QUALITIES = (88, 84, 80, 72, 64)
CARD_MAX_BYTES = 200 * 1024
PAIR_GAP = 4           # px of black between two photos side by side
PAIR_FOCUS_Y = 0.42    # where a tall photo is cropped around, from the top: faces sit a little above the middle
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def board_size(board: str) -> tuple[int, int]:
    return BOARD_SIZE.get(board or "", (800, 480))


def budget(board: str) -> int:
    return BUDGET.get(board or "", 48 * 1024)


def card_encoding(board: str) -> str:
    """How a screen's SD card frames are made, in short: part of its card set's identity (photos/sets.py), so a
    set made another way (the 20 KB, then 48 KB live-budget frames before 2026-12-20) empties and fills again rather than
    showing its old frames until the nightly turnover replaces them."""
    return f"q{CARD_QUALITIES[0]}-{CARD_MAX_BYTES}"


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


def _open(data: bytes, w: int, h: int):
    from PIL import Image, ImageOps
    try:
        with Image.open(io.BytesIO(data)) as raw:
            if raw.format == "JPEG":
                raw.draft("RGB", (w, h))  # decode at a reduced scale when the preview is much bigger
            return ImageOps.exif_transpose(raw).convert("RGB")
    except Exception:  # noqa: BLE001 - a picture Pillow can't read is skipped
        return None


def _cover(img, w: int, h: int, focus_y: float = 0.5):
    """`img` scaled to cover w x h and cropped: across the centre, and around `focus_y` down a tall picture."""
    from PIL import Image
    scale = max(w / img.width, h / img.height)
    nw, nh = max(w, round(img.width * scale)), max(h, round(img.height * scale))
    big = img.resize((nw, nh), Image.LANCZOS)
    left = (nw - w) // 2
    top = min(nh - h, max(0, round(nh * focus_y - h / 2)))
    return big.crop((left, top, left + w, top + h))


def pairs_well(board: str, width: int, height: int) -> bool:
    """Whether a photo of this shape is better beside another than alone on `board`: one whose orientation is the
    other way to the screen's (a portrait photo on a landscape screen), by a clear margin."""
    if not width or not height:
        return False
    w, h = board_size(board)
    return (height > width * 1.1) if w >= h else (width > height * 1.1)


def _finish(frame, h: int, limit: int, band: bool, qualities: tuple[int, ...] = QUALITIES) -> bytes | None:
    from PIL import ImageFilter
    frame = frame.filter(ImageFilter.UnsharpMask(radius=1.2, percent=40, threshold=2))
    if band:
        frame = _band(frame, h)
    # Quality first; a very busy picture (leaves, gravel) is then smoothed a little at a time, which costs less
    # than the blocks a lower quality would show.
    for blur, steps in ((0.0, qualities), (0.8, (50, 40, 30)), (1.4, (45, 35)), (2.2, (40, 30))):
        img = frame.filter(ImageFilter.GaussianBlur(blur)) if blur else frame
        for quality in steps:
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, progressive=False, optimize=True, subsampling="4:2:0")
            out = buf.getvalue()
            if len(out) <= limit:
                return out
    return None


def encode(data: bytes, board: str, max_bytes: int | None = None, band: bool = True,
           card: bool = False) -> bytes | None:
    """The frame for `board`, or None when even smoothed and at quality 30 it is over the budget (or the picture
    won't open). `card`: for the screen's SD card (CARD_QUALITIES within CARD_MAX_BYTES)."""
    w, h = board_size(board)
    img = _open(data, w, h)
    if img is None:
        return None
    if card:
        return _finish(_fill(img, w, h), h, max_bytes or CARD_MAX_BYTES, band, CARD_QUALITIES)
    return _finish(_fill(img, w, h), h, max_bytes or budget(board), band)


def encode_pair(first: bytes, second: bytes, board: str, max_bytes: int | None = None,
                band: bool = True, card: bool = False) -> bytes | None:
    """Two photos in one frame for `board`: side by side on a landscape screen (stacked on a portrait one), each
    covering its half, `first` on the left (top), with a thin black gap. Same budget as one photo."""
    from PIL import Image
    w, h = board_size(board)
    a, b = _open(first, w, h), _open(second, w, h)
    if a is None or b is None:
        return None
    frame = Image.new("RGB", (w, h), (0, 0, 0))
    if w >= h:
        half = (w - PAIR_GAP) // 2
        frame.paste(_cover(a, half, h, PAIR_FOCUS_Y), (0, 0))
        frame.paste(_cover(b, w - PAIR_GAP - half, h, PAIR_FOCUS_Y), (half + PAIR_GAP, 0))
    else:
        half = (h - PAIR_GAP) // 2
        frame.paste(_cover(a, w, half), (0, 0))
        frame.paste(_cover(b, w, h - PAIR_GAP - half), (0, half + PAIR_GAP))
    if card:
        return _finish(frame, h, max_bytes or CARD_MAX_BYTES, band, CARD_QUALITIES)
    return _finish(frame, h, max_bytes or budget(board), band)


def taken_label(taken: datetime | None, now: datetime) -> str:
    """The day it was taken, "Dec 12 2026" (Ryan, 2026-12-20); "" when unknown. `now` is kept for callers."""
    if taken is None:
        return ""
    return f"{MONTHS[taken.month - 1]} {taken.day} {taken.year}"


def caption(photos, now: datetime) -> tuple[str, str]:
    """(taken, place) for the overlay, for one photo or two side by side. Two dates: once when the same, else
    "Jun 3 2019 · May 9 2021" (left one first; an unknown one left out). A place only when both share it, since
    the line can't say which photo a lone place belongs to."""
    taken = " · ".join(dict.fromkeys(t for t in (taken_label(p.taken, now) for p in photos) if t))
    places = {p.place for p in photos}
    return taken, (places.pop() if len(places) == 1 else "")
