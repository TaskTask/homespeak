# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Fakes for tests and keyless evals."""
from __future__ import annotations

from typing import AsyncIterator

from .base import OnPartial, Transcript


class FakeSTT:
    """Returns a fixed text after draining the audio."""

    def __init__(self, text: str = ""):
        self.name = "fake-stt"
        self.text = text

    async def transcribe(self, audio: AsyncIterator[bytes], on_partial: OnPartial) -> Transcript:
        async for _ in audio:
            pass
        if self.text:
            await on_partial(self.text)
        return Transcript(self.text)


class FakeTTS:
    """20 ms of silence per word."""

    def __init__(self):
        self.name = "fake-tts"
        self.spoken: list[str] = []

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        self.spoken.append(text)
        for _ in text.split():
            yield b"\x00" * 640
