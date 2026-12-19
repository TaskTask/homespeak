"""The photos for the screens, in the screens process: the configured source, a queue of picked photos, and the
encoded frames (`FrameCache`). One instance per process; the engine asks it for the next frame for a board."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import config as pconfig
from .base import Photo, PhotoError, PhotoSource, Selection
from .cache import FrameCache
from .frames import budget, encode

log = logging.getLogger("homespeak.photos")

BATCH = 50
REFILL_AT = 10
SKIP_LIMIT = 8   # photos in a row that could not be made into a frame before giving up for this round


@dataclass
class Shot:
    """A frame ready for a screen, with what the overlay says about it."""
    photo: Photo
    jpeg: bytes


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
        self._lock = asyncio.Lock()
        self.stats = {"frames": 0, "skipped": 0, "cache_hits": 0}

    # ---------------------------------------------------------------- config
    def load(self) -> None:
        """photos.yaml and the key again; a changed source or album choice starts a new queue."""
        try:
            doc = pconfig.load(self.config_root)
        except PhotoError as e:
            log.warning("photos: %s", e)
            doc = pconfig.validate({})
        key = pconfig.read_key(self.data_root)
        if doc == self.doc and key == self._key and (self.source is not None or not self.configured_for(doc, key)):
            return
        if doc["albums"] != self.doc["albums"] and self.doc["albums"]:
            self.cache.clear()  # frames of albums no longer chosen go
        self.doc, self._key = doc, key
        self._queue, self._shown = [], set()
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

    def selection(self) -> Selection:
        return pconfig.selection(self.doc)

    def status(self) -> dict[str, Any]:
        return {"ready": self.ready(), "albums": len(self.doc["albums"]), "queued": len(self._queue),
                "error": self.error, **self.stats, "cache": self.cache.stats()}

    # ---------------------------------------------------------------- frames
    async def _refill(self) -> None:
        assert self.source is not None
        picked = await self.source.pick(self.selection(), BATCH)
        fresh = [p for p in picked if p.id not in self._shown]
        if not fresh and picked:  # every one has been shown: a new round
            self._shown.clear()
            fresh = picked
        have = {p.id for p in self._queue}
        self._queue += [p for p in fresh if p.id not in have]

    async def next(self, board: str) -> Shot | None:
        """The next photo as a frame for `board`, or None when there is none to show (logged without names)."""
        if not self.ready():
            return None
        async with self._lock:
            skipped = 0
            while skipped < SKIP_LIMIT:
                if len(self._queue) <= REFILL_AT:
                    try:
                        await self._refill()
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
                jpeg = await self.frame(photo, board)
                if jpeg is not None:
                    return Shot(photo, jpeg)
                skipped += 1
            return None

    async def frame(self, photo: Photo, board: str) -> bytes | None:
        assert self.source is not None
        key = FrameCache.key(self.source.name, photo.id, board)
        hit = await asyncio.to_thread(self.cache.get, key)
        if hit is not None:
            self.stats["cache_hits"] += 1
            return hit
        t0 = time.monotonic()
        try:
            preview = await self.source.image(photo)
        except PhotoError as e:
            self.stats["skipped"] += 1
            log.info("photo skipped: %s", e)
            return None
        jpeg = await asyncio.to_thread(encode, preview, board, budget(board))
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
