# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Clock times for alarms and "timer until 8 AM": parse what was said, find the next occurrence in local time
(DST-aware), and say it back."""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from zoneinfo import ZoneInfo

NUMBERS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                       "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
NUMBERS.update({"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "oh": 0, "o": 0})


@dataclass(frozen=True)
class ClockTime:
    hour: int            # 0..23
    minute: int
    ambiguous: bool      # "7" or "7:30" with no AM/PM: whichever of 7 AM / 7 PM comes first


def _words_to_digits(s: str) -> str:
    """'eight thirty' -> '8 30', 'seven forty five' -> '7 45', 'six oh five' -> '6 05'."""
    toks = s.split()
    out: list[str] = []
    i = 0
    while i < len(toks):
        w = toks[i]
        if w in NUMBERS:
            n = NUMBERS[w]
            if n in (20, 30, 40, 50) and i + 1 < len(toks) and toks[i + 1] in NUMBERS and NUMBERS[toks[i + 1]] < 10:
                n += NUMBERS[toks[i + 1]]
                i += 1
            if w in ("oh", "o") and i + 1 < len(toks) and toks[i + 1] in NUMBERS:
                out.append(f"0{NUMBERS[toks[i + 1]]}")
                i += 2
                continue
            out.append(str(n))
        else:
            out.append(w)
        i += 1
    return " ".join(out)


def parse_clock(text: str) -> ClockTime:
    """'8:00 AM', '8am', '20:30', '08:00', 'noon', 'midnight', 'quarter past 7 pm', 'half past six in the evening',
    'quarter to 8', 'ten past 6', 'eight thirty', "7 o'clock". Raises ValueError if it isn't a clock time."""
    s = text.lower().strip()
    s = s.replace("a.m.", "am").replace("p.m.", "pm").replace("o'clock", "").replace("oclock", "")
    s = re.sub(r"[^a-z0-9: ]+", " ", s)
    s = re.sub(r"\b(at|for|the|until|till|til|by|about|around|this|tomorrow|today)\b", " ", s)
    s = _words_to_digits(" ".join(s.split()))
    s = re.sub(r"(\d)\s*(am|pm)\b", r"\1 \2", s)
    meridiem = None
    rel = re.search(r"\b(past|after|to|before)\b", s)
    if rel:      # "quarter past midnight" = 0:15, "quarter to midnight" = 23:45, "quarter to noon" = 11:45 AM
        before = rel[1] in ("to", "before")
        s = re.sub(r"\bmidnight\b", "24" if before else "0", s)
        s = re.sub(r"\b(noon|midday)\b", "12 am" if before else "12 pm", s)
    if re.search(r"\bnoon\b|\bmidday\b", s):
        return ClockTime(12, 0, False)
    if re.search(r"\bmidnight\b", s):
        return ClockTime(0, 0, False)
    if re.search(r"\bam\b|\bmorning\b", s):
        meridiem = "am"
    elif re.search(r"\bpm\b|\bafternoon\b|\bevening\b|\btonight\b", s):
        meridiem = "pm"
    night = bool(re.search(r"\bnight\b", s)) and meridiem is None
    s = re.sub(r"\b(am|pm|in|morning|afternoon|evening|tonight|night)\b", " ", s)
    s = " ".join(s.split())

    m = re.fullmatch(r"(quarter|half|\d{1,2})\s*(?:minutes?\s*)?(past|after|to|before)\s*(\d{1,2})", s)
    if m:
        mins = {"quarter": 15, "half": 30}.get(m[1]) or int(m[1])
        hour = int(m[3])
        if mins >= 60 or not 0 <= hour <= (24 if m[2] in ("to", "before") else 23) or (m[1] == "half" and m[2] in ("to", "before")):
            raise ValueError(f"not a clock time: {text!r}")
        h24 = hour > 12 or hour == 0
        if m[2] in ("to", "before"):
            minute = 60 - mins
            hour = (hour - 1) % 24 if h24 else (hour - 1 or 12)      # "quarter to 1" = 12:45
        else:
            minute = mins
        return _finish(hour, minute, meridiem, night, padded=h24, text=text)
    m = re.fullmatch(r"(\d{1,2})(?:[: ](\d{2}))?", s) or re.fullmatch(r"(\d{1,2})(\d{2})", s) if s else None
    if not m:
        raise ValueError(f"not a clock time: {text!r}")
    return _finish(int(m[1]), int(m[2] or 0), meridiem, night, padded=m[1].startswith("0") and len(m[1]) == 2,
                   text=text)


def _finish(hour: int, minute: int, meridiem: str | None, night: bool, padded: bool, text: str) -> ClockTime:
    if not 0 <= minute <= 59 or not 0 <= hour <= 23:
        raise ValueError(f"not a clock time: {text!r}")
    if meridiem:
        if hour == 0 or hour > 12:
            if hour > 12 and meridiem == "pm":
                return ClockTime(hour, minute, False)       # "20:30 pm": fine
            raise ValueError(f"not a clock time: {text!r}")
        hour = hour % 12 + (12 if meridiem == "pm" else 0)
        return ClockTime(hour, minute, False)
    if night and 1 <= hour <= 12:
        # "12 at night" = midnight, "3 at night" = 3 AM, "10 at night" = 10 PM
        hour = 0 if hour == 12 else hour if hour <= 5 else hour + 12
        return ClockTime(hour, minute, False)
    if hour == 0 or hour > 12 or padded:
        return ClockTime(hour, minute, False)
    return ClockTime(hour % 12, minute, True)


def next_occurrence(c: ClockTime, now: float, tz: str) -> tuple[float, int]:
    """The next time (epoch s, strictly after now) the local clock shows c, and its hour (0..23). Wall-clock in tz,
    so it is right across DST changes: a time that doesn't exist that day (2:30 AM in spring) rings an hour later."""
    z = ZoneInfo(tz)
    local = dt.datetime.fromtimestamp(now, z)
    hours = [c.hour, c.hour + 12] if c.ambiguous else [c.hour]
    best: tuple[float, int] | None = None
    for h in hours:
        for days in (0, 1, 2):
            d = local.date() + dt.timedelta(days=days)
            ts = dt.datetime(d.year, d.month, d.day, h, c.minute, tzinfo=z).timestamp()
            if ts > now + 1:
                if best is None or ts < best[0]:
                    best = (ts, h)
                break
    assert best is not None
    return best


def say_clock(hour: int, minute: int) -> str:
    """'8 AM', '8:30 PM', 'noon', 'midnight', '12:15 AM'."""
    if minute == 0 and hour == 12:
        return "noon"
    if minute == 0 and hour == 0:
        return "midnight"
    h12 = hour % 12 or 12
    ap = "AM" if hour < 12 else "PM"
    return f"{h12} {ap}" if minute == 0 else f"{h12}:{minute:02d} {ap}"


def day_word(ts: float, now: float, tz: str) -> str:
    z = ZoneInfo(tz)
    d = (dt.datetime.fromtimestamp(ts, z).date() - dt.datetime.fromtimestamp(now, z).date()).days
    return {0: "today", 1: "tomorrow"}.get(d, dt.datetime.fromtimestamp(ts, z).strftime("%A"))


WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def parse_day(day: str, now: float, tz: str) -> dt.date:
    """'today', 'tomorrow', a weekday ('friday': the next one, today included) or an ISO date -> a local date.
    Raises ValueError."""
    s = day.strip().lower().removeprefix("on ").removeprefix("this ").removeprefix("next ").strip()
    today = dt.datetime.fromtimestamp(now, ZoneInfo(tz)).date()
    if s in ("today", "tonight", "this evening", "this morning", "this afternoon"):
        return today
    if s == "tomorrow":
        return today + dt.timedelta(days=1)
    if s in WEEKDAYS:
        return today + dt.timedelta(days=(WEEKDAYS.index(s) - today.weekday()) % 7)
    return dt.date.fromisoformat(s)


def on_day(c: ClockTime, day: str, now: float, tz: str) -> tuple[float, int]:
    """The clock time on a given day (see parse_day), and its hour. A time with no AM/PM on a named day is the
    daytime one: 7 to 11 is AM, 12 is noon, 1 to 6 is PM (and on today, whichever is still ahead). A weekday
    whose time has passed today means that day next week. Raises ValueError for a time already past."""
    z = ZoneInfo(tz)
    d = parse_day(day, now, tz)
    if c.ambiguous:
        hours = [c.hour if 7 <= c.hour <= 11 else c.hour + 12 if c.hour <= 6 else 12]
        if d == dt.datetime.fromtimestamp(now, z).date():
            hours = [h for h in (c.hour, c.hour + 12)
                     if dt.datetime(d.year, d.month, d.day, h, c.minute, tzinfo=z).timestamp() > now + 1] or hours
    else:
        hours = [c.hour]
    h = hours[0]
    ts = dt.datetime(d.year, d.month, d.day, h, c.minute, tzinfo=z).timestamp()
    if ts <= now + 1 and day.strip().lower().removeprefix("on ").removeprefix("this ").strip() in WEEKDAYS:
        d += dt.timedelta(days=7)
        ts = dt.datetime(d.year, d.month, d.day, h, c.minute, tzinfo=z).timestamp()
    if ts <= now + 1:
        raise ValueError("that time has already passed")
    return ts, h


def say_when(ts: float, now: float, tz: str) -> str:
    """'7 PM today', '9 AM tomorrow', '8:30 AM Friday', '9 AM on December 24'."""
    z = ZoneInfo(tz)
    t = dt.datetime.fromtimestamp(ts, z)
    days = (t.date() - dt.datetime.fromtimestamp(now, z).date()).days
    day = {0: "today", 1: "tomorrow"}.get(days) or (t.strftime("%A") if days < 7 else t.strftime("on %B %-d"))
    return f"{say_clock(t.hour, t.minute)} {day}"
