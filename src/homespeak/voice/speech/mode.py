# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Local speech only (D155): test traffic is heard by Parakeet and spoken by Supertonic, never by ElevenLabs.

What asks for it:
- a typed command with `"local_speech": true` (POST /api/devices/<id>/say), a web chat message, recording, stream or
  Speak with the same flag;
- a device in test mode (POST /api/devices/<id>/test-mode, up to TEST_MODE_MAX_MIN minutes, then it ends by
  itself): every turn on it, spoken or typed, and every announcement it plays;
- HOMESPEAK_LOCAL_SPEECH=1 in a test process's environment (voice-eval, a laptop client, pytest), never on the
  live server.

It is a context variable: set where a turn starts, it holds for everything that turn does, in every task the turn
starts (asyncio copies the context into each new task). The speech fallbacks (speech/fallback.py,
speech/tts_fallback.py) then go straight to the local engine, with the reason in the turn log's meter, so the turn
counts as no ElevenLabs spend. ElevenLabs' own STT and TTS refuse to run under it (LocalOnly), so a voice without
the local engine behind it fails rather than spend: "never ElevenLabs" holds even where the model is missing.
"""
from __future__ import annotations

import asyncio
import contextvars
import os
from contextlib import contextmanager
from typing import Any, Coroutine, Iterator

TEST_MODE_MAX_MIN = 120          # a device's test mode is at most 2 hours, then ends by itself
ENV = "HOMESPEAK_LOCAL_SPEECH"

_LOCAL: contextvars.ContextVar[str] = contextvars.ContextVar("homespeak_local_speech", default="")


class LocalOnly(RuntimeError):
    """A paid speech service was asked for while local speech only was on."""


def from_env() -> str:
    """"the environment" when HOMESPEAK_LOCAL_SPEECH is on in this process, else ""."""
    return "the environment" if os.environ.get(ENV, "").strip().lower() in ("1", "true", "yes", "on") else ""


def local_only() -> str:
    """Why this turn's speech must stay local ("" when it needn't): the flag, a device's test mode, or the
    environment."""
    return _LOCAL.get() or from_env()


def refuse(service: str) -> None:
    """Raise LocalOnly if local speech only is on: called by ElevenLabs' STT and TTS before they connect."""
    why = local_only()
    if why:
        raise LocalOnly(f"local speech only ({why}): {service} not used")


@contextmanager
def local_speech(why: str) -> Iterator[None]:
    """Exactly `why` within the block, and in the tasks started in it: an empty `why` clears a flag inherited from
    the task that started this one (a flagged turn's end starting another device's alert must not pass it on)."""
    token = _LOCAL.set(why)
    try:
        yield
    finally:
        _LOCAL.reset(token)


def task(coro: Coroutine[Any, Any, Any], why: str = "") -> asyncio.Task:
    """asyncio.create_task, with exactly `why` in the new task: local speech only when given, and cleared when not
    (a turn is its own: it never inherits the flag of the task that happened to start it)."""
    ctx = contextvars.copy_context()
    ctx.run(_LOCAL.set, why)
    return asyncio.create_task(coro, context=ctx)
