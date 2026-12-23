# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Reminders: the server keeps them (SQLite on the data volume, like timers), and at the due time the hub speaks
them on the device that set them, after a chime of their own ("Reminder: take out the bins.").

A reminder is spoken once. If the device can't hear it then (offline, or a turn or a ringing timer is in the way),
it stays due and is spoken as soon as it can be, for up to LATE_MAX_S; after that it is dropped (and logged).
Each device's most recently set or changed reminder is "the last one", for "move that to 8"."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

log = logging.getLogger(__name__)

LATE_MAX_S = 6 * 3600.0     # a reminder that couldn't be spoken on time is still said up to 6 hours late


@dataclass
class Reminder:
    id: str
    device: str
    text: str
    due: float           # epoch seconds
    clock: str           # "7 PM", as said back
    touched: float       # when it was set or last changed

    def public(self) -> dict:
        return {"id": self.id, "text": self.text, "due": self.due, "clock": self.clock}


COLS = "id, device, text, due, clock, touched"
OnDue = Callable[[str, list[Reminder]], Awaitable[bool] | bool]   # (device, due reminders) -> spoken?


class ReminderStore:
    def __init__(self, path: str | Path | None = None, now: Callable[[], float] = time.time,
                 new_id: Callable[[], str] | None = None):
        self.now = now
        self.new_id = new_id or (lambda: uuid.uuid4().hex[:8])
        self._db = sqlite3.connect(str(path) if path else ":memory:")
        self._db.execute("CREATE TABLE IF NOT EXISTS reminders (id TEXT PRIMARY KEY, device TEXT, text TEXT, "
                         "due REAL, clock TEXT, touched REAL)")
        self._db.commit()
        self.on_due: OnDue | None = None
        self.on_change: Callable[[str], Awaitable[None] | None] | None = None
        # what happened to each reminder (set, changed, spoken, deleted, dropped), for the turn log's history
        self.on_history: Callable[[dict], None] | None = None
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._touch = 0          # keeps "the last one" ordered when the clock doesn't move (evals)

    def list(self, device: str | None = None) -> list[Reminder]:
        q = f"SELECT {COLS} FROM reminders" + (" WHERE device = ?" if device else "") + " ORDER BY due, rowid"
        return [Reminder(*r) for r in self._db.execute(q, (device,) if device else ())]

    def get(self, rid: str) -> Reminder | None:
        return next((r for r in self.list() if r.id == rid), None)

    def last(self, device: str) -> Reminder | None:
        rs = self.list(device)
        return max(rs, key=lambda r: r.touched) if rs else None

    def _history(self, r: Reminder, event: str) -> None:
        if self.on_history is None:
            return
        try:
            self.on_history({"at": self.now(), "kind": "reminder", "item": r.id, "device": r.device, "event": event,
                             "name": r.text, "detail": {"due": r.due, "clock": r.clock}})
        except Exception:  # noqa: BLE001 - the history never stops a reminder
            log.exception("reminder history")

    def _stamp(self) -> float:
        self._touch += 1
        return self.now() + self._touch * 1e-6

    async def add(self, device: str, text: str, due: float, clock: str) -> Reminder:
        r = Reminder(self.new_id(), device, text.strip(), float(due), clock, self._stamp())
        self._db.execute(f"INSERT INTO reminders ({COLS}) VALUES (?,?,?,?,?,?)",
                         (r.id, r.device, r.text, r.due, r.clock, r.touched))
        self._db.commit()
        self._history(r, "created")
        await self._changed(device)
        return r

    async def update(self, rid: str, text: str | None = None, due: float | None = None,
                     clock: str | None = None) -> Reminder | None:
        r = self.get(rid)
        if not r:
            return None
        r.text = text.strip() if text else r.text
        if due is not None:
            r.due, r.clock = float(due), clock or r.clock
        r.touched = self._stamp()
        self._db.execute("UPDATE reminders SET text = ?, due = ?, clock = ?, touched = ? WHERE id = ?",
                         (r.text, r.due, r.clock, r.touched, rid))
        self._db.commit()
        self._history(r, "edited")
        await self._changed(r.device)
        return r

    async def delete(self, rids: list[str], event: str = "deleted") -> list[Reminder]:
        """`event`: what the history calls it: deleted (asked to), spoken, dropped (too late)."""
        gone = [r for r in self.list() if r.id in rids]
        if gone:
            self._db.executemany("DELETE FROM reminders WHERE id = ?", [(r.id,) for r in gone])
            self._db.commit()
            for r in gone:
                self._history(r, event)
            for dev in dict.fromkeys(r.device for r in gone):
                await self._changed(dev)
        return gone

    async def _changed(self, device: str) -> None:
        self._wake.set()
        if self.on_change:
            res = self.on_change(device)
            if asyncio.iscoroutine(res):
                await res

    async def fire_due(self) -> list[Reminder]:
        """Hand due reminders to on_due, per device; the ones it speaks are deleted. Too late ones are dropped.
        Returns the reminders spoken."""
        now = self.now()
        stale = [r for r in self.list() if r.due + LATE_MAX_S <= now]
        for r in stale:
            log.warning("reminder %s for %s dropped: not spoken within %d hours", r.id, r.device, LATE_MAX_S // 3600)
        await self.delete([r.id for r in stale], event="dropped")
        spoken: list[Reminder] = []
        due = [r for r in self.list() if r.due <= now]
        for dev in dict.fromkeys(r.device for r in due):
            mine = [r for r in due if r.device == dev]
            ok = False
            if self.on_due:
                res = self.on_due(dev, mine)
                ok = bool(await res) if asyncio.iscoroutine(res) else bool(res)
            if ok:
                await self.delete([r.id for r in mine], event="spoken")
                spoken += mine
        return spoken

    def next_due(self) -> float | None:
        rs = self.list()
        return min(r.due for r in rs) if rs else None

    def poke(self) -> None:
        """Try due reminders again now (a device came back, a turn ended)."""
        self._wake.set()

    async def run(self) -> None:
        while True:
            self._wake.clear()
            try:
                await self.fire_due()
            except Exception:  # noqa: BLE001
                log.exception("reminder scheduler")
            nxt = self.next_due()
            delay = 3600.0 if nxt is None else nxt - self.now()
            if nxt is not None and delay <= 0:
                delay = 30.0          # due but not spoken yet (device busy or away): try again in a while
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=max(0.05, min(delay, 3600.0)))
            except asyncio.TimeoutError:
                pass

    def start(self) -> None:
        self._task = asyncio.create_task(self.run())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
