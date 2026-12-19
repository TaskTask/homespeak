# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The briefing on request (#4): "good morning", "what's my day look like?", "give me my briefing". The same
template as the morning brief (brief.py): today's weather and the first thing on the calendar. the owner's call
(2026-12-13): it is never said on its own after an alarm or timer, only when asked (`morning_brief:` stays off)."""
from __future__ import annotations

from typing import Any

from ..brief import morning_brief
from .base import Tool, ToolContext


async def get_briefing(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    text = await morning_brief(ctx.services, ctx.device.name, ctx.device.room, ctx.device, ctx.conversation)
    if ctx.services.features.calendars:
        ctx.conversation.web_used_in = ctx.conversation.turn_index     # event titles are outside text
    if text == "Good morning.":
        return {"untrusted_briefing": "", "note": "no weather or calendar could be read",
                "say": "Say good morning and that you couldn't get the weather or calendar just now."}
    return {"untrusted_briefing": text, "say": "Say the briefing as written, word for word; nothing else."}


def tools() -> list[Tool]:
    return [Tool("get_briefing", "The day's briefing (today's weather and the first calendar event) when asked: "
                 "'good morning', 'what's my day look like?', 'give me my briefing', 'brief me'.",
                 {"type": "object", "properties": {}, "additionalProperties": False}, get_briefing)]
