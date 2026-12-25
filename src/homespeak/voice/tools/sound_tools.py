# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""play_sound, stop_sound, set_sound_volume, set_sleep_timer."""
from __future__ import annotations

import datetime as dt
from typing import Any
from zoneinfo import ZoneInfo

from ..sounds.controller import MAX_SLEEP_MIN, SoundError
from .base import Tool, ToolContext, web_tainted


def _until(ctx: ToolContext, minutes: float) -> str:
    """The clock time a sleep timer ends: '11:15 PM'."""
    t = dt.datetime.fromtimestamp(ctx.services.now() + minutes * 60, ZoneInfo(ctx.services.timezone))
    return t.strftime("%-I:%M %p")


async def play_sound(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    minutes = args.get("minutes")
    if minutes is not None and not 0 < float(minutes) <= MAX_SLEEP_MIN:
        return {"error": f"A sleep timer can be 1 minute to {MAX_SLEEP_MIN // 60} hours."}
    try:
        r = await ctx.services.sounds.play(ctx.device.name, args.get("sound"), minutes, args.get("volume"))
    except SoundError as e:
        return {"error": str(e)}
    if minutes:
        r["fades_out_at"] = _until(ctx, float(minutes))
    # the sound starting is the answer: nothing is said and the turn ends, with no follow-up window (#143)
    r["quiet"] = True
    return r


async def set_sleep_timer(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    minutes = None if args.get("off") else float(args.get("minutes") or 0) + 60 * float(args.get("hours") or 0)
    if minutes is not None and minutes <= 0:
        return {"error": "give minutes or hours, or off=true to play all night"}
    try:
        r = await ctx.services.sounds.sleep_timer(ctx.device.name, minutes)
    except SoundError as e:
        if "No sleep sound" in str(e):
            return {"error": str(e), "say": "Say no sound is playing. To start one with a timer, use play_sound "
                                            "with minutes (only if they asked to play one)."}
        return {"error": str(e)}
    if minutes:
        r["fades_out_at"] = _until(ctx, minutes)
    return r


async def stop_sound(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    try:
        return await ctx.services.sounds.stop(ctx.device.name)
    except SoundError as e:
        return {"error": str(e)}


async def set_sound_volume(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    m = getattr(ctx.services, "media", None)
    name = ctx.device.name
    if m is not None and m.has_media(name) and m.dev(name).active and not ctx.services.sounds.dev(name).playing:
        # "volume 3" with music on here and no sleep sound: the music's (whichever is playing)
        level = args.get("level")
        if level is not None:
            r = await m.control(name, "volume", float(level))
        else:
            r = await m.step(name, int(args.get("change") or 0))     # never down to 0, and says so at either end
        return {**r, "what": "music"}
    try:
        return await ctx.services.sounds.volume(ctx.device.name, args.get("level"), args.get("change"))
    except SoundError as e:
        return {"error": str(e)}


def tools(catalog) -> list[Tool]:
    ids = list(catalog.sounds)
    desc = "; ".join(f"{s.id} = {', '.join(repr(n) for n in s.names)}" for s in catalog.sounds.values())
    return [
        Tool("play_sound",
             "Play a sleep sound on this nightstand's speaker, all night unless minutes is given. Omit sound for "
             f"'sleep sounds' or an unspecified noise (plays the last one used). Pick the sound whose spoken names "
             f"include what the user said; these are the household's own words (e.g. 'white noise' may mean a "
             f"recording, not a noise colour): {desc}. "
             "Volume is 0-10 (max 8).",
             {"type": "object", "properties": {
                 "sound": {"type": "string", "enum": ids},
                 "minutes": {"type": "number", "description": "sleep timer; omit for all night"},
                 "volume": {"type": "integer", "minimum": 0, "maximum": 10}},
              "additionalProperties": False},
             play_sound),
        Tool("stop_sound", "Stop the sleep sound that is playing.",
             {"type": "object", "properties": {}, "additionalProperties": False}, stop_sound),
        Tool("set_sound_volume", "Set the sleep sound's volume: level 0-10, or change by a step (+1 louder, -1 "
             "quieter; 'a lot' = 2 or 3).",
             {"type": "object", "properties": {"level": {"type": "integer", "minimum": 0, "maximum": 10},
                                               "change": {"type": "integer"}}, "additionalProperties": False},
             set_sound_volume),
        Tool("set_sleep_timer", "Stop the sleep sound that is already playing after a while, fading it out: 'stop "
             "the rain in 30 minutes', 'turn it off in an hour'. Changes an existing sleep timer too; off=true "
             "clears it ('keep it on all night'). Doesn't restart the sound. To start a sound with a timer, use "
             "play_sound with minutes instead.",
             {"type": "object", "properties": {"minutes": {"type": "number"}, "hours": {"type": "number"},
                                               "off": {"type": "boolean"}}, "additionalProperties": False},
             set_sleep_timer),
    ]
