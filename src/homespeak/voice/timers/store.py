# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Timers: the server is the source of truth; devices and screens get a copy (with ends_at in server time).

A timer runs until ends_at, then rings until someone stops it (voice, the talk button, the screen, a tool) or
RING_MAX_S passes. Alarms (kind "alarm", set for a clock time) live in the same table and ring the same way, with
their own sound on the device and ALARM_RING_MAX_S. Ringing timers stay in the list with ringing=true, so a device that reconnects, or a server
that restarts, still knows what is ringing. The table lives in SQLite on the data volume, so timers survive a
restart."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

RING_MAX_S = 300.0       # a timer nobody stops rings for 5 minutes, then goes away
ALARM_RING_MAX_S = 600.0  # an alarm, 10 minutes


def say_duration_adj(s: float) -> str:
    """'5 minute', '1 hour 30 minute', '90 second' -> as in 'the 5 minute timer'."""
    s = int(round(s))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if not h and m and sec:
        return f"{m * 60 + sec} second" if m < 2 else f"{m} minute {sec} second"
    parts = [f"{h} hour"] if h else []
    if m:
        parts.append(f"{m} minute")
    if sec and not h:
        parts.append(f"{sec} second")
    return " ".join(parts) or "0 second"


@dataclass
class Timer:
    id: str
    device: str
    label: str
    duration_s: float
    ends_at: float
    ringing: bool = False
    kind: str = "timer"      # timer | alarm
    clock: str = ""          # the clock time it was set for ("8 AM"): alarms and "timer until 8 AM"

    @property
    def ring_max(self) -> float:
        return ALARM_RING_MAX_S if self.kind == "alarm" else RING_MAX_S

    def remaining(self, now: float) -> float:
        return max(0.0, self.ends_at - now)

    @property
    def name(self) -> str:
        """What to call it out loud: 'pasta timer', '5 minute timer'."""
        lab = self.label.strip()
        noun = "alarm" if self.kind == "alarm" else "timer"
        if lab:
            return lab if lab.lower().endswith(("timer", "alarm")) else f"{lab} {noun}"
        if self.clock:
            return f"{self.clock} {noun}"
        return f"{say_duration_adj(self.duration_s)} timer"

    def public(self) -> dict:
        return {"id": self.id, "kind": self.kind, "label": self.label, "name": self.name, "clock": self.clock,
                "duration_s": self.duration_s, "ends_at": self.ends_at, "ringing": self.ringing}


COLS = "id, device, label, duration_s, ends_at, ringing, kind, clock"


class TimerStore:
    def __init__(self, path: str | Path | None = None, now: Callable[[], float] = time.time,
                 new_id: Callable[[], str] | None = None):
        self.now = now
        # evals pass a counter, so ids (which reach the model in tool results) are the same on every run
        self.new_id = new_id or (lambda: uuid.uuid4().hex[:8])
        self._db = sqlite3.connect(str(path) if path else ":memory:")
        self._db.execute("CREATE TABLE IF NOT EXISTS timers (id TEXT PRIMARY KEY, device TEXT, label TEXT, "
                         "duration_s REAL, ends_at REAL)")
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(timers)")}
        for col, decl in (("ringing", "INTEGER NOT NULL DEFAULT 0"), ("kind", "TEXT NOT NULL DEFAULT 'timer'"),
                          ("clock", "TEXT NOT NULL DEFAULT ''")):
            if col not in cols:
                self._db.execute(f"ALTER TABLE timers ADD COLUMN {col} {decl}")
        self._db.commit()
        self.on_change: Callable[[str], Awaitable[None] | None] | None = None
        self.on_ring: Callable[[Timer], Awaitable[None] | None] | None = None
        # ringing timers or alarms someone stopped (not snoozed): (device, stopped); the morning brief hangs off it
        self.on_stopped: Callable[[str, list[Timer]], Awaitable[None] | None] | None = None
        # what happened to each timer (set, rang, stopped, cancelled...), for the turn log's timer history: the rows
        # here are deleted once a timer is over
        self.on_history: Callable[[dict], None] | None = None
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    def list(self, device: str | None = None, order: str = "ends") -> list[Timer]:
        """Soonest first (`ends`, for speaking them), or in the order they were set (`set`, for screens: a list on
        a screen keeps its order and is never re-sorted by time left or ringing)."""
        q = f"SELECT {COLS} FROM timers"
        by = " ORDER BY rowid" if order == "set" else " ORDER BY ends_at, rowid"
        rows = self._db.execute(q + (" WHERE device = ?" if device else "") + by,
                                (device,) if device else ()).fetchall()
        return [Timer(*r[:5], bool(r[5]), r[6], r[7]) for r in rows]

    def running(self, device: str | None = None) -> list[Timer]:
        return [t for t in self.list(device) if not t.ringing]

    def ringing(self, device: str | None = None) -> list[Timer]:
        return [t for t in self.list(device) if t.ringing]

    def of_kind(self, device: str | None, kind: str) -> list[Timer]:
        return [t for t in self.list(device) if t.kind == kind]

    def get(self, timer_id: str) -> Timer | None:
        return next((x for x in self.list() if x.id == timer_id), None)

    def hash(self, device: str) -> str:
        data = json.dumps([t.public() for t in self.list(device)], sort_keys=True)
        return hashlib.sha256(data.encode()).hexdigest()[:8]

    def _history(self, t: Timer, event: str, **detail) -> None:
        if self.on_history is None:
            return
        try:
            self.on_history({"at": self.now(), "kind": t.kind, "item": t.id, "device": t.device, "event": event,
                             "name": t.name, "detail": {"label": t.label, "duration_s": t.duration_s,
                                                        "ends_at": t.ends_at, "clock": t.clock, **detail}})
        except Exception:  # noqa: BLE001 - the history never stops a timer
            import logging
            logging.getLogger(__name__).exception("timer history")

    async def add(self, device: str, seconds: float, label: str = "", kind: str = "timer", clock: str = "") -> Timer:
        t = Timer(self.new_id(), device, label.strip(), float(seconds), self.now() + float(seconds),
                  False, kind, clock)
        self._db.execute(f"INSERT INTO timers ({COLS}) VALUES (?,?,?,?,?,0,?,?)",
                         (t.id, t.device, t.label, t.duration_s, t.ends_at, t.kind, t.clock))
        self._db.commit()
        self._history(t, "created")
        await self._changed(device)
        return t

    async def cancel(self, timer_id: str) -> Timer | None:
        """Remove a timer, running or ringing (cancelling a ringing timer stops its alert)."""
        t = self.get(timer_id)
        if t:
            self._db.execute("DELETE FROM timers WHERE id = ?", (timer_id,))
            self._db.commit()
            self._history(t, "stopped" if t.ringing else "cancelled")
            await self._changed(t.device)
            if t.ringing:
                await self._stopped(t.device, [t])
        return t

    async def dismiss(self, device: str, ids: list[str] | None = None, snooze: bool = False,
                      event: str = "") -> list[Timer]:
        """Stop ringing timers on a device (all of them, or the given ids). Returns the ones stopped. `snooze`:
        they are coming back, so on_stopped isn't told. `event`: what the history calls it (stopped, snoozed)."""
        gone = [t for t in self.ringing(device) if ids is None or t.id in ids]
        if gone:
            self._db.executemany("DELETE FROM timers WHERE id = ?", [(t.id,) for t in gone])
            self._db.commit()
            for t in gone:
                self._history(t, event or ("snoozed" if snooze else "stopped"))
            await self._changed(device)
            if not snooze:
                await self._stopped(device, gone)
        return gone

    async def dismiss_ids(self, ids: list[str]) -> list[Timer]:
        """Stop these ringing timers whatever device they are on (Stop on any screen). Returns the ones stopped."""
        devices = dict.fromkeys(t.device for t in self.ringing() if t.id in ids)
        gone: list[Timer] = []
        for dev in devices:
            gone += await self.dismiss(dev, ids)
        return gone

    async def extend(self, timer_id: str, seconds: float) -> Timer | None:
        """Add time to a timer (+1 min). A running one ends later (same id); a ringing one (or one whose time is up, which
        the device may already be ringing) stops and runs again
        for `seconds` as a new timer with the same name (a new id, as a snooze, so a device that rang the old id
        stops). An alarm isn't extended (it has snooze): None. Returns the timer now running, or None."""
        t = self.get(timer_id)
        if t is None or t.kind != "timer" or not 1 <= seconds <= 3600:
            return None
        if not t.ringing and t.ends_at > self.now():
            self._db.execute("UPDATE timers SET ends_at = ends_at + ?, duration_s = duration_s + ? WHERE id = ?",
                             (seconds, seconds, timer_id))
            self._db.commit()
            self._history(t, "extended", added_s=seconds)
            await self._changed(t.device)
            return self.get(timer_id)
        if t.ringing:
            await self.dismiss(t.device, [t.id], snooze=True, event="extended")
        else:  # its time is up but the server hasn't marked it ringing yet: the device may already be ringing it
            self._db.execute("DELETE FROM timers WHERE id = ?", (t.id,))
            self._db.commit()
            self._history(t, "extended", added_s=seconds)
        return await self.add(t.device, seconds, t.label or t.name.removesuffix(" timer"), kind="timer")

    async def _stopped(self, device: str, gone: list[Timer]) -> None:
        if self.on_stopped:
            r = self.on_stopped(device, gone)
            if asyncio.iscoroutine(r):
                await r

    async def rang(self, timer_id: str) -> Timer | None:
        """A device says it started ringing this timer: make sure the server shows it ringing too."""
        t = self.get(timer_id)
        if t and not t.ringing and t.ends_at <= self.now() + 2.0:
            await self.start_ringing([t])
        return t

    async def _changed(self, device: str) -> None:
        self._wake.set()
        if self.on_change:
            r = self.on_change(device)
            if asyncio.iscoroutine(r):
                await r

    async def start_ringing(self, due: list[Timer]) -> None:
        self._db.executemany("UPDATE timers SET ringing = 1 WHERE id = ?", [(t.id,) for t in due])
        self._db.commit()
        for t in due:
            t.ringing = True
            self._history(t, "rang")
        for dev in dict.fromkeys(t.device for t in due):
            await self._changed(dev)
        for t in due:
            if self.on_ring:
                r = self.on_ring(t)
                if asyncio.iscoroutine(r):
                    await r

    async def fire_due(self) -> list[Timer]:
        """Start ringing timers that are due; drop ones that have rung for their ring_max. Returns the newly ringing.
        After a restart, a timer that ended while the server was down rings now if it is still within ring_max."""
        now = self.now()
        stale = [t for t in self.list() if t.ends_at + t.ring_max <= now]
        if stale:
            self._db.executemany("DELETE FROM timers WHERE id = ?", [(t.id,) for t in stale])
            self._db.commit()
            for t in stale:
                self._history(t, "expired")      # rang its ring_max out (or ended while the server was down)
            for dev in dict.fromkeys(t.device for t in stale):
                await self._changed(dev)
        due = [t for t in self.running() if t.ends_at <= now]
        if due:
            await self.start_ringing(due)
        return due

    def next_due(self) -> float | None:
        ts = self.list()
        if not ts:
            return None
        return min(t.ends_at + (t.ring_max if t.ringing else 0.0) for t in ts)

    async def run(self) -> None:
        while True:
            self._wake.clear()
            try:
                await self.fire_due()
            except Exception:  # noqa: BLE001
                import logging
                logging.getLogger(__name__).exception("timer scheduler")
            nxt = self.next_due()
            delay = 3600.0 if nxt is None else nxt - self.now()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=max(0.05, min(delay, 3600.0)))
            except asyncio.TimeoutError:
                pass

    def start(self) -> None:
        self._task = asyncio.create_task(self.run())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
