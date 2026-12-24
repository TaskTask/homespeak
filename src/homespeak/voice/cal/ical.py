# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Just enough iCalendar (RFC 5545) to read events: the title, the place, the start and the end, as aware datetimes.

The CalDAV query asks the server to expand recurring events (RFC 4791 9.6.5), so each instance arrives on its own
with its times in UTC; DTSTART with a TZID, floating times and all-day dates are handled too. Descriptions are never
read. Cancelled instances are dropped."""
from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger(__name__)

TITLE_MAX = 80
MAX_LENGTH = dt.timedelta(days=366)       # a longer event (or a hostile DURATION) is cut to this
_DUR = re.compile(r"^([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


@dataclass
class Event:
    start: dt.datetime          # aware, in the house's time zone
    end: dt.datetime
    all_day: bool
    title: str
    where: str = ""
    recurring_unexpanded: bool = False
    recurring: bool = False     # an instance of a repeating event (the server's expansion gives it a RECURRENCE-ID)


def unfold(text: str) -> list[str]:
    out: list[str] = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line[:1] in (" ", "\t") and out:
            out[-1] += line[1:]
        elif line:
            out.append(line)
    return out


def _split(line: str) -> tuple[str, dict[str, str], str]:
    """'DTSTART;TZID=America/New_York:20261211T090000' -> ('DTSTART', {'TZID': ...}, '20261211T090000')."""
    quoted, cut = False, -1
    for i, ch in enumerate(line):
        if ch == '"':
            quoted = not quoted
        elif ch == ":" and not quoted:
            cut = i
            break
    head, value = (line[:cut], line[cut + 1:]) if cut >= 0 else (line, "")
    parts = head.split(";")
    params = {}
    for p in parts[1:]:
        k, _, v = p.partition("=")
        params[k.upper()] = v.strip('"')
    return parts[0].upper(), params, value


def text_value(v: str) -> str:
    out, i = [], 0
    while i < len(v):
        if v[i] == "\\" and i + 1 < len(v):
            nxt = v[i + 1]
            out.append(" " if nxt in "nN" else nxt)
            i += 2
        else:
            out.append(v[i])
            i += 1
    return "".join(out).strip()


def when(value: str, params: dict[str, str], tz: dt.tzinfo) -> tuple[dt.datetime, bool] | None:
    """A DTSTART/DTEND value -> (aware datetime in `tz`, all_day)."""
    v = value.strip()
    try:
        if params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", v):
            d = dt.datetime.strptime(v[:8], "%Y%m%d")
            return d.replace(tzinfo=tz), True
        t = dt.datetime.strptime(v.rstrip("Z"), "%Y%m%dT%H%M%S")
    except ValueError:
        return None
    if v.endswith("Z"):
        t = t.replace(tzinfo=dt.timezone.utc)
    elif params.get("TZID"):
        try:
            t = t.replace(tzinfo=ZoneInfo(params["TZID"].lstrip("/")))
        except (ZoneInfoNotFoundError, ValueError, OSError, TypeError):
            t = t.replace(tzinfo=tz)            # a non-IANA zone name: the house's zone is the best guess
    else:
        t = t.replace(tzinfo=tz)                # floating time
    return t.astimezone(tz), False


def duration(v: str) -> dt.timedelta | None:
    m = _DUR.match(v.strip())
    if not m:
        return None
    w, d, h, mi, s = (min(int(x or 0), 10 ** 7) for x in m.groups()[1:])
    td = min(dt.timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s), MAX_LENGTH)
    return -td if m.group(1) == "-" else td


def events(text: str, tz: dt.tzinfo) -> list[Event]:
    """Every VEVENT in an iCalendar text (one calendar object, or several run together)."""
    out: list[Event] = []
    cur: dict[str, tuple[dict[str, str], str]] | None = None
    depth = 0                                     # inside a VALARM or other sub-component of the event
    for line in unfold(text):
        name, params, value = _split(line)
        if name == "BEGIN":
            if value.upper() == "VEVENT":
                cur, depth = {}, 0
            elif cur is not None:
                depth += 1
            continue
        if name == "END":
            if value.upper() == "VEVENT" and cur is not None:
                try:
                    ev = _event(cur, tz)
                except Exception as e:  # noqa: BLE001 - event text is from anyone: one bad event is skipped
                    log.warning("calendar: skipped an event that couldn't be read (%s)", type(e).__name__)
                    ev = None
                if ev:
                    out.append(ev)
                cur = None
            elif cur is not None:
                depth -= 1
            continue
        if cur is not None and depth == 0 and name not in cur:
            cur[name] = (params, value)
    return out


def _event(p: dict[str, tuple[dict[str, str], str]], tz: dt.tzinfo) -> Event | None:
    if p.get("STATUS", ({}, ""))[1].upper() == "CANCELLED" or "DTSTART" not in p:
        return None
    s = when(p["DTSTART"][1], p["DTSTART"][0], tz)
    if s is None:
        return None
    start, all_day = s
    end = None
    if "DTEND" in p:
        e = when(p["DTEND"][1], p["DTEND"][0], tz)
        end = e[0] if e else None
    elif "DURATION" in p and (d := duration(p["DURATION"][1])) is not None:
        end = start + d
    if end is None or end < start:
        end = start + (dt.timedelta(days=1) if all_day else dt.timedelta(0))
    end = min(end, start + MAX_LENGTH)
    return Event(start=start, end=end, all_day=all_day,
                 title=text_value(p.get("SUMMARY", ({}, ""))[1])[:TITLE_MAX] or "(no title)",
                 where=text_value(p.get("LOCATION", ({}, ""))[1])[:TITLE_MAX],
                 recurring_unexpanded="RRULE" in p, recurring="RRULE" in p or "RECURRENCE-ID" in p)
