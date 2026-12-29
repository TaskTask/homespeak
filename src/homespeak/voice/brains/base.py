# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The Brain interface: every brain (chain, realtime) looks the same to the rest of the server."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Protocol

from ..tools.base import READ_ONLY_TOOLS, Conversation, DeviceContext, ToolCallRecord, ToolContext, ToolSet

log = logging.getLogger(__name__)

EVENT_KINDS = {"heard_partial", "heard_final", "end_of_speech", "tool_call", "tool_result", "tool_wait", "reply_text",
               "reply_audio", "reply_done", "error", "llm_request", "llm_response"}

# A tool round still running after this long gets one cue that something is happening (#59): a spoken filler on
# the chain brain, a soft earcon on the realtime one, a line and the earcon on the web page. Once per exchange.
SLOW_TOOL_S = 1.0
# A reply with nothing on its way this long after the end of speech gets the same one cue (#31, D115): a recipe the
# model writes out for show_recipe, a slow model. Its audio starts by about the 2.5 s reply budget; a reply whose
# first words come sooner never hears it. Shares the once per exchange with the slow-tool cue (Turn.waited).
WORKING_CUE_S = 2.0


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
    waited: bool = False                             # the slow-tool cue was given this exchange (#59)
    # The night's "working on it" cue, set by the hub (#31, D115): a filler plays this instead of speech (b"": the
    # wake sound is 0 now, so nothing plays). None by day: the chain speaks FILLER, the realtime brain its earcon.
    cue_pcm: bytes | None = None
    # What was heard without a leading wake word (#82; devices/wakewords.py). A brain with its own STT applies it;
    # heard as only the wake word, it listens once more on the same audio.
    clean_text: Callable[[str], str] | None = None
    # The first exchange of a wake with a pre-roll: its audio starts at the wake word's end, so a commit inside the
    # wake's own time is the wake word whatever it was heard as (chain.WAKE_TAIL_S).
    wake_lead: bool = False
    # Someone started this exchange on purpose (a wake's or a tap's first exchange, a press of the web page's mic),
    # not a follow-up window or an alert's open mic: only then does a message the STT was unsure of come with a
    # note asking the model to check (chain.hearing_note), so room noise in an open mic is never answered.
    woken: bool = False
    # Words this exchange's speech to text should catch, before its configured keyterms: an alert turn's timer
    # words while a timer rings ("add a minute" was heard as "Add a mint." over the ring, Dec 28 2026)
    keyterms: list[str] = field(default_factory=list)

    @property
    def conversation(self) -> Conversation:
        return self.tool_ctx.conversation


class Brain(Protocol):
    name: str
    kind: str

    async def run_turn(self, turn: Turn) -> list[dict[str, Any]]:
        """Run one exchange; return the neutral messages it added (for follow-up history)."""


class WorkingCue:
    """The "working on it" watchdog (#31): started at the end of speech (or when a text turn starts), it gives the
    exchange's one cue if nothing is said by WORKING_CUE_S later, unless the slow-tool cue came first. said() as
    soon as the reply's first words are on their way; stop() when the exchange ends. The cue (on_cue) goes first
    and tool_wait after, so a filler is queued before any words that come while the event is handled."""

    def __init__(self, turn: Turn, on_cue: Callable[[], Awaitable[None]]):
        self.turn = turn
        self.on_cue = on_cue
        self._said = asyncio.Event()
        self._task: asyncio.Task | None = None

    def start(self, t0: float | None = None) -> None:
        if self._task is None and not self._said.is_set():
            self._task = asyncio.create_task(self._run(time.monotonic() if t0 is None else t0))

    def said(self) -> None:
        self._said.set()

    @property
    def is_said(self) -> bool:
        """The reply's words are on their way (or the exchange ended): a cue not yet played must not play now."""
        return self._said.is_set()

    async def stop(self) -> None:
        """Call it off and collect the task: one still waiting is cancelled, and one whose cue failed (a closed
        link) is logged here rather than lost as an unretrieved task exception. It never raises, since it runs in the
        brains' cleanup; the turn's own next send meets the same failure."""
        self._said.set()
        if self._task is None:
            return
        if not self._task.done():
            self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001
            log.warning("the working cue failed: %s", e)

    async def _run(self, t0: float) -> None:
        try:
            await asyncio.wait_for(self._said.wait(), max(0.0, t0 + WORKING_CUE_S - time.monotonic()))
            return
        except asyncio.TimeoutError:
            pass
        t = self.turn
        if self._said.is_set() or t.waited or t.cancelled.is_set():
            return
        t.waited = True
        await self.on_cue()
        await t.emit(TurnEvent("tool_wait", {"names": [], "working": True}))


def call_batches(calls: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """One round's tool calls in the order asked, grouped so that a run of read-only tools is one batch (run at
    once) and every other call is a batch of its own (run alone, after what came before it)."""
    out: list[list[dict[str, Any]]] = []
    for c in calls:
        if c["name"] in READ_ONLY_TOOLS and out and out[-1][-1]["name"] in READ_ONLY_TOOLS:
            out[-1].append(c)
        else:
            out.append([c])
    return out


def quiet_round(results: list[Any]) -> bool:
    """Every tool of the round says it is the answer itself (`quiet`: play_sound started the sound, #143): the
    exchange ends there, with no further model response and nothing more said, and the hub opens no follow-up
    window."""
    return bool(results) and all(isinstance(r, dict) and r.get("quiet") is True and not r.get("error")
                                 for r in results)


async def run_tool_calls(turn: Turn, calls: list[dict[str, Any]], allowed: set[str] | None,
                         on_slow: Callable[[], Awaitable[None]] | None = None,
                         ) -> list[tuple[dict[str, Any], ToolCallRecord]]:
    """Run one round's tool calls (#57): read-only runs at once, the rest one at a time in order, each through the
    tool set (so the allowed list, safe mode and confirmations apply to every call). Results come back in the
    order asked, whatever finished first, so the history and what the model sees are the same as run in turn.
    Stops before the next batch once the turn is cancelled. A batch still running after SLOW_TOOL_S emits
    tool_wait and calls on_slow, once per exchange (#59); the tools are never held up for it."""
    done: list[tuple[dict[str, Any], ToolCallRecord]] = []
    for batch in call_batches(calls):
        if turn.cancelled.is_set():
            break
        for c in batch:
            await turn.emit(TurnEvent("tool_call", {"id": c["id"], "name": c["name"], "args": c["args"]}))
        task = asyncio.ensure_future(asyncio.gather(*(turn.tools.call(c["name"], c["args"], turn.tool_ctx,
                                                                      allowed=allowed) for c in batch)))
        if not turn.waited:
            done_in_time, _ = await asyncio.wait({task}, timeout=SLOW_TOOL_S)
            # turn.waited again: the working watchdog (#31) may have given the cue while this waited
            if not done_in_time and not turn.waited and not turn.cancelled.is_set():
                turn.waited = True
                await turn.emit(TurnEvent("tool_wait", {"names": [c["name"] for c in batch]}))
                if on_slow is not None:
                    try:
                        await on_slow()
                    except Exception:  # noqa: BLE001 - a cue that fails must not lose the tools' results
                        pass
        recs = await task
        for c, rec in zip(batch, recs):
            data = {"id": c["id"], "name": c["name"], "result": rec.result, "ms": rec.ms}
            if rec.usage:
                data["usage"] = rec.usage
            await turn.emit(TurnEvent("tool_result", data))
            done.append((c, rec))
    return done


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


# An audio tag ([laughs], [whispers], [strong French accent]): a short bracketed run of words (D96).
_TAG = re.compile(r"\[[A-Za-z][A-Za-z' -]{0,31}\][ \t]*")
_TAG_START = re.compile(r"\[(?:[A-Za-z][A-Za-z' -]{0,31})?")


def strip_tags(text: str) -> str:
    """Text with its audio tags taken out (for the screen, history and transcripts, and any voice that would say
    them aloud)."""
    return re.sub(r"[ \t]{2,}", " ", _TAG.sub("", text)).strip() if "[" in text else text


class TagStrip:
    """Streamed reply text with audio tags taken out, for what is shown. Text is held only from a "[" until it is
    a whole tag (dropped) or can't be one (passed on)."""

    def __init__(self) -> None:
        self.buf = ""
        self.spaced = True                  # what was shown so far ends in a space (or nothing was): a space
        self.dropped = False                # right after a dropped tag isn't shown again

    def feed(self, text: str) -> str:
        self.buf += text
        out = ""
        while self.buf:
            if self.dropped:
                if self.spaced:
                    self.buf = self.buf.lstrip(" ")
                    if not self.buf:
                        break
                self.dropped = False
            i = self.buf.find("[")
            if i < 0:
                out, self.buf = out + self.buf, ""
                break
            out, rest = out + self.buf[:i], self.buf[i:]
            if out:
                self.spaced = out.endswith(" ")
            m = _TAG.match(rest)
            if m:
                self.buf, self.dropped = rest[m.end():], True
                continue
            if _TAG_START.fullmatch(rest):
                self.buf = rest                 # could still be a tag: wait for more
                break
            out, self.buf = out + rest[0], rest[1:]
        if out:
            self.spaced = out.endswith(" ")
        return out

    def flush(self) -> str:
        out, self.buf = self.buf, ""
        return out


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
