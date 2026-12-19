# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A made-up source for tests and the editor: Pillow draws each picture, so no real photo is ever needed."""
from __future__ import annotations

import io
from datetime import date, datetime

from .base import Album, Person, Photo, PhotoError, Selection

_COLORS = [(196, 120, 60), (60, 130, 190), (90, 160, 90), (170, 80, 150), (220, 190, 70), (70, 70, 80)]


def drawn_jpeg(i: int, w: int = 1440, h: int = 1080, detail: bool = False) -> bytes:
    """A made-up picture: bands of colour, with fine noise when `detail` (to test the byte budget)."""
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (w, h), _COLORS[i % len(_COLORS)])
    d = ImageDraw.Draw(img)
    for k in range(0, h, max(8, h // 12)):
        d.rectangle([0, k, w, k + h // 24], fill=_COLORS[(i + k) % len(_COLORS)])
    d.ellipse([w // 3, h // 4, 2 * w // 3, 3 * h // 4], fill=(240, 240, 230))
    if detail:
        import random
        rnd = random.Random(i)
        px = img.load()
        for _ in range(w * h // 3):
            x, y = rnd.randrange(w), rnd.randrange(h)
            px[x, y] = (rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class FakeSource:
    name = "fake"

    def __init__(self, n: int = 12, portrait_every: int = 4):
        self.photos = [Photo(id=f"p{i}", taken=datetime(2019, 6, 1 + i % 28, 12, 0) if i % 5 else None,
                             place="Testville, Nowhere" if i % 3 else "",
                             width=1080 if portrait_every and i % portrait_every == 0 else 1440,
                             height=1440 if portrait_every and i % portrait_every == 0 else 1080)
                       for i in range(n)]
        self.album = Album(id="album-1", name="Made up", count=n)
        self.images = 0
        self.fail = False

    async def albums(self) -> list[Album]:
        if self.fail:
            raise PhotoError("fake source is down")
        return [self.album]

    async def people(self) -> list[Person]:
        return []

    async def pick(self, selection: Selection, n: int) -> list[Photo]:
        if self.fail:
            raise PhotoError("fake source is down")
        return list(self.photos[:n]) if self.album.id in selection.albums else []

    async def seasonal(self, selection: Selection, today: date, days: int) -> list[Photo]:
        """Its photos taken within `days` of today's date in an earlier year."""
        if self.fail:
            raise PhotoError("fake source is down")
        if self.album.id not in selection.albums or days <= 0:
            return []
        out = []
        for p in self.photos:
            if p.taken is None or p.taken.year >= today.year:
                continue
            for year in (p.taken.year - 1, p.taken.year, p.taken.year + 1):
                try:
                    there = today.replace(year=year)
                except ValueError:
                    there = today.replace(year=year, day=28)
                if abs((p.taken.date() - there).days) <= days and year < today.year:
                    out.append(p)
                    break
        return out

    async def describe(self, ids: list[str]) -> list[Photo]:
        if self.fail:
            raise PhotoError("fake source is down")
        by_id = {p.id: p for p in self.photos}
        return [by_id.get(i, Photo(i, None, "")) for i in ids]

    async def image(self, photo: Photo) -> bytes:
        self.images += 1
        i = int(photo.id[1:])
        return drawn_jpeg(i, photo.width or 1440, photo.height or 1080)

    async def close(self) -> None:
        return None
