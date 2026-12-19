# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The morning brief (#4): when a morning alarm is stopped (not snoozed), a short spoken summary of today's weather
and the first thing on the calendar. Built from a template, not by the model: it is quick, costs nothing, and
calendar text (untrusted) is only read out, never interpreted. Said on its own after a morning alarm only with
`morning_brief: enabled: true` in voice.yaml, which is off (the owner, Dec 13); get_briefing says it when asked."""
from __future__ import annotations

import datetime as dt
import logging
import re
from typing import Any
from zoneinfo import ZoneInfo

from .cal import CalendarError
from .ha.base import HAUnavailable
from .tools.base import Conversation, DeviceContext, ToolContext

log = logging.getLogger(__name__)

MORNING = (4, 12)        # an alarm that rang from 4 AM to noon is a morning alarm


def is_morning_alarm(timers: list, tz: str) -> bool:
    for t in timers:
        if t.kind == "alarm" and MORNING[0] <= dt.datetime.fromtimestamp(t.ends_at, ZoneInfo(tz)).hour < MORNING[1]:
            return True
    return False


WET_CONDITIONS = {"rain", "heavy rain", "snow", "sleet", "hail", "thunderstorms and rain"}


def _hour_of(word: str) -> int | None:
    m = re.fullmatch(r"(\d{1,2}) (AM|PM)", word.strip())
    if m:
        return int(m[1]) % 12 + (12 if m[2] == "PM" else 0)
    return {"noon": 12, "midnight": 0}.get(word.strip())


def _weather_sentence(r: dict[str, Any], now: dt.datetime) -> str:
    """'Today: rain until 4 PM, high of 46, low of 38.'"""
    d = r.get("day") or {}
    if not d:
        return ""
    cond, what = d["condition"], d.get("what", "rain")
    if d.get("rain") == "likely":
        lead = cond if cond in WET_CONDITIONS else f"{cond}, {what} likely"
        if d.get("wet_hours"):
            start, _, end = d["wet_hours"].partition(" to ")
            h = _hour_of(start)
            lead += f" until {end}" if h is not None and h <= now.hour else f" from {d['wet_hours']}"
    elif d.get("rain") == "possible":
        lead = f"{cond}, a chance of {what}"
    else:
        lead = cond
    temps = (f", high of {d['high']}" if "high" in d else "") + (f", low of {d['low']}" if "low" in d else "")
    return f"Today: {lead}{temps}."


def _event_sentence(events: list[dict[str, Any]], now: dt.datetime) -> str:
    timed = [e for e in events if not e["all_day"] and e["end"] > now]
    if timed:
        e = timed[0]
        when = "now" if e["start"] <= now else f"at {e['start'].strftime('%-I:%M %p').replace(':00', '')}"
        return f"First up: {e['title']} {when}."
    allday = [e for e in events if e["all_day"]]
    if allday:
        return f"Today: {allday[0]['title']}."
    return "Nothing on the calendar today."


async def morning_brief(services, device: str, room: str = "", dev: DeviceContext | None = None,
                        conv: Conversation | None = None) -> str:
    """'Good morning. Today: rain, high of 46, low of 38, rain likely from 3 AM to 4 PM. First up: Team standup at
    9 AM.' Leaves out what it can't get (no weather entity, no calendars, HA down). The first event comes only from
    calendars the person present may hear (D48): `dev` is the exchange's device when asked (get_briefing); after
    an alarm there is nobody, so only `anyone` calendars. `conv` is the exchange's conversation when asked, so a
    gated calendar read for the brief is withheld from the history like a calendar answer (tools/base.py)."""
    from .tools.calendar_tools import read_events
    from .tools.weather import weather_report
    ctx = ToolContext(services, dev or DeviceContext(device, room), conv if conv is not None else Conversation())
    tz = ZoneInfo(services.timezone)
    now = dt.datetime.fromtimestamp(services.now(), tz)
    out = ["Good morning."]
    try:
        r = await weather_report(ctx, "today")
        if "unavailable" not in r:
            out.append(_weather_sentence(r, now))
    except HAUnavailable as e:
        log.info("morning brief: no weather (%s)", e)
    if services.features.calendars:
        try:
            end = now.replace(hour=0, minute=0, second=0, microsecond=0) + dt.timedelta(days=1)
            events, failed = await read_events(ctx, now, end)
            if events or not failed:          # don't say "nothing on" when a calendar couldn't be read
                out.append(_event_sentence(events, now))
        except CalendarError as e:
            log.info("morning brief: no calendar (%s)", e)
    return " ".join(x for x in out if x)
