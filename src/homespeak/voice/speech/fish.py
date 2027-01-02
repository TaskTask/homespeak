"""Fish Audio TTS (#27): Rocky's voice. Streaming raw 16 kHz PCM, the format the devices play.

The request and the loudness handling follow cgro00/desk-robot server/brain/mouth.py (MIT, Copyright (c) 2026
Casey (github.com/cgro00); see NOTICE): one HTTPS POST to /v1/tts with the voice as reference_id, `format: pcm`,
`latency: balanced`, and the `model` header only when a model is named (without it Fish uses its default). Fish's
level wanders from line to line, so the audio goes through a streaming automatic gain control (Leveler) that holds
it near a steady loudness, with each chunk's peak kept under a ceiling.

Without FISH_AUDIO_API_KEY, or when Fish fails before any audio came, the brain's own voice (`fallback`) speaks
instead, so a missing or broken key never leaves the nightstand silent."""
from __future__ import annotations

import logging
import time
from typing import AsyncIterator

import aiohttp
import numpy as np

from ..keys import key
from . import mode
from .base import billed_name

log = logging.getLogger(__name__)

URL = "https://api.fish.audio/v1/tts"
SAMPLE_RATE = 16_000


class Leveler:
    """Streaming automatic gain, after desk-robot's mouth.Leveler (without its speaker-specific EQ and cone
    protection). Each chunk gets a loudness reading; a smoothed estimate follows it up fast and down slowly,
    ignoring gaps. The gain steers toward `level / estimate`, capped at `max_gain`, never lets a chunk's peak past
    `ceiling`, and is ramped across the chunk so nothing clicks. One Leveler per reply, so its sentences match."""

    GATE = 0.004        # RMS below this is a gap, not a quiet word
    ATTACK = 0.5        # per chunk: louder than expected, follow fast
    RELEASE = 0.1       # per chunk: quieter than expected, follow slowly
    SQUEEZE = 0.35      # how far each chunk is pulled toward the running level

    def __init__(self, level: float = 0.12, max_gain: float = 6.0, ceiling: float = 0.8):
        self.level, self.max_gain, self.ceiling = level, max_gain, ceiling
        self.env = 0.0
        self.gain = 1.0

    def process(self, pcm: bytes) -> bytes:
        x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        if not len(x):
            return pcm
        rms = float(np.sqrt(np.mean(x * x)))
        if rms > self.GATE:
            if self.env == 0.0:
                self.env = rms
            else:
                self.env += (self.ATTACK if rms > self.env else self.RELEASE) * (rms - self.env)
            judged = self.env * (rms / self.env) ** self.SQUEEZE
            target = min(self.max_gain, max(0.5, self.level / judged))
        else:
            target = self.gain          # a gap: hold the gain
        peak = float(np.abs(x).max())
        g = np.linspace(self.gain, target, len(x), dtype=np.float32)
        if peak > 0:
            cap = self.ceiling / peak            # a loud chunk comes down at once: a peak never passes the ceiling
            target = min(target, cap)
            g = np.minimum(g, cap)
        self.gain = target
        return (np.clip(x * g, -1.0, 1.0) * 32767).astype(np.int16).tobytes()


class FishTTS:
    """`tts: {vendor: fish, voice: <reference id>, model: <optional>, level: 0.12}`. No model (or "default"): Fish's
    default model, which needs API credit on the account; s2.1-pro-free is free. `level: 0` turns the gain control
    off. Sentences less than REPLY_GAP_S apart share one Leveler (one reply)."""

    REPLY_GAP_S = 2.0
    CHUNK = 3200        # 100 ms of audio

    def __init__(self, voice: str, model: str = "", latency: str = "balanced", temperature: float = 0.4,
                 top_p: float = 0.6, level: float = 0.12, max_gain: float = 6.0, fallback=None):
        self.voice, self.latency = voice, latency
        self.model = "" if model in (None, "", "default") else model     # "default": Fish's own, no model header
        self.temperature, self.top_p = temperature, top_p
        self.level, self.max_gain = level, max_gain
        self.fallback = fallback
        self.name = f"fish/{self.model or 'default'}"
        self._leveler: Leveler | None = None
        self._last = 0.0
        self._warned = False

    def _level(self) -> Leveler | None:
        if not self.level:
            return None
        now = time.monotonic()
        if self._leveler is None or now - self._last > self.REPLY_GAP_S:
            self._leveler = Leveler(self.level, self.max_gain)
        self._last = now
        return self._leveler

    def request(self, text: str) -> tuple[dict, dict]:
        body = {"text": text, "reference_id": self.voice, "format": "pcm", "sample_rate": SAMPLE_RATE,
                "latency": self.latency, "temperature": self.temperature, "top_p": self.top_p}
        headers = {"Authorization": f"Bearer {key('fish')}", "Content-Type": "application/json"}
        if self.model:
            headers["model"] = self.model
        return body, headers

    # synthesize(meter=...) says which voice spoke: this one, or the fallback (the turn's cost, turnlog/cost.py)
    takes_meter = True

    def _fell_back(self, meter: dict | None) -> None:
        if meter is not None:
            meter["model"] = billed_name(self.fallback)

    def _fallback(self, text: str, meter: dict | None) -> AsyncIterator[bytes]:
        """The fallback voice's audio; its meter too where it keeps one (ElevenLabs with the local voice behind it,
        D154, says when the local one spoke)."""
        self._fell_back(meter)
        if meter is not None and getattr(self.fallback, "takes_meter", False):
            return self.fallback.synthesize(text, meter=meter)
        return self.fallback.synthesize(text)

    async def synthesize(self, text: str, meter: dict | None = None) -> AsyncIterator[bytes]:
        if meter is not None:
            meter["model"] = self.name
        if mode.local_only():
            # test traffic (D155): no Fish credit either; its fallback (ElevenLabs with the local voice behind it)
            # goes straight to the local voice
            if self.fallback is None:
                mode.refuse("Fish Audio text to speech")
            async for pcm in self._fallback(text, meter):
                yield pcm
            return
        if not key("fish"):
            if not self._warned:
                log.warning("fish tts: FISH_AUDIO_API_KEY is not set; speaking with the brain's own voice")
                self._warned = True
            if self.fallback is None:
                raise RuntimeError("FISH_AUDIO_API_KEY is not set")
            async for pcm in self._fallback(text, meter):
                yield pcm
            return
        sent = False
        try:
            async for pcm in self._fish(text):
                sent = True
                yield pcm
        except Exception as e:  # noqa: BLE001 - before any audio, the fallback voice says it instead
            if sent or self.fallback is None:
                raise
            log.warning("fish tts failed, using the fallback voice: %s", e)
            async for pcm in self._fallback(text, meter):
                yield pcm

    async def _fish(self, text: str) -> AsyncIterator[bytes]:
        body, headers = self.request(text)
        lev = self._level()
        async with aiohttp.ClientSession() as s:
            async with s.post(URL, json=body, headers=headers, timeout=aiohttp.ClientTimeout(total=30)) as r:
                if r.status != 200:
                    raise RuntimeError(f"fish tts {r.status}: {(await r.text())[:200]}")
                carry = b""
                async for chunk in r.content.iter_chunked(self.CHUNK):
                    chunk = carry + chunk
                    cut = len(chunk) - (len(chunk) % 2)      # a chunk edge can split a 16-bit sample
                    carry = chunk[cut:]
                    if cut:
                        out = chunk[:cut]
                        yield lev.process(out) if lev else out
