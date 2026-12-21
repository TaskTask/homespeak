# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The photos for the screens, in the screens process: the configured source, a queue of picked photos, and the
encoded frames (`FrameCache`). One instance per process; the engine asks it for the next frame for a board."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable

from . import config as pconfig
from .base import Photo, PhotoError, PhotoSource, Selection
from .cache import FrameCache
from .frames import CARD_MAX_BYTES, budget, encode, encode_pair, pairs_well

log = logging.getLogger("homespeak.photos")

BATCH = 50
REFILL_AT = 10
SKIP_LIMIT = 8   # photos in a row that could not be made into a frame before giving up for this round
SEASON_SHARE = 0.75   # of each batch, from the same time of year in earlier years when there are enough
EMPTY_HOLD_S = 600.0  # after finding no photo to show, how long the screens stay on their pages before trying again
PAIR_LOOKAHEAD = 30   # how far down the queue to look for a second photo to go beside a first


@dataclass
class Shot:
    """A frame ready for a screen, with the photo (or two, side by side, left first) the overlay is about."""
    photos: tuple[Photo, ...]
    jpeg: bytes

    @property
    def photo(self) -> Photo:
        return self.photos[0]


class Photos:
    def __init__(self, config_root: Path, data_root: Path,
                 make: Callable[[dict[str, Any], str], PhotoSource] | None = None):
        self.config_root = Path(config_root)
        self.data_root = Path(data_root)
        self.cache = FrameCache(self.data_root / "photos-cache")
        self._make = make
        self.doc: dict[str, Any] = pconfig.validate({})
        self._key = ""
        self.source: PhotoSource | None = None
        self.error = ""
        self._queue: list[Photo] = []
        self._shown: set[str] = set()
        self._season: tuple[Any, list[Photo]] = (None, [])   # ((day, albums, days), photos) for one day
        self._lock = asyncio.Lock()
        self._empty_until = 0.0   # monotonic time until which there are taken to be no photos (see usable)
        self._gen = 0   # bumped on every new configuration: work started under an older one is dropped
        self.stats = {"frames": 0, "skipped": 0, "cache_hits": 0, "pairs": 0, "season": 0}

    @property
    def generation(self) -> int:
        """Bumped whenever the source or the album choice changes (a screen's swipe history starts again then)."""
        return self._gen

    # ---------------------------------------------------------------- config
    def load(self) -> None:
        """photos.yaml and the key again; a changed source or album choice starts a new queue."""
        try:
            doc = pconfig.load(self.config_root)
        except PhotoError as e:
            log.warning("photos: %s", e)
            doc = pconfig.validate({})
        key = pconfig.read_key(self.data_root, doc["immich"]["url"])
        if doc == self.doc and key == self._key and (self.source is not None or not self.configured_for(doc, key)):
            return
        if doc["albums"] != self.doc["albums"] and self.doc["albums"]:
            self.cache.clear()  # frames of albums no longer chosen go
        self.doc, self._key = doc, key
        self._queue, self._shown, self._season = [], set(), (None, [])
        self._gen += 1
        self._empty_until = 0.0
        old, self.source = self.source, None
        if old is not None:
            asyncio.ensure_future(old.close()) if _loop_running() else None
        self.error = ""
        if not self.configured_for(doc, key):
            return
        try:
            self.source = (self._make or _default_make)(doc, key)
        except PhotoError as e:
            self.error = str(e)
            log.warning("photos: %s", e)

    @staticmethod
    def configured_for(doc: dict[str, Any], key: str) -> bool:
        return bool((doc.get("immich") or {}).get("url") and key and doc.get("albums"))

    def ready(self) -> bool:
        return self.source is not None and bool(self.doc["albums"])

    def usable(self) -> bool:
        """Set up, and not just found without a photo to show (no photos in the albums, or the source down):
        that holds for EMPTY_HOLD_S, then the next idle tries again."""
        return self.ready() and time.monotonic() >= self._empty_until

    def selection(self) -> Selection:
        return pconfig.selection(self.doc)

    def selection_note(self) -> str:
        """A hash of the source and the photos chosen (albums, people, favourites): the SD card sets keep their
        photos across restarts while it stays the same, and empty when it changes. No ids or names in it."""
        sel = self.selection()
        text = json.dumps([self.doc.get("source"), (self.doc.get("immich") or {}).get("url"), sorted(sel.albums),
                           sorted(sel.people), sel.favorites_only], sort_keys=True, default=str)
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    async def describe(self, photo_ids: tuple[str, ...]) -> tuple[Photo, ...]:
        """The photos behind these ids again (dates and places for the overlay), after a restart. A source that
        can't (no `describe`), or fails, gives photos with no date or place: shown without a caption."""
        fn = getattr(self.source, "describe", None)
        if fn is not None:
            try:
                return tuple(await fn(list(photo_ids)))
            except PhotoError as e:
                log.info("photos: no captions for a cached photo: %s", e)
        return tuple(Photo(i, None, "") for i in photo_ids)

    def status(self) -> dict[str, Any]:
        return {"ready": self.ready(), "albums": len(self.doc["albums"]), "queued": len(self._queue),
                "season_days": self.doc["season_days"], "in_season": len(self._season[1]),
                "error": self.error, **self.stats, "cache": self.cache.stats()}

    # ---------------------------------------------------------------- frames
    async def _in_season(self, today: date) -> list[Photo]:
        """The photos from around today's date in earlier years, asked of the source once a day. A failure means
        none today (the rest of the albums still show), tried again with the next batch."""
        days = int(self.doc.get("season_days") or 0)
        seasonal = getattr(self.source, "seasonal", None)
        if days <= 0 or seasonal is None:
            return []
        key = (today, tuple(self.doc["albums"]), days)
        if self._season[0] != key:
            try:
                self._season = (key, list(await seasonal(self.selection(), today, days)))
            except PhotoError as e:
                log.info("photos: no same-time-of-year photos today: %s", e)
                return []
            log.info("photos: %d from around this date in earlier years", len(self._season[1]))
        return self._season[1]

    async def _refill(self, today: date) -> None:
        """A batch: up to SEASON_SHARE of it from the same time of year in earlier years (not shown yet), the rest
        picked at random from the albums, shuffled together."""
        assert self.source is not None
        gen = self._gen
        have = {p.id for p in self._queue}
        season = [p for p in await self._in_season(today) if p.id not in self._shown and p.id not in have]
        random.shuffle(season)
        season = season[:round(BATCH * SEASON_SHARE)]
        picked = await self.source.pick(self.selection(), BATCH)
        if gen != self._gen:   # picked from albums no longer chosen
            return
        fresh = [p for p in picked if p.id not in self._shown]
        if not fresh and picked and not season:  # every one has been shown: a new round
            self._shown.clear()
            fresh = picked
        taken = have | {p.id for p in season}
        rest = [p for p in fresh if p.id not in taken][:max(0, BATCH - len(season))]
        batch = season + rest
        random.shuffle(batch)
        self.stats["season"] += len(season)
        self._queue += batch

    def _partner(self, board: str) -> Photo | None:
        """The next photo of the same shape within PAIR_LOOKAHEAD, taken off the queue, or None."""
        for i, p in enumerate(self._queue[:PAIR_LOOKAHEAD]):
            if pairs_well(board, p.width, p.height):
                return self._queue.pop(i)
        return None

    async def next(self, board: str, today: date | None = None, card: bool = False) -> Shot | None:
        """The next frame for `board`, or None when there is none to show (logged without names). A photo the
        other way round to the screen (portrait on landscape) goes beside another like it when there is one.
        `card`: a frame for the screen's SD card, at card quality (frames.CARD_QUALITIES), not the live budget."""
        if not self.ready():
            return None
        today = today or date.today()
        async with self._lock:
            gen = self._gen
            shot = await self._next(board, today, gen, card)
        if gen != self._gen:   # the albums changed while it was made
            return None
        self._empty_until = 0.0 if shot is not None else time.monotonic() + EMPTY_HOLD_S
        return shot

    async def _next(self, board: str, today: date, gen: int, card: bool = False) -> Shot | None:
        skipped = 0
        while skipped < SKIP_LIMIT and gen == self._gen and self.source is not None:
            if len(self._queue) <= REFILL_AT:
                try:
                    await self._refill(today)
                    self.error = ""
                except PhotoError as e:
                    self.error = str(e)
                    log.warning("photos: %s", e)
                    if not self._queue:
                        return None
            if not self._queue:
                log.info("photos: the chosen albums have no photos")
                return None
            photo = self._queue.pop(0)
            self._shown.add(photo.id)
            if pairs_well(board, photo.width, photo.height):
                other = self._partner(board)
                if other is not None:
                    self._shown.add(other.id)
                    jpeg = await self.frame_pair(photo, other, board, card)
                    if jpeg is not None:
                        return Shot((photo, other), jpeg)
            jpeg = await self.frame(photo, board, card)
            if jpeg is not None:
                return Shot((photo,), jpeg)
            skipped += 1
        return None

    async def _preview(self, photo: Photo) -> bytes | None:
        assert self.source is not None
        try:
            return await self.source.image(photo)
        except PhotoError as e:
            self.stats["skipped"] += 1
            log.info("photo skipped: %s", e)
            return None

    async def frame_pair(self, first: Photo, second: Photo, board: str, card: bool = False) -> bytes | None:
        """Two photos side by side in one frame (cached as the pair), or None, and then the first goes alone."""
        assert self.source is not None
        gen = self._gen
        limit = CARD_MAX_BYTES if card else budget(board)
        key = FrameCache.key(self.source.name, f"{first.id}+{second.id}", board, max_bytes=limit)
        hit = await asyncio.to_thread(self.cache.get, key)
        if hit is not None:
            self.stats["cache_hits"] += 1
            return hit
        a = await self._preview(first)
        b = await self._preview(second) if a is not None else None
        if a is None or b is None:
            return None
        jpeg = await asyncio.to_thread(encode_pair, a, b, board, limit, True, card)
        if gen != self._gen:   # the albums changed meanwhile: not this frame, and not into the new cache
            return None
        if jpeg is None:
            log.info("photo pair too big for %s at quality 30", board or "the board")
            return None
        await asyncio.to_thread(self.cache.put, key, jpeg)
        self.stats["frames"] += 1
        self.stats["pairs"] += 1
        return jpeg

    async def frame(self, photo: Photo, board: str, card: bool = False) -> bytes | None:
        assert self.source is not None
        gen = self._gen
        limit = CARD_MAX_BYTES if card else budget(board)
        key = FrameCache.key(self.source.name, photo.id, board, max_bytes=limit)
        hit = await asyncio.to_thread(self.cache.get, key)
        if hit is not None:
            self.stats["cache_hits"] += 1
            return hit
        t0 = time.monotonic()
        preview = await self._preview(photo)
        if preview is None:
            return None
        jpeg = await asyncio.to_thread(encode, preview, board, limit, True, card)
        if gen != self._gen:   # the albums changed meanwhile: not this frame, and not into the new cache
            return None
        if jpeg is None:
            self.stats["skipped"] += 1
            log.info("photo skipped, too big for %s at quality 30", board or "the board")
            return None
        await asyncio.to_thread(self.cache.put, key, jpeg)
        self.stats["frames"] += 1
        log.debug("photo %s: %d bytes for %s in %.1f s", photo.id, len(jpeg), board, time.monotonic() - t0)
        return jpeg

    async def close(self) -> None:
        if self.source is not None:
            await self.source.close()


def _default_make(doc: dict[str, Any], key: str) -> PhotoSource:
    from .providers import make_source
    return make_source(doc, key)


def _loop_running() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True
