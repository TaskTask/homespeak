# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""ElevenLabs: Scribe realtime STT (WebSocket, VAD commits), batch STT, and streaming TTS."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from typing import AsyncIterator
from urllib.parse import urlencode

import aiohttp

from ..audio import EnergyVAD, wav_bytes
from ..keys import key
from .base import OnPartial, Transcript

API = "https://api.elevenlabs.io"


def _key() -> str:
    k = key("elevenlabs")
    if not k:
        raise RuntimeError("ELEVENLABS_API_KEY is not set")
    return k


class ScribeRealtimeSTT:
    """Streams 16 kHz PCM to Scribe; the first committed transcript with text ends the utterance."""

    partials = True        # partial transcripts stream as words are heard (the hub's no-words cap relies on it)

    def __init__(self, model: str = "scribe_v3_live", silence_s: float = 0.5, language: str | None = "en",
                 keyterms: list[str] | None = None):
        self.name = f"elevenlabs/{model}"
        self.model = model
        self.silence_s = silence_s
        self.language = language
        self.keyterms = keyterms or []

    async def transcribe(self, audio: AsyncIterator[bytes], on_partial: OnPartial) -> Transcript:
        q = {"model_id": self.model, "audio_format": "pcm_16000", "commit_strategy": "vad",
             "vad_silence_threshold_secs": self.silence_s}
        if self.language:
            q["language_code"] = self.language
        url = f"wss://api.elevenlabs.io/v1/speech-to-text/realtime?{urlencode(q)}"
        for k in self.keyterms:
            url += "&" + urlencode({"keyterms": k})
        vad = EnergyVAD()
        last_speech = None
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(url, headers={"xi-api-key": _key()}, heartbeat=20) as ws:
                done = asyncio.get_running_loop().create_future()

                async def pump():
                    nonlocal last_speech
                    buf = b""
                    async for frame in audio:
                        if vad(frame):
                            last_speech = time.monotonic()
                        buf += frame
                        if len(buf) >= 3200:          # 100 ms chunks
                            await ws.send_json({"message_type": "input_audio_chunk", "sample_rate": 16000,
                                                "audio_base_64": base64.b64encode(buf).decode(), "commit": False})
                            buf = b""
                        if done.done():
                            return
                    # audio ended (turn closed or file ran out): force a commit
                    await ws.send_json({"message_type": "input_audio_chunk", "sample_rate": 16000,
                                        "audio_base_64": base64.b64encode(buf).decode(), "commit": True})

                sender = asyncio.create_task(pump())
                text = ""
                try:
                    async for m in ws:
                        if m.type != aiohttp.WSMsgType.TEXT:
                            break
                        d = json.loads(m.data)
                        mt = d.get("message_type")
                        if mt == "partial_transcript" and d.get("text"):
                            await on_partial(d["text"])
                        elif mt == "committed_transcript":
                            text = (d.get("text") or "").strip()
                            if text or sender.done():
                                break
                        elif mt and mt.endswith("error"):
                            raise RuntimeError(f"scribe: {d}")
                finally:
                    if not done.done():
                        done.set_result(True)
                    sender.cancel()
        return Transcript(text=text, end_of_speech=last_speech)


class ScribeBatchSTT:
    """Local energy endpointing, then one HTTP transcription. Used where streaming isn't needed (evals)."""

    def __init__(self, model: str = "scribe_v2", silence_ms: int = 600):
        self.name = f"elevenlabs/{model}"
        self.model = model
        self.silence_frames = silence_ms // 20

    async def transcribe(self, audio: AsyncIterator[bytes], on_partial: OnPartial) -> Transcript:
        vad = EnergyVAD()
        pcm, heard, quiet, end = b"", False, 0, None
        async for frame in audio:
            pcm += frame
            if vad(frame):
                heard, quiet = True, 0
            elif heard:
                quiet += 1
                if quiet >= self.silence_frames:
                    end = time.monotonic()
                    break
        if not heard:
            return Transcript("", None)
        end = end or time.monotonic()
        form = aiohttp.FormData()
        form.add_field("model_id", self.model)
        form.add_field("language_code", "en")
        form.add_field("file", wav_bytes(pcm), filename="turn.wav", content_type="audio/wav")
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{API}/v1/speech-to-text", data=form, headers={"xi-api-key": _key()},
                              timeout=aiohttp.ClientTimeout(total=30)) as r:
                if r.status != 200:
                    raise RuntimeError(f"scribe {r.status}: {(await r.text())[:200]}")
                d = await r.json()
        return Transcript((d.get("text") or "").strip(), end)


class ElevenLabsTTS:
    def __init__(self, voice: str, model: str = "eleven_flash_v2_5", speed: float | None = None):
        self.name = f"elevenlabs/{model}"
        self.voice = voice
        self.model = model
        self.speed = speed

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        body: dict = {"text": text, "model_id": self.model}
        if self.speed:
            body["voice_settings"] = {"speed": self.speed}
        url = f"{API}/v1/text-to-speech/{self.voice}/stream?output_format=pcm_16000&optimize_streaming_latency=3"
        async with aiohttp.ClientSession() as s:
            async with s.post(url, json=body, headers={"xi-api-key": _key()},
                              timeout=aiohttp.ClientTimeout(total=30)) as r:
                if r.status != 200:
                    raise RuntimeError(f"tts {r.status}: {(await r.text())[:200]}")
                carry = b""
                async for chunk in r.content.iter_chunked(3200):
                    chunk = carry + chunk
                    cut = len(chunk) - (len(chunk) % 2)
                    carry = chunk[cut:]
                    if cut:
                        yield chunk[:cut]
