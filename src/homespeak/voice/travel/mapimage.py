# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The route map for a screen: map tiles stitched around the route, the route drawn on them, and a header strip with
the answer. Baseline JPEG of about 20 KB at the panel's size, the same budget as a doorbell camera frame on protocol
2 (screens/engine.py P2_MAX_FRAME_BYTES), so it reaches a screen on weak Wi-Fi in a few seconds.

Drawn here rather than by the provider: TomTom's static map can't draw a route, and drawing it ourselves keeps every
provider's map the same."""
from __future__ import annotations

import asyncio
import io
import logging
import math
from pathlib import Path
from typing import Awaitable, Callable

from .base import Point

log = logging.getLogger(__name__)

FONTS = Path(__file__).resolve().parents[2] / "core" / "ui" / "preview" / "fonts"
WIDTH, HEIGHT = 800, 480
HEADER = 76
PAD = 36                       # pixels kept clear around the route
MAX_BYTES = 20 * 1024
ROUTE = (26, 115, 232)
CASING = (255, 255, 255)
START = (52, 168, 83)
END = (217, 48, 37)
HEADER_BG = (24, 28, 36)
BLANK = (229, 227, 223)        # where a tile couldn't be fetched

TileFn = Callable[[int, int, int], Awaitable[bytes]]


def _world(p: Point, z: int, tile: int) -> tuple[float, float]:
    """Web mercator pixel coordinates at zoom z."""
    n = tile * (2 ** z)
    lat = max(-85.0511, min(85.0511, p.lat))
    x = (p.lon + 180.0) / 360.0 * n
    s = math.sin(math.radians(lat))
    y = (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * n
    return x, y


def fit_zoom(points: list[Point], w: int, h: int, tile: int, lo: int = 3, hi: int = 16) -> int:
    for z in range(hi, lo - 1, -1):
        xs, ys = zip(*(_world(p, z, tile) for p in points))
        if max(xs) - min(xs) <= w - 2 * PAD and max(ys) - min(ys) <= h - 2 * PAD:
            return z
    return lo


def _font(size: int, bold: bool = False):
    from PIL import ImageFont
    f = FONTS / ("roboto_medium.ttf" if bold else "roboto_regular.ttf")
    try:
        return ImageFont.truetype(str(f), size)
    except OSError:
        return ImageFont.load_default(size)


def _fit_text(draw, text: str, font, width: int) -> str:
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text.rstrip() + "…"


async def render_route_map(points: list[Point], title: str, subtitle: str, tiles: TileFn, tile_size: int = 256,
                           attribution: str = "", size: tuple[int, int] = (WIDTH, HEIGHT),
                           max_bytes: int = MAX_BYTES) -> bytes:
    """A JPEG of the route. Tiles that fail leave a plain background: the route and the header still draw."""
    from PIL import Image, ImageDraw
    if len(points) < 2:
        raise ValueError("a route needs two points")
    w, h = size
    mh = h - HEADER
    z = fit_zoom(points, w, mh, tile_size)
    px = [_world(p, z, tile_size) for p in points]
    cx = (min(x for x, _ in px) + max(x for x, _ in px)) / 2
    cy = (min(y for _, y in px) + max(y for _, y in px)) / 2
    left, top = cx - w / 2, cy - mh / 2
    n = 2 ** z
    t0x, t0y = math.floor(left / tile_size), math.floor(top / tile_size)
    t1x, t1y = math.floor((left + w) / tile_size), math.floor((top + mh) / tile_size)
    wanted = [(tx, ty) for ty in range(t0y, t1y + 1) for tx in range(t0x, t1x + 1) if 0 <= ty < n]

    async def one(tx: int, ty: int):
        try:
            return tx, ty, await tiles(z, tx % n, ty)
        except Exception as e:  # noqa: BLE001 - a missing tile leaves a gap, not a failed map
            log.info("route map: tile failed (%s)", type(e).__name__)
            return tx, ty, None

    got = await asyncio.gather(*(one(tx, ty) for tx, ty in wanted))
    canvas = Image.new("RGB", (w, mh), BLANK)
    for tx, ty, data in got:
        if not data:
            continue
        try:
            with Image.open(io.BytesIO(data)) as t:
                img = t.convert("RGB")
                if img.size != (tile_size, tile_size):
                    img = img.resize((tile_size, tile_size))
                canvas.paste(img, (round(tx * tile_size - left), round(ty * tile_size - top)))
        except Exception:  # noqa: BLE001
            continue
    draw = ImageDraw.Draw(canvas)
    xy = [(x - left, y - top) for x, y in px]
    draw.line(xy, fill=CASING, width=11, joint="curve")
    draw.line(xy, fill=ROUTE, width=6, joint="curve")
    for (x, y), color in ((xy[0], START), (xy[-1], END)):
        draw.ellipse((x - 10, y - 10, x + 10, y + 10), fill=color, outline=CASING, width=3)
    if attribution:
        small = _font(13)
        tw = draw.textlength(attribution, font=small)
        draw.rectangle((w - tw - 12, mh - 20, w, mh), fill=(255, 255, 255))
        draw.text((w - tw - 6, mh - 18), attribution, fill=(60, 60, 60), font=small)

    out = Image.new("RGB", (w, h), HEADER_BG)
    out.paste(canvas, (0, HEADER))
    d = ImageDraw.Draw(out)
    big, sub = _font(30, bold=True), _font(22)
    d.text((18, 8), _fit_text(d, title, big, w - 36), fill=(255, 255, 255), font=big)
    d.text((18, 44), _fit_text(d, subtitle, sub, w - 36), fill=(200, 210, 225), font=sub)
    return encode_jpeg(out, max_bytes)


def encode_jpeg(img, max_bytes: int) -> bytes:
    """Baseline JPEG (the screen's decoder can't read progressive) at the best quality within max_bytes; the
    smallest one tried if none fits."""
    smallest = b""
    for quality in (80, 70, 60, 50, 42, 35, 28):
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, progressive=False, optimize=True)
        data = buf.getvalue()
        if len(data) <= max_bytes:
            return data
        if not smallest or len(data) < len(smallest):
            smallest = data
    return smallest
