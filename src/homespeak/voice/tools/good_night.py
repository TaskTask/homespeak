# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""good_night (#5): the bedtime routine from voice.yaml's good_night: (lights off, shades down, the usual sleep
sound, and optionally lock up). Each device step is an ha_control call, so it gets exactly the checks a spoken
request would: safe mode, read-only, confirmation, and no changes in the same exchange as a web search. The routine
can only turn off, close and lock (config.parse_good_night)."""
from __future__ import annotations

import re
from typing import Any

from ..sounds.controller import SoundError
from .base import Tool, ToolContext, web_tainted
from .ha_tools import ha_control

ACTION = {"turn_off": "turn_off", "close": "close", "lock": "lock"}
# "What time is it, and good night" asks a question and says good night: that's not the routine
QUESTION = re.compile(r"\b(what|what's|whats|when|where|who|why|how|which)\b", re.I)


async def good_night(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    if QUESTION.search(ctx.conversation.user_text or ""):
        return {"error": "not_the_routine", "say": "They asked a question and said good night: answer the question "
                                                   "and say good night. Nothing in the house was changed."}
    gn = ctx.services.features.good_night
    if not gn:
        return {"error": "No good night routine is set up."}
    done: list[str] = []
    problems: list[str] = []
    for step, action in ACTION.items():
        for target in gn.get(step) or []:
            r = await ha_control({"target": target, "action": action}, ctx)
            if r.get("ok"):
                done += [f"{action.replace('_', ' ')} {n}" for n in r.get("done", [])]
            elif r.get("needs_confirmation"):
                ctx.conversation.pending_confirm = None       # a routine doesn't ask; that step is left out
                problems.append(f"{target}: needs a yes, so it was left alone (ask for it on its own)")
            else:
                problems.append(f"{target}: {r.get('error')}")
    m = getattr(ctx.services, "media", None)
    if m is not None and m.has_media(ctx.device.name) and m.dev(ctx.device.name).active:
        # the music on the device it is said to stops (D120); a sleep sound would stop it anyway
        r = await m.stop(ctx.device.name)
        if r.get("ok"):
            done.append("stop the music")
        else:
            problems.append(f"music: {r.get('error')}")
    sound = gn.get("sound")
    if sound:
        d = ctx.services.sounds.dev(ctx.device.name)
        if d.playing:
            done.append(f"sleep sound already playing ({d.sound})")
        else:
            try:
                r = await ctx.services.sounds.play(ctx.device.name, None if sound == "usual" else sound)
                done.append(f"play {r['sound']}")
            except SoundError as e:
                problems.append(f"sleep sound: {e}")
    out: dict[str, Any] = {"ok": bool(done) or not problems, "done": done}
    if problems:
        out["problems"] = problems
        out["say"] = "Say good night, and in a few words what didn't work."
    else:
        out["say"] = "Say only 'Good night.'"
    return out


def tools() -> list[Tool]:
    return [Tool("good_night", "The household's good night routine: lights off, shades down, the usual sleep sound "
                 "(and whatever else the house set up). For 'good night', 'night night', 'we're going to bed', "
                 "'bedtime'. Takes no arguments.",
                 {"type": "object", "properties": {}, "additionalProperties": False}, good_night)]
