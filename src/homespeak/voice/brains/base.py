# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The Brain interface: every brain (chain, realtime) looks the same to the rest of the server."""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Protocol

from ..tools.base import Conversation, DeviceContext, ToolContext, ToolSet

EVENT_KINDS = {"heard_partial", "heard_final", "end_of_speech", "tool_call", "tool_result", "reply_text",
               "reply_audio", "reply_done", "error", "llm_request", "llm_response"}


@dataclass
class TurnEvent:
    kind: str
    data: dict[str, Any] = field(default_factory=dict)
    audio: bytes = b""
    t: float = field(default_factory=time.monotonic)


@dataclass
class Turn:
    id: str
    device: DeviceContext
    tools: ToolSet
    tool_ctx: ToolContext
    emit: Callable[[TurnEvent], Awaitable[None]]
    audio_in: AsyncIterator[bytes] | None = None     # 16 kHz mono PCM frames, starting with the pre-roll
    text: str | None = None                          # text-only turn (evals): skips STT
    history: list[dict[str, Any]] = field(default_factory=list)   # neutral LLM messages from earlier exchanges
    context: str = ""                                # "Now:" facts for this turn (time, room, what's playing)
    system_prompt: str | None = None                 # optional per-turn override (e.g. matched speaker name)
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    speak: bool = True                               # False: skip TTS (text-only evals)

    @property
    def conversation(self) -> Conversation:
        return self.tool_ctx.conversation


class Brain(Protocol):
    name: str
    kind: str

    async def run_turn(self, turn: Turn) -> list[dict[str, Any]]:
        """Run one exchange; return the neutral messages it added (for follow-up history)."""


_LEAD = re.compile(r"^\s*(?:answer|reply|response)\s*:\s*", re.I)
_LEAD_WORDS = ("answer:", "reply:", "response:")


class LeadStrip:
    """Drops a leading "Answer:" (or "Reply:", "Response:") a model sometimes starts a spoken reply with (#30: it
    was read aloud). Streamed text is held only while it could still be such a label, so speech isn't delayed."""

    def __init__(self) -> None:
        self.buf = ""
        self.done = False

    def feed(self, text: str) -> str:
        if self.done:
            return text
        self.buf += text
        m = _LEAD.match(self.buf)
        if m:
            if m.end() < len(self.buf):
                self.done = True
                return self.buf[m.end():]
            return ""                       # the label so far: wait for what follows it
        low = re.sub(r"\s+", "", self.buf).lower()
        if not low or any(w.startswith(low) for w in _LEAD_WORDS):
            return ""
        self.done = True
        return self.buf

    def flush(self) -> str:
        if self.done:
            return ""
        self.done = True
        return _LEAD.sub("", self.buf, count=1)


def split_sentences(buf: str) -> tuple[list[str], str]:
    """Pull complete sentences off the front of streamed text; return (sentences, rest)."""
    out = []
    start = 0
    i = 0
    while i < len(buf):
        ch = buf[i]
        if ch in ".!?" and (i + 1 < len(buf) and buf[i + 1] in " \n"):
            # don't split "3.5" or "Dr. " style abbreviations of one or two letters
            word = buf[start:i].split()[-1:] or [""]
            if not (len(word[0]) <= 2 and word[0][:1].isupper() and ch == "."):
                s = buf[start:i + 1].strip()
                if s:
                    out.append(s)
                start = i + 1
        i += 1
    return out, buf[start:]
