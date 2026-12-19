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


class STT(Protocol):
    name: str

    async def transcribe(self, audio: AsyncIterator[bytes], on_partial: OnPartial) -> Transcript:
        """Consume 16 kHz PCM frames until the speaker is done; return the final text."""


class TTS(Protocol):
    name: str

    def synthesize(self, text: str) -> AsyncIterator[bytes]:
        """16 kHz mono PCM chunks for one piece of text."""
