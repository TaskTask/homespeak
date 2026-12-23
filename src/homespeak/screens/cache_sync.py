# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Filling a screen's SD card with its photo set (homespeak-hardware docs/plans/2026-12-18-sd-cache.md, Ryan's
answers of 2026-12-18): the set is made here (`photos/sets.py`), the screen says what it lacks (`cacheState`), and
the items go over the screen's protocol 2 link in 4 KB chunks, one in flight, the next only after the screen's
`cacheAck`.

Voice and the doorbell come first, on both ends. The screen holds its ack back while its voice overlay is up or it
shows the doorbell, which stops the transfer within one chunk. Here, no chunk goes while the engine streams the
doorbell or a pop-up picture to that screen, or while a live photo frame is in flight. Chunks go back to back only in
the quiet hours (QUIET, the screen's time zone); otherwise one every DAY_GAP_S. An ack that takes ACK_TIMEOUT_S
pauses the screen's sync for PAUSE_S. Logs give counts, bytes and times, never a photo's id, date or place."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import p2

log = logging.getLogger("homespeak.screens")

QUIET = (22, 7)          # 22:00 to 07:00: back to back
DAY_GAP_S = 2.0          # between chunks outside the quiet hours
ACK_TIMEOUT_S = 120.0    # a held ack (a voice turn) is fine; longer than this, something is wrong
PAUSE_S = 300.0
BUILD_GAP_S = 10.0       # between making two items for a set (an Immich preview and an encode each)
PLAN_EVERY = 10          # a new plan after this many new items (and when the set is full)
IDLE_S = 60.0            # nothing to do: look again after this
SETTLE_S = 8.0           # after a hello, how long the first photo waits for the card to say what it holds
MAX_RESTARTS = 3         # an item the screen keeps restarting (its bytes never match) is dropped from the set


@dataclass(frozen=True)
class CardRef:
    """A photo the screen holds on its card: shown with frameFromCache instead of its bytes."""
    id: bytes


@dataclass
class CardShot:
    photos: tuple[Any, ...]
    jpeg: CardRef


@dataclass
class CardState:
    status: int = p2.CARD_NONE
    free_mb: int = 0
    lacking: list[bytes] | None = None   # None: no cacheState since the last plan
    planned: set[bytes] | None = None    # the ids of the last plan sent
    ack: tuple[bytes, int] | None = None
    acked: asyncio.Event | None = None
    changed: asyncio.Event | None = None

    def held(self) -> set[bytes]:
        if self.planned is None or self.lacking is None:
            return set()
        return self.planned - set(self.lacking)


def in_quiet(now: datetime, quiet: tuple[int, int] = QUIET) -> bool:
    start, end = quiet
    return now.hour >= start or now.hour < end if start > end else start <= now.hour < end


def has_cache(hello: list[Any]) -> bool:
    return len(hello) >= 7 and "cache" in str(hello[6]).split("+")


class CardSync:
    """One per screens engine. `engine` gives: docs, live, photos, _p2(name), _camera_tasks, _picture_tasks,
    _photo_settings(doc), now(), and local_now via the model."""

    def __init__(self, engine: Any):
        self.engine = engine
        self._sets_obj: Any = None
        self.state: dict[str, CardState] = {}
        self.tasks: dict[str, asyncio.Task[Any]] = {}
        self.stats = {"chunks": 0, "bytes": 0, "items": 0, "built": 0, "misses": 0}

    @property
    def sets(self) -> Any:
        """The sets, in the photos' own data directory (so a test's temporary one is used, never the real one)."""
        from pathlib import Path
        from ..photos.sets import CardSets
        folder = Path(self.engine.photos.data_root) / "photos-cache" / "card"
        if self._sets_obj is None or self._sets_obj.folder != folder:
            self._sets_obj = CardSets(folder)
        return self._sets_obj

    # ------------------------------------------------------------ from the link
    async def on_hello(self, name: str, link: Any) -> None:
        """A screen said hello: if it has the cache, its key, then the sync loop (it reports its card next)."""
        st = self.state.setdefault(name, CardState())
        st.lacking, st.planned, st.ack = None, None, None
        st.changed = st.changed or asyncio.Event()
        if not has_cache(link.hello) or not self._wanted(name):
            self.stop(name)
            return
        cset = self._set(name)
        if cset is None:
            return
        await link.send_raw(p2.msg_cache_key(cset.key))
        self._start(name)

    def on_message(self, name: str, msg: list[Any]) -> None:
        st = self.state.setdefault(name, CardState())
        kind = msg[0]
        if kind == p2.CACHE_STATE and len(msg) >= 5 and isinstance(msg[4], list):
            was = st.status
            st.status = msg[2] if isinstance(msg[2], int) else p2.CARD_NONE
            st.free_mb = msg[3] if isinstance(msg[3], int) else 0
            st.lacking = [bytes(i) for i in msg[4] if isinstance(i, (bytes, bytearray)) and len(i) == 16]
            if st.status != was:
                log.info("%s: card %s", name, {0: "ready", 1: "none", 2: "has no FAT filesystem",
                                                 3: "failed"}.get(st.status, str(st.status)))
            if st.status != p2.CARD_READY:
                st.planned = None
            if st.changed is not None:
                st.changed.set()
        elif kind == p2.CACHE_ACK and len(msg) >= 3 and isinstance(msg[1], (bytes, bytearray)):
            st.ack = (bytes(msg[1]), msg[2] if isinstance(msg[2], int) else 0)
            if st.acked is not None:
                st.acked.set()

    def refresh(self) -> None:
        """After the config changed: start the sync for screens whose link is up and now want photos (the hello
        that would have started it came before), and stop it for those that no longer do."""
        for name, link in list(self.engine.p2links.items()):
            task = self.tasks.get(name)
            running = task is not None and not task.done()
            if has_cache(link.hello) and self._wanted(name) and self.engine._p2(name) is link:
                if not running:
                    asyncio.create_task(self.on_hello(name, link), name=f"card-hello-{name}")
            elif running:
                self.stop(name)

    # ------------------------------------------------------------ for the photo loop
    def pick(self, name: str) -> CardShot | None:
        """The next photo to show from the screen's card, or None (then it goes live, as before)."""
        st = self.state.get(name)
        if st is None or st.status != p2.CARD_READY or self.engine.photos is None:
            return None
        cset = self.sets.get(name)
        if cset is None:
            return None
        item = cset.next_to_show(st.held())
        if item is None:
            return None
        item.shown = time.time()
        return CardShot(item.photos or (), CardRef(item.id))

    async def describe(self, name: str, shot: CardShot) -> CardShot:
        """Its dates and places, asked of the source again when they were lost in a restart."""
        cset = self.sets.get(name) if self.engine.photos is not None else None
        item = cset.items.get(shot.jpeg.id) if cset is not None else None
        if item is not None and item.photos is None:
            item.photos = await self.engine.photos.describe(item.photo_ids)
            shot.photos = item.photos
        return shot

    def _unsettled(self, name: str) -> bool:
        """The screen has the card cache and wants photos, but hasn't said yet what its card holds since the hello
        (or since the last plan), so `pick` can't use it yet."""
        link = self.engine._p2(name)
        if link is None or not has_cache(link.hello) or not self._wanted(name):
            return False
        st = self.state.get(name)
        if st is None or st.lacking is None:
            return True
        return st.status == p2.CARD_READY and st.planned is None

    async def settled(self, name: str, timeout: float | None = None) -> None:
        """Waits (up to SETTLE_S) until the card's state is known, so a photo just after a hello can come from it."""
        end = time.monotonic() + (SETTLE_S if timeout is None else timeout)
        while self._unsettled(name) and time.monotonic() < end:
            await asyncio.sleep(0.05)

    def missed(self, name: str, ref: CardRef) -> None:
        """The screen did not have it after all: lacking again until its next cacheState."""
        self.stats["misses"] += 1
        st = self.state.get(name)
        if st is not None and st.lacking is not None and ref.id not in st.lacking:
            st.lacking.append(ref.id)

    def status(self, name: str) -> dict[str, Any]:
        st = self.state.get(name)
        if st is None:
            return {}
        cset = self.sets.get(name) if self.engine.photos is not None else None
        return {"card": {"status": st.status, "free_mb": st.free_mb, "set": len(cset.items) if cset else 0,
                         "held": len(st.held()), "lacking": len(st.lacking or [])}}

    # ------------------------------------------------------------ the loop
    def _wanted(self, name: str) -> bool:
        doc = self.engine.docs.get(name)
        photos = self.engine.photos
        return bool(doc and doc["enabled"] and self.engine._photo_settings(doc) is not None
                    and photos is not None and photos.ready())

    def _set(self, name: str) -> Any:
        doc = self.engine.docs.get(name) or {}
        photos = self.engine.photos
        if photos is None or not photos.ready():
            return None
        from ..photos.frames import card_encoding
        board = str(doc.get("board") or "")
        return self.sets.for_screen(name, board, f"{photos.selection_note()}-{card_encoding(board)}")

    def _start(self, name: str) -> None:
        task = self.tasks.get(name)
        if task is not None and not task.done():
            return
        self.tasks[name] = asyncio.create_task(self._loop(name), name=f"card-{name}")

    def stop(self, name: str | None = None) -> list[asyncio.Task[Any]]:
        names = [name] if name is not None else list(self.tasks)
        out = []
        for n in names:
            task = self.tasks.pop(n, None)
            if task is not None and not task.done():
                task.cancel()
                out.append(task)
        return out

    def _busy(self, name: str) -> bool:
        e = self.engine
        for tasks in (e._camera_tasks, e._picture_tasks):
            t = tasks.get(name)
            if t is not None and not t.done():
                return True
        live = e.live.get(name) or {}
        return live.get("frame_wait") is not None

    def _quiet(self, name: str) -> bool:
        from .model import local_now
        doc = self.engine.docs.get(name)
        return in_quiet(local_now(doc, self.engine.now())) if doc else False

    async def _wait_change(self, st: CardState, timeout: float) -> None:
        assert st.changed is not None
        st.changed.clear()
        try:
            await asyncio.wait_for(st.changed.wait(), timeout)
        except asyncio.TimeoutError:
            pass

    async def _send_plan(self, name: str, link: Any, cset: Any, st: CardState) -> None:
        plan = cset.plan()
        st.planned = {i for i, _ in plan}
        st.lacking = None
        await link.send_raw(p2.msg_cache_plan(plan))
        cset.save()

    async def _loop(self, name: str) -> None:
        st = self.state.setdefault(name, CardState())
        st.changed = st.changed or asyncio.Event()
        built_since_plan = 0
        last_build = 0.0
        restarts: dict[bytes, int] = {}
        try:
            while True:
                link = self.engine._p2(name)
                if link is None or not has_cache(link.hello) or not self._wanted(name):
                    return
                if st.status != p2.CARD_READY:
                    await self._wait_change(st, IDLE_S)
                    continue
                cset = self._set(name)
                if cset is None:
                    await self._wait_change(st, IDLE_S)
                    continue
                now = time.time()
                if st.planned is None:
                    await self._send_plan(name, link, cset, st)
                    await self._wait_change(st, 30.0)
                    continue
                # The nightly turnover, and growing the set, a photo at a time.
                if self._quiet(name) and cset.turnover_due(now):
                    n = cset.turn_over(now)
                    log.info("%s: card set turned over: %d photos out", name, n)
                    await self._send_plan(name, link, cset, st)
                    continue
                if not cset.full() and time.monotonic() - last_build >= BUILD_GAP_S and not self._busy(name):
                    last_build = time.monotonic()
                    shot = await self.engine.photos.next(cset.board, card=True)   # card quality, not the live budget
                    if shot is not None and isinstance(shot.jpeg, (bytes, bytearray)):
                        cset.add(shot.photos, bytes(shot.jpeg))
                        self.stats["built"] += 1
                        built_since_plan += 1
                        if built_since_plan >= PLAN_EVERY or cset.full():
                            built_since_plan = 0
                            await self._send_plan(name, link, cset, st)
                            await self._wait_change(st, 30.0)
                            continue
                if st.lacking is None:
                    await self._wait_change(st, 30.0)
                    if st.lacking is None:
                        st.planned = None   # the plan went unanswered: send it again
                    continue
                todo = [i for i in st.lacking if i in cset.items]
                if not todo:
                    await asyncio.sleep(BUILD_GAP_S if not cset.full() else IDLE_S)
                    continue
                item_id = todo[0]
                done = await self._send_item(name, link, cset, st, item_id)
                if done is None:
                    log.info("%s: card sync paused for %.0f s (no ack)", name, PAUSE_S)
                    await asyncio.sleep(PAUSE_S)
                elif done:
                    st.lacking = [i for i in st.lacking if i != item_id]
                    self.stats["items"] += 1
                else:
                    restarts[item_id] = restarts.get(item_id, 0) + 1
                    if restarts[item_id] >= MAX_RESTARTS:
                        cset.drop(item_id)
                        log.info("%s: a card item never arrived whole: dropped from the set", name)
                        await self._send_plan(name, link, cset, st)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the card is not worth the screen; logged without a photo's details
            log.exception("%s: the card sync stopped", name)

    async def _send_item(self, name: str, link: Any, cset: Any, st: CardState, item_id: bytes) -> bool | None:
        """Sends one item in chunks. True: the screen has it. False: it started over (its bytes did not match, or it
        is no longer planned). None: no ack in time (pause)."""
        blob = cset.blob(item_id)
        if blob is None:
            cset.drop(item_id)
            return False
        off = 0
        t0 = time.monotonic()
        while off < len(blob):
            while self._busy(name):
                await asyncio.sleep(1.0)
            if self.engine._p2(name) is not link or st.status != p2.CARD_READY:
                return False
            chunk = blob[off:off + p2.CACHE_CHUNK]
            st.acked = asyncio.Event()
            st.ack = None
            if await link.send_raw(p2.msg_cache_put(item_id, off, chunk)) is False:
                return None
            self.stats["chunks"] += 1
            self.stats["bytes"] += len(chunk)
            try:
                await asyncio.wait_for(st.acked.wait(), ACK_TIMEOUT_S)
            except asyncio.TimeoutError:
                return None
            if st.ack is None or st.ack[0] != item_id:
                return False
            new = st.ack[1]
            if new >= len(blob):
                log.debug("%s: card item of %d bytes in %.0f s", name, len(blob), time.monotonic() - t0)
                return True
            if new == 0:
                return False   # not planned on the screen, or its bytes did not match: from the start, later
            off = new          # usually off + the chunk; less after a gap, and then it is resent from there
            if not self._quiet(name):
                await asyncio.sleep(DAY_GAP_S)
        return True
