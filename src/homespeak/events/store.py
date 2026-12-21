# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The events that are up now, and the last 7 days of them in `events.jsonl` (no pictures). Up means shown where
it was sent until it is acknowledged, expires, is deleted or is replaced by a newer one with the same `dedupe`.
The voice engine's hub delivers them (on_shown / on_closed); this keeps the state."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .model import Event

log = logging.getLogger(__name__)

KEEP_S = 7 * 24 * 3600
HISTORY_MAX = 200        # GET /api/events without active=1: at most this many, newest first


class EventStore:
    def __init__(self, path: Path | None = None, now: Callable[[], float] = time.time):
        self.path = path
        self.now = now
        self._active: dict[str, Event] = {}
        self._closed: deque[Event] = deque(maxlen=HISTORY_MAX)   # this run's closed ones (the file has older)
        self._pruned_at = now()
        self._lock = asyncio.Lock()
        # the hub: show a new event (and take down the one it replaced), take down closed ones
        self.on_shown: Callable[[Event, Event | None], Awaitable[Any]] | None = None
        self.on_closed: Callable[[list[Event]], Awaitable[None]] | None = None
        self._load()

    # ------------------------------------------------------------------ reading
    def active(self) -> list[Event]:
        """What is up, in the order it came (never re-sorted by severity)."""
        return list(self._active.values())

    def get(self, event_id: str) -> Event | None:
        return self._active.get(event_id)

    def next_expiry(self) -> float | None:
        return min((e.expires_at for e in self._active.values()), default=None)

    def history(self, limit: int = HISTORY_MAX) -> list[dict[str, Any]]:
        """The last 7 days, newest first: each event once, as it last was (closed or still up)."""
        seen: dict[str, dict[str, Any]] = {}
        for rec in self._read():
            seen[rec.get("id", "")] = rec
        for e in [*self._closed, *self._active.values()]:
            seen[e.id] = e.as_dict()
        cutoff = self.now() - KEEP_S
        kept = [r for r in seen.values() if float(r.get("created_at") or 0) >= cutoff]
        return sorted(kept, key=lambda r: r.get("created_at", 0), reverse=True)[:limit]

    # ------------------------------------------------------------------ changes
    @property
    def lock(self) -> asyncio.Lock:
        """Held while an event changes and is delivered: a screen that links replays what is up under it too."""
        return self._lock

    async def add(self, ev: Event) -> Event | None:
        """Put it up. A newer event with the same `dedupe` replaces the one up (returned, closed as replaced)."""
        return (await self.put(ev))[0]

    async def put(self, ev: Event) -> tuple[Event | None, Any]:
        """add(), and what on_shown said about the delivery (the hub: which screens took it)."""
        shown: Any = None
        async with self._lock:
            old = next((e for e in self._active.values() if ev.dedupe and e.dedupe == ev.dedupe), None)
            if old is not None:
                del self._active[old.id]
                old.closed = "replaced"
                self._closed.append(old)
                self._write(old)
            self._active[ev.id] = ev
            self._write(ev)
            # delivered under the lock, so a close or a replacement can't reach a screen before this notice
            # (the callbacks never call back into the store)
            if self.on_shown:
                shown = await self.on_shown(ev, old)
        return old, shown

    async def close(self, ids: list[str], why: str, by: str = "") -> list[Event]:
        """Take these down everywhere: `acked` (Got it, by `by`), `deleted` (DELETE /api/events), `expired`."""
        async with self._lock:
            gone = [self._active.pop(i) for i in ids if i in self._active]
            for e in gone:
                e.closed = why
                e.acked_by = by if why == "acked" else ""
                self._closed.append(e)
                self._write(e)
            if gone and self.on_closed:
                await self.on_closed(gone)
        return gone

    async def close_dedupe(self, key: str) -> list[Event]:
        return await self.close([e.id for e in self._active.values() if key and e.dedupe == key], "deleted")

    async def expire(self) -> list[Event]:
        """The hub calls this at least every 30 s: takes down what expired, and once an hour drops the file's
        records older than 7 days (so it doesn't grow while the engine runs for weeks)."""
        t = self.now()
        if t - self._pruned_at >= 3600:
            self._pruned_at = t
            self._prune(self._read())
        return await self.close([e.id for e in self._active.values() if e.expires_at <= t], "expired")

    # ------------------------------------------------------------------ the file
    def _read(self) -> list[dict[str, Any]]:
        if self.path is None or not self.path.exists():
            return []
        out = []
        try:
            for line in self.path.read_text(encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
        except OSError as e:
            log.warning("events: can't read %s: %s", self.path, e)
        return out

    def _write(self, ev: Event) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(ev.as_dict(), ensure_ascii=False) + "\n")
        except OSError as e:
            log.warning("events: can't write %s: %s", self.path, e)

    def _load(self) -> None:
        """At start: drop what is older than 7 days, and put back what was up and hasn't expired (an urgent
        alert stays up through a restart; the screens get it again when they link)."""
        recs = self._read()
        if not recs:
            return
        t = self.now()
        last: dict[str, dict[str, Any]] = {}
        for r in recs:
            last[str(r.get("id") or "")] = r
        for r in last.values():
            if not r.get("closed") and float(r.get("expires_at") or 0) > t:
                try:
                    ev = Event(**{k: r[k] for k in Event.__dataclass_fields__ if k in r})
                except TypeError:
                    continue
                self._active[ev.id] = ev
        self._prune(recs)

    def _prune(self, recs: list[dict[str, Any]]) -> None:
        if self.path is None or not recs:
            return
        cutoff = self.now() - KEEP_S
        kept = [r for r in recs if float(r.get("created_at") or 0) >= cutoff]
        if len(kept) == len(recs):
            return
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            log.warning("events: can't prune %s: %s", self.path, e)
