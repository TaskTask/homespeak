# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""STT and TTS adapters for the chain brain."""
from __future__ import annotations

from dataclasses import dataclass
from typing import AsyncIterator, Awaitable, Callable, Protocol

OnPartial = Callable[[str], Awaitable[None]]


@dataclass
class Transcript:
    text: str
    end_of_speech: float | None = None      # monotonic time the speech ended (VAD), if known
    words_end_s: float | None = None        # where the last word ended in the audio sent (s), from the STT's own
                                            # word timings, if it gives them (Scribe realtime does)


class STT(Protocol):
    name: str

    async def transcribe(self, audio: AsyncIterator[bytes], on_partial: OnPartial) -> Transcript:
        """Consume 16 kHz PCM frames until the speaker is done; return the final text."""


class TTS(Protocol):
    name: str

    def synthesize(self, text: str) -> AsyncIterator[bytes]:
        """16 kHz mono PCM chunks for one piece of text."""


def billed_name(tts: object, language: str | None = None) -> str:
    """The model a request to `tts` goes to, as the cost's price list names it (turnlog/cost.py)."""
    billed = getattr(tts, "billed_model", None)
    return str((billed(language) if callable(billed) else getattr(tts, "name", "")) or "")


def tts_usage(tts: object, text: str, language: str | None = None, used: str | None = None) -> dict:
    """What one request to `tts` is billed on, for the turn's cost (turnlog/cost.py): the model it goes to (a line
    in another language may go to another one; `used`: the one it went to, when the voice said, e.g. a Fish voice
    that fell back) and its characters (previous_text and next_text aren't billed)."""
    return {"model": used or billed_name(tts, language), "chars": len(text or "")}
