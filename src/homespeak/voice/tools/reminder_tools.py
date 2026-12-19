# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Reminders (#1): set_reminder, list_reminders, edit_reminder, delete_reminder. The server keeps them
(reminders/store.py) and speaks each one at its time, after a chime of its own."""
from __future__ import annotations

import datetime as dt
import re
from typing import Any
from zoneinfo import ZoneInfo

from ..timers.clock import ClockTime, next_occurrence, on_day, parse_clock, say_clock, say_when
from .base import Tool, ToolContext, web_tainted

MAX_AHEAD_S = 366 * 86400
STOP = {"the", "my", "a", "an", "to", "reminder", "reminders", "remind", "me", "about", "for", "that", "one", "it",
        "of", "at", "on", "in", "and", "i", "need"}


def _words(s: str) -> set[str]:
    return {w.rstrip("s") for w in re.findall(r"[a-z0-9']+", s.lower())} - {w.rstrip("s") for w in STOP}


def _secs(args: dict[str, Any], prefix: str = "") -> float:
    return float(args.get(f"{prefix}hours") or 0) * 3600 + float(args.get(f"{prefix}minutes") or 0) * 60


def _clock_of(ts: float, tz: str) -> str:
    t = dt.datetime.fromtimestamp(ts, ZoneInfo(tz))
    return say_clock(t.hour, t.minute)


def _when(ctx: ToolContext, args: dict[str, Any], near: float | None = None) -> tuple[float, str] | dict[str, Any]:
    """The due time from the arguments: minutes/hours from now, or time (and day). `near`: the reminder being
    moved; a time with no day stays on its day, and a time with no AM/PM is the one nearer its old time."""
    svc = ctx.services
    now, tz = svc.now(), svc.timezone
    if _secs(args) > 0:
        ts = now + _secs(args)
    elif args.get("time"):
        try:
            c = parse_clock(str(args["time"]))
        except ValueError:
            return {"error": f"I couldn't read {args['time']!r} as a clock time; ask for it like '7:30 PM'"}
        try:
            if args.get("day"):
                ts, _ = on_day(c, str(args["day"]), now, tz)
            elif near is not None:
                ts = _same_day(c, near, now, tz)
            else:
                ts, _ = next_occurrence(c, now, tz)
        except ValueError as e:
            return {"error": f"{e}; ask for a later time or another day"}
    elif args.get("day") and near is not None:
        old = dt.datetime.fromtimestamp(near, ZoneInfo(tz))
        try:
            ts, _ = on_day(ClockTime(old.hour, old.minute, False), str(args["day"]), now, tz)
        except ValueError as e:
            return {"error": str(e)}
    else:
        return {"error": "when?", "say": "Ask when to remind them."}
    if ts > now + MAX_AHEAD_S:
        return {"error": "reminders can be at most a year ahead"}
    if ts <= now:
        return {"error": "that time has already passed"}
    return ts, _clock_of(ts, tz)


def _same_day(c: ClockTime, near: float, now: float, tz: str) -> float:
    """'Move that to 8': 8 on the reminder's own day; with no AM/PM, whichever of 8 AM and 8 PM is nearer the old
    time. If that has passed, the next time the clock shows it."""
    z = ZoneInfo(tz)
    d = dt.datetime.fromtimestamp(near, z).date()
    hours = [c.hour, c.hour + 12] if c.ambiguous else [c.hour]
    cands = [dt.datetime(d.year, d.month, d.day, h % 24, c.minute, tzinfo=z).timestamp() for h in hours]
    ts = min(cands, key=lambda t: abs(t - near))
    if ts <= now + 1:
        ts, _ = next_occurrence(c, now, tz)
    return ts


def _pub(r, ctx: ToolContext) -> dict[str, Any]:
    return {"text": r.text, "when": say_when(r.due, ctx.services.now(), ctx.services.timezone)}


def _find(ctx: ToolContext, which: str) -> list:
    """Reminders whose words best match `which`; empty `which` means the last one set or changed."""
    store = ctx.services.reminders
    if not which.strip() or _words(which) <= {"last", "latest", "new", "newest"}:
        last = store.last(ctx.device.name)
        return [last] if last else []
    want = _words(which)
    scored = [(len(want & _words(r.text)), r) for r in store.list(ctx.device.name)]
    best = max((s for s, _ in scored), default=0)
    return [r for s, r in scored if s == best] if best else []


async def set_reminder(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    text = (args.get("text") or "").strip()
    if not text:
        return {"error": "what should the reminder say?", "say": "Ask what to remind them about."}
    w = _when(ctx, args)
    if isinstance(w, dict):
        return w
    ts, clock = w
    r = await ctx.services.reminders.add(ctx.device.name, text, ts, clock)
    when = say_when(ts, ctx.services.now(), ctx.services.timezone)
    return {"ok": True, "text": r.text, "when": when,
            "say": f"Confirm in a few words, e.g. 'OK, I'll remind you to {r.text} at {when}.'"}


async def list_reminders(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    rs = ctx.services.reminders.list(ctx.device.name)
    return {"reminders": [_pub(r, ctx) for r in rs]}


async def edit_reminder(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    store = ctx.services.reminders
    if not store.list(ctx.device.name):
        return {"error": "there are no reminders"}
    found = _find(ctx, args.get("which") or "")
    if not found:
        return {"error": f"no reminder like {args.get('which')!r}",
                "reminders": [_pub(r, ctx) for r in store.list(ctx.device.name)]}
    if len(found) > 1:
        return {"error": "ambiguous", "reminders": [_pub(r, ctx) for r in found], "say": "Ask which one."}
    r = found[0]
    due = clock = None
    if _secs(args, "later_") > 0:
        due = r.due + _secs(args, "later_")
        clock = _clock_of(due, ctx.services.timezone)
    elif _secs(args) > 0 or args.get("time") or args.get("day"):
        w = _when(ctx, args, near=r.due)
        if isinstance(w, dict):
            return w
        due, clock = w
    if due is None and not args.get("text"):
        return {"error": "nothing to change: give a new time, day or text"}
    old = _pub(r, ctx)
    r = await store.update(r.id, text=args.get("text"), due=due, clock=clock)
    return {"ok": True, "was": old, "now": _pub(r, ctx)}


async def delete_reminder(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    store = ctx.services.reminders
    rs = store.list(ctx.device.name)
    if not rs:
        return {"error": "there are no reminders"}
    if args.get("all"):
        await store.delete([r.id for r in rs])
        return {"ok": True, "deleted": [r.text for r in rs]}
    found = _find(ctx, args.get("which") or "")
    if not found:
        return {"error": f"no reminder like {args.get('which')!r}", "reminders": [_pub(r, ctx) for r in rs]}
    if len(found) > 1:
        return {"error": "ambiguous", "reminders": [_pub(r, ctx) for r in found], "say": "Ask which one."}
    await store.delete([found[0].id])
    return {"ok": True, "deleted": [found[0].text]}


WHEN = {
    "time": {"type": "string", "description": "a clock time as said, normalised like '7:00 PM', '8:30 AM', 'noon'; "
                                              "leave off AM/PM only if the user did"},
    "day": {"type": "string", "description": "today, tomorrow, a weekday, or YYYY-MM-DD; omit for the next time "
                                             "the clock shows `time`"},
    "minutes": {"type": "number", "description": "in this many minutes from now (with hours)"},
    "hours": {"type": "number"},
}
WHICH = {"type": "string", "description": "words from the reminder ('the bins'); omit for the last one set or "
                                          "changed ('that', 'it')"}


def tools() -> list[Tool]:
    return [
        Tool("set_reminder", "Set a reminder that is spoken aloud at its time: 'remind me to take out the bins at "
             "7 PM' (text='take out the bins', time='7:00 PM'), 'remind me in 20 minutes to check the oven', "
             "'remind me tomorrow at 9 to call the dentist'. text is what to remind them of, as a short phrase.",
             {"type": "object", "properties": {"text": {"type": "string"}, **WHEN}, "required": ["text"],
              "additionalProperties": False},
             set_reminder),
        Tool("list_reminders", "List the reminders set on this nightstand and when each is due.",
             {"type": "object", "properties": {}, "additionalProperties": False}, list_reminders),
        Tool("edit_reminder", "Change a reminder's time or text: 'move that to 8' (time='8', no which: the last "
             "one), 'make the bins reminder tomorrow' (which='bins', day='tomorrow'), 'push it back half an hour' "
             "(later_minutes=30). A new time with no day keeps the reminder's day.",
             {"type": "object", "properties": {"which": WHICH, **WHEN, "later_minutes": {"type": "number"},
                                               "later_hours": {"type": "number"},
                                               "text": {"type": "string", "description": "new text, if changed"}},
              "additionalProperties": False},
             edit_reminder),
        Tool("delete_reminder", "Delete a reminder ('delete my bins reminder': which='bins'; 'cancel that': no "
             "which), or all=true for every reminder on this nightstand.",
             {"type": "object", "properties": {"which": WHICH, "all": {"type": "boolean"}},
              "additionalProperties": False},
             delete_reminder),
    ]
