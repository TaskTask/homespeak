# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Timers and alarms: set_timer, cancel_timer, extend_timer, list_timers, set_alarm, cancel_alarm, stop_timer_alert,
snooze_alarm, get_time."""
from __future__ import annotations

import datetime as dt
import logging
import re
from typing import Any
from zoneinfo import ZoneInfo

from ..timers.clock import day_word, next_occurrence, parse_clock, say_clock
from .base import Tool, ToolContext, web_tainted

log = logging.getLogger(__name__)

SNOOZE_MIN = 9


def say_duration(s: float) -> str:
    s = int(round(s))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h} hour{'s' * (h != 1)}")
    if m:
        parts.append(f"{m} minute{'s' * (m != 1)}")
    if sec and not h:
        parts.append(f"{sec} second{'s' * (sec != 1)}")
    return " ".join(parts) or "0 seconds"


def _secs(args: dict[str, Any]) -> float:
    return float(args.get("hours") or 0) * 3600 + float(args.get("minutes") or 0) * 60 + float(args.get("seconds") or 0)


def _resolve(ctx: ToolContext, text: str) -> tuple[float, str, str] | dict[str, Any]:
    """A spoken clock time -> (epoch of its next occurrence, '8 AM', 'today'/'tomorrow'), or an error dict."""
    try:
        c = parse_clock(str(text))
    except ValueError:
        return {"error": f"I couldn't read {text!r} as a clock time; ask for it like '7:30 AM'"}
    now = ctx.services.now()
    ts, hour = next_occurrence(c, now, ctx.services.timezone)
    return ts, say_clock(hour, c.minute), day_word(ts, now, ctx.services.timezone)


async def set_timer(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    store = ctx.services.timers
    clock = ""
    if args.get("until"):
        if _secs(args) > 0:
            return {"error": "give either a duration or an end time, not both"}
        r = _resolve(ctx, args["until"])
        if isinstance(r, dict):
            return r
        ts, clock, day = r
        secs = ts - store.now()
    else:
        secs = _secs(args)
    if secs <= 0:
        return {"error": "a timer needs a duration"}
    if secs > 24 * 3600:
        return {"error": "timers can be at most 24 hours"}
    t = await store.add(ctx.device.name, secs, args.get("label") or "", clock=clock)
    await _show_timers(ctx, t.id, "set")
    out = {"ok": True, "id": t.id, "name": t.name, "duration": say_duration(secs),
           "timers_now": len(store.of_kind(ctx.device.name, "timer"))}
    if clock:
        out["until"] = f"{clock} {day}" if day != "today" else clock
        out["say"] = f"Confirm with the duration and the end time, e.g. 'Timer set for {say_duration(secs)}, " \
                     f"until {out['until']}.'"
    return out


def _pub(t, now: float, tz: str) -> dict[str, Any]:
    d: dict[str, Any] = {"name": t.name, "label": t.label or None}
    if t.kind == "alarm":
        d["rings_at"] = f"{t.clock} {day_word(t.ends_at, now, tz)}"
    else:
        d["duration"] = say_duration(t.duration_s)
    if t.ringing:
        d["ringing"] = True
    else:
        d["remaining"] = say_duration(t.remaining(now))
    return d


def _label_match(ts: list, label: str) -> list:
    words = set(re.findall(r"[a-z0-9]+", label.lower())) - {"timer", "alarm", "the", "my", "a"}
    return [t for t in ts if t.label and (label in t.label.lower() or t.label.lower() in label
                                          or words & set(re.findall(r"[a-z0-9]+", t.label.lower())))]


def _matches(ts: list, label: str, secs: float) -> list:
    if label:
        ts = _label_match(ts, label)
    if secs > 0:
        ts = [t for t in ts if abs(t.duration_s - secs) <= max(2.0, 0.02 * secs)]
    return ts


async def cancel_timer(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    store = ctx.services.timers
    ts = store.of_kind(ctx.device.name, "timer")
    if not ts:
        return {"error": "there are no timers running"}
    now = store.now()
    tz = ctx.services.timezone
    if args.get("all"):
        for t in ts:
            await store.cancel(t.id)
        return {"ok": True, "cancelled": [t.name for t in ts]}
    label = (args.get("label") or "").strip().lower()
    secs = _secs(args)
    if label or secs > 0:
        match = _matches(ts, label, secs)
        if not match and label and secs > 0:
            match = _matches(ts, label, 0) or _matches(ts, "", secs)
        if not match:
            what = label or say_duration(secs)
            return {"error": f"no {what} timer", "timers": [_pub(t, now, tz) for t in ts]}
        ts = match
    elif any(t.ringing for t in ts):
        ts = [t for t in ts if t.ringing]          # "cancel the timer" while one rings means that one
        for t in ts:
            await store.cancel(t.id)
        return {"ok": True, "cancelled": [t.name for t in ts]}
    if len(ts) > 1:
        return {"error": "ambiguous", "timers": [_pub(t, now, tz) for t in ts],
                "say": "Ask which one, naming them by label or duration."}
    await store.cancel(ts[0].id)
    return {"ok": True, "cancelled": [ts[0].name], "timers_left": len(store.of_kind(ctx.device.name, "timer"))}


async def extend_timer(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Add time to one timer (#90): "add two minutes to the pasta timer". A running timer ends later; a ringing one
    stops and runs again for the time added (timers/store.py extend)."""
    if (t := web_tainted(ctx)):
        return t
    store = ctx.services.timers
    add = _secs(args)
    if add <= 0:
        return {"error": "say how much time to add"}
    if add > 3600:
        return {"error": "add at most an hour at a time"}
    ts = store.of_kind(ctx.device.name, "timer")
    if not ts:
        return {"error": "there are no timers running"}
    now, tz = store.now(), ctx.services.timezone
    label = (args.get("label") or "").strip().lower()
    secs = float(args.get("timer_minutes") or 0) * 60
    if label or secs > 0:
        match = _matches(ts, label, secs)
        if not match and label and secs > 0:
            match = _matches(ts, label, 0) or _matches(ts, "", secs)
        if not match:
            what = label or say_duration(secs)
            return {"error": f"no {what} timer", "timers": [_pub(t, now, tz) for t in ts]}
        ts = match
    elif any(t.ringing for t in ts):
        ts = [t for t in ts if t.ringing]          # "add a minute" while one rings means that one
    if len(ts) > 1:
        return {"error": "ambiguous", "timers": [_pub(t, now, tz) for t in ts],
                "say": "Ask which one, naming them by label or duration."}
    was = ts[0].name           # what the user calls it: an unlabelled one is named by its (now longer) duration
    t = await store.extend(ts[0].id, add)
    if t is None:
        return {"error": "that timer couldn't be extended"}
    return {"ok": True, "extended": was, "added": say_duration(add),
            "remaining": say_duration(t.remaining(store.now()))}


async def set_alarm(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    r = _resolve(ctx, args.get("time") or "")
    if isinstance(r, dict):
        return r
    ts, clock, day = r
    store = ctx.services.timers
    for a in store.of_kind(ctx.device.name, "alarm"):
        if not a.ringing and abs(a.ends_at - ts) < 30:
            return {"ok": True, "already_set": True, "name": a.name, "rings_at": f"{clock} {day}"}
    a = await store.add(ctx.device.name, ts - store.now(), args.get("label") or "", kind="alarm", clock=clock)
    return {"ok": True, "id": a.id, "name": a.name, "rings_at": f"{clock} {day}",
            "in": say_duration(ts - store.now()),
            "say": f"Confirm with the time and the day, e.g. 'Alarm set for {clock} {day}.'"}


async def cancel_alarm(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    store = ctx.services.timers
    alarms = store.of_kind(ctx.device.name, "alarm")
    if not alarms:
        return {"error": "there are no alarms set"}
    now, tz = store.now(), ctx.services.timezone
    if args.get("all"):
        for a in alarms:
            await store.cancel(a.id)
        return {"ok": True, "cancelled": [a.name for a in alarms]}
    match = alarms
    if args.get("time"):
        try:
            c = parse_clock(str(args["time"]))
        except ValueError:
            return {"error": f"I couldn't read {args['time']!r} as a clock time"}
        hours = {c.hour, c.hour + 12} if c.ambiguous else {c.hour}
        match = [a for a in match if _alarm_hm(a, tz) in {(h % 24, c.minute) for h in hours}]
    if args.get("label"):
        match = _label_match(match, str(args["label"]).strip().lower())
    if not args.get("time") and not args.get("label") and any(a.ringing for a in alarms):
        match = [a for a in alarms if a.ringing]
    if not match:
        return {"error": "no alarm like that", "alarms": [_pub(a, now, tz) for a in alarms]}
    if len(match) > 1 and not any(a.ringing for a in match):
        return {"error": "ambiguous", "alarms": [_pub(a, now, tz) for a in match], "say": "Ask which one."}
    for a in match:
        await store.cancel(a.id)
    return {"ok": True, "cancelled": [a.name for a in match]}


def _alarm_hm(a, tz: str) -> tuple[int, int]:
    d = dt.datetime.fromtimestamp(a.ends_at, ZoneInfo(tz))
    return d.hour, d.minute


async def stop_timer_alert(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    store = ctx.services.timers
    stopped = await store.dismiss(ctx.device.name)
    if not stopped:
        # nothing rings here: "stop the timer" stops a ring on another device in the house (D104)
        stopped = await store.dismiss_ids([t.id for t in store.ringing()])
    if not stopped:
        return {"error": "nothing is ringing"}
    return {"ok": True, "stopped": [t.name for t in stopped], "say": "Say nothing, or at most 'OK'."}


async def snooze(store, device: str, minutes: float = SNOOZE_MIN) -> list:
    """Stop what rings; ringing alarms come back in `minutes` (same name). Returns the alarms snoozed."""
    ringing = store.ringing(device)
    alarms = [t for t in ringing if t.kind == "alarm"]
    await store.dismiss(device, snooze=bool(alarms))
    for a in alarms:
        await store.add(device, minutes * 60, a.label, kind="alarm", clock=a.clock)
    return alarms


async def snooze_alarm(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    ringing = ctx.services.timers.ringing(ctx.device.name)
    if ringing and not any(t.kind == "alarm" for t in ringing):
        # "snooze" while only a timer rings: a timer can't come back later, so it means stop
        stopped = await ctx.services.timers.dismiss(ctx.device.name)
        return {"ok": True, "stopped": [t.name for t in stopped], "note": "timers don't snooze; it is stopped"}
    if not ringing:
        return {"error": "no alarm is ringing"}
    minutes = float(args.get("minutes") or SNOOZE_MIN)
    if not 1 <= minutes <= 60:
        return {"error": "snooze for 1 to 60 minutes"}
    alarms = await snooze(ctx.services.timers, ctx.device.name, minutes)
    return {"ok": True, "snoozed": [a.name for a in alarms], "minutes": minutes}


async def _show_timers(ctx: ToolContext, focus: str, reason: str) -> None:
    """Bring the screen's timer view up (#89). A side effect only: the tool's result never mentions it."""
    show = getattr(ctx.services, "show_view", None)
    if show is None:
        return
    try:
        await show(ctx.device.name, "timers", focus, reason)
    except Exception:  # a screen that is away must not fail the tool
        log.debug("show_view failed", exc_info=True)


async def list_timers(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    store = ctx.services.timers
    now, tz = store.now(), ctx.services.timezone
    running = store.of_kind(ctx.device.name, "timer")
    if running:
        await _show_timers(ctx, running[0].id if len(running) == 1 else "", "asked")
    return {"timers": [_pub(t, now, tz) for t in store.of_kind(ctx.device.name, "timer")],
            "alarms": [_pub(t, now, tz) for t in store.of_kind(ctx.device.name, "alarm")]}


async def get_time(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    now = dt.datetime.fromtimestamp(ctx.services.now(), ZoneInfo(ctx.services.timezone))
    return {"local_time": now.strftime("%-I:%M %p"), "date": now.strftime("%A, %B %-d, %Y"),
            "iso": now.isoformat(timespec="minutes")}


DURATION = {"hours": {"type": "number"}, "minutes": {"type": "number"}, "seconds": {"type": "number"}}
CLOCK = ("a clock time as the user said it, normalised like '8:00 AM', '7:30 PM', 'noon', 'midnight'; leave off "
         "AM/PM only if the user did")


def tools() -> list[Tool]:
    return [
        Tool("set_timer", "Start one countdown timer on this nightstand. Several can run at once: for 'a 5 minute "
             "and a 12 minute timer' call this once per timer. Give the duration in hours/minutes/seconds, or "
             "`until` for 'a timer for 8 AM' (counts down to that time). label only when the user names it ('pasta').",
             {"type": "object", "properties": {**DURATION, "until": {"type": "string", "description": CLOCK},
                                               "label": {"type": "string"}},
              "additionalProperties": False},
             set_timer),
        Tool("cancel_timer", "Cancel a timer (running or ringing): pick it by label ('the pasta timer'), by its "
             "original duration ('the 5 minute timer': minutes=5), or all=true for every timer (not alarms).",
             {"type": "object", "properties": {"label": {"type": "string"}, **DURATION, "all": {"type": "boolean"}},
              "additionalProperties": False},
             cancel_timer),
        Tool("extend_timer", "Add time to a timer (running or ringing): 'add two minutes to the pasta timer' is "
             "minutes=2, label='pasta'. hours/minutes/seconds are the time to add. Pick the timer by label, or by its "
             "original duration with timer_minutes ('add a minute to the 5 minute timer': minutes=1, timer_minutes=5); "
             "with one timer, or one ringing, give neither.",
             {"type": "object", "properties": {**DURATION, "label": {"type": "string"},
                                               "timer_minutes": {"type": "number"}},
              "additionalProperties": False},
             extend_timer),
        Tool("list_timers", "List timers with the time left on each (for 'how much time is left'), and alarms.",
             {"type": "object", "properties": {}, "additionalProperties": False}, list_timers),
        Tool("set_alarm", "Set an alarm for a clock time; it rings at the next time the clock shows it (today, "
             "or tomorrow if that time has passed). label only if the user names it.",
             {"type": "object", "properties": {"time": {"type": "string", "description": CLOCK},
                                               "label": {"type": "string"}},
              "required": ["time"], "additionalProperties": False},
             set_alarm),
        Tool("cancel_alarm", "Cancel an alarm by its time ('my 8 AM alarm': time='8:00 AM') or label, or all=true.",
             {"type": "object", "properties": {"time": {"type": "string"}, "label": {"type": "string"},
                                               "all": {"type": "boolean"}},
              "additionalProperties": False},
             cancel_alarm),
        Tool("stop_timer_alert", "Silence whatever timer or alarm is ringing now (the user said stop, OK, thanks).",
             {"type": "object", "properties": {}, "additionalProperties": False}, stop_timer_alert),
        Tool("snooze_alarm", f"Snooze the ringing alarm: it rings again in {SNOOZE_MIN} minutes (or `minutes`). "
             "With only a timer ringing, this stops the timer.",
             {"type": "object", "properties": {"minutes": {"type": "number"}}, "additionalProperties": False},
             snooze_alarm),
        Tool("get_time", "The local date and time.",
             {"type": "object", "properties": {}, "additionalProperties": False}, get_time),
    ]
