# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Calendars Home Assistant already has (Google, local, holidays…), read over the voice engine's own Home Assistant
link: no login of their own. A calendar is named by its entity id (calendar.family), so it can sit beside CalDAV
calendars (named by display name) in `calendar: calendars:` without the two ever meaning the same thing.

`MultiSource` puts the two together: a name that starts with "calendar." goes to Home Assistant, any other to
CalDAV."""
from __future__ import annotations

import datetime as dt
from typing import Any

from .ical import Event
from .reader import CalendarError

PREFIX = "calendar."


def is_ha(name: str) -> bool:
    return name.startswith(PREFIX)


def _when(v: Any, tz: dt.tzinfo) -> tuple[dt.datetime, bool] | None:
    s = str(v or "")
    try:
        if len(s) == 10:
            d = dt.date.fromisoformat(s)
            return dt.datetime(d.year, d.month, d.day, tzinfo=tz), True
        t = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=tz)).astimezone(tz), False


class HACalendarSource:
    """`ha` is the voice engine's HAClient (anything with `connected`, `command` and `call_service`)."""

    def __init__(self, ha: Any, tz: dt.tzinfo):
        self.ha, self.tz = ha, tz

    def __repr__(self) -> str:
        return "HACalendarSource()"

    async def names(self) -> list[str]:
        if not getattr(self.ha, "connected", False):
            raise CalendarError("Home Assistant isn't connected")
        try:
            states = await self.ha.command({"type": "get_states"}, timeout=15.0)
        except Exception as e:  # noqa: BLE001
            raise CalendarError(f"Home Assistant didn't list its calendars ({type(e).__name__})") from None
        return sorted(s["entity_id"] for s in states or [] if isinstance(s, dict)
                      and str(s.get("entity_id") or "").startswith(PREFIX))

    async def events(self, name: str, start: dt.datetime, end: dt.datetime) -> list[Event]:
        if not is_ha(name):
            raise CalendarError(f"{name!r} isn't a Home Assistant calendar")
        if not getattr(self.ha, "connected", False):
            raise CalendarError("Home Assistant isn't connected")
        try:
            res = await self.ha.call_service("calendar", "get_events",
                                             {"start_date_time": start.isoformat(), "end_date_time": end.isoformat()},
                                             target={"entity_id": name}, return_response=True)
        except Exception as e:  # noqa: BLE001
            raise CalendarError(f"Home Assistant didn't read {name} ({type(e).__name__})") from None
        out: list[Event] = []
        for e in ((res or {}).get(name) or {}).get("events") or []:
            s, f = _when(e.get("start"), self.tz), _when(e.get("end"), self.tz)
            if not s:
                continue
            out.append(Event(s[0], f[0] if f else s[0], s[1], str(e.get("summary") or "(no title)")[:80],
                             str(e.get("location") or "")[:80]))
        return out


class MultiSource:
    """CalDAV and Home Assistant calendars as one source. Either may be None (not set up)."""

    def __init__(self, caldav: Any = None, ha: Any = None):
        self.caldav, self.ha = caldav, ha

    async def names(self) -> list[str]:
        out: list[str] = []
        errors: list[str] = []
        for src in (self.caldav, self.ha):
            if src is None:
                continue
            try:
                out += await src.names()
            except CalendarError as e:
                errors.append(str(e))
        if errors and not out:
            raise CalendarError("; ".join(errors))
        return out

    async def events(self, name: str, start: dt.datetime, end: dt.datetime) -> list[Event]:
        src = self.ha if is_ha(name) else self.caldav
        if src is None:
            raise CalendarError("Home Assistant calendars aren't set up" if is_ha(name)
                                else "the calendar account isn't set up")
        return await src.events(name, start, end)
