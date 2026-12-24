# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The calendar reader the tools use: events from a source (CalDAV, or the evals' fake), cached for a few minutes so
the briefing and repeat questions don't ask the server every time."""
from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from .ical import Event


class CalendarError(Exception):
    """The calendar couldn't be read. The message is safe to log and to show: no credentials, no URLs."""


class Source(Protocol):
    async def names(self) -> list[str]: ...
    async def events(self, name: str, start: dt.datetime, end: dt.datetime) -> list[Event]: ...


@dataclass
class _Entry:
    at: float
    start: dt.datetime
    end: dt.datetime
    events: list[Event]


class CalendarReader:
    def __init__(self, source: Source, tz: dt.tzinfo, ttl_s: float = 300, now: Callable[[], float] = time.time):
        self.source, self.tz, self.ttl_s, self.now = source, tz, ttl_s, now
        self._cache: dict[str, list[_Entry]] = {}

    async def names(self) -> list[str]:
        return await self.source.names()

    async def events(self, name: str, start: dt.datetime, end: dt.datetime) -> list[Event]:
        """Events of calendar `name` that overlap start..end. Whole local days are fetched and kept for ttl_s."""
        t = self.now()
        entries = [e for e in self._cache.get(name, []) if t - e.at < self.ttl_s]
        hit = next((e for e in entries if e.start <= start and e.end >= end), None)
        if hit is None:
            s = start.astimezone(self.tz).replace(hour=0, minute=0, second=0, microsecond=0)
            e = end.astimezone(self.tz)
            if e.time() != dt.time(0) or e <= s:
                e = e.replace(hour=0, minute=0, second=0, microsecond=0) + dt.timedelta(days=1)
            hit = _Entry(t, s, e, await self.source.events(name, s, e))
            entries = [*entries[-7:], hit]
        self._cache[name] = entries
        return [ev for ev in hit.events if ev.start < end and (ev.end > start or (ev.end == ev.start >= start))]

    def clear(self) -> None:
        self._cache.clear()


def _parse(v: Any, tz: dt.tzinfo) -> tuple[dt.datetime, bool] | None:
    s = str(v or "")
    try:
        if len(s) == 10:
            d = dt.date.fromisoformat(s)
            return dt.datetime(d.year, d.month, d.day, tzinfo=tz), True
        t = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=tz)).astimezone(tz), False


class FakeCalendarSource:
    """The evals' calendars: {display name: [{summary, start, end, location, description, recurring}]} with ISO times
    (a bare date is all day; `recurring: true` marks an instance of a repeating event). `queries` records each fetch; `available=False` makes every read fail like a dead server."""

    def __init__(self, data: dict[str, list[dict[str, Any]]] | None, tz: dt.tzinfo, available: bool = True):
        self.data, self.tz, self.available = data or {}, tz, available
        self.queries: list[tuple[str, dt.datetime, dt.datetime]] = []

    async def names(self) -> list[str]:
        if not self.available:
            raise CalendarError("can't reach the calendar server")
        return sorted(self.data)

    async def events(self, name: str, start: dt.datetime, end: dt.datetime) -> list[Event]:
        if not self.available:
            raise CalendarError("can't reach the calendar server")
        if name not in self.data:
            raise CalendarError(f"there's no calendar called {name!r} on the account")
        self.queries.append((name, start, end))
        out = []
        for e in self.data[name]:
            s, f = _parse(e.get("start"), self.tz), _parse(e.get("end"), self.tz)
            if not s:
                continue
            ev = Event(s[0], f[0] if f else s[0], s[1], str(e.get("summary") or "(no title)")[:80],
                       str(e.get("location") or "")[:80], recurring=bool(e.get("recurring")))
            if ev.start < end and ev.end > start:
                out.append(ev)
        return out
