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


# optimize_streaming_latency is deprecated (stream API reference), and eleven_v4_turbo refuses it with a 400
# "unsupported_model" (seen Dec 19). It is left off for every v4 and v3 model; the older ones keep it as before.
_NO_LATENCY_PARAM = ("eleven_v3", "eleven_v4")
# How much of what was already said goes with each request as previous_text: enough for the sentence before and
# the one before that, which is what carries the intonation over.
PREVIOUS_TEXT_CHARS = 600


def takes_latency_param(model: str) -> bool:
    return not model.startswith(_NO_LATENCY_PARAM)


# Models that perform audio tags ([laughs], [whispers], ...); the rest would say them (docs, Dec 19).
_TAG_MODELS = ("eleven_v3", "eleven_v4")
VOICE_SETTINGS = ("stability", "similarity_boost", "style", "use_speaker_boost", "speed")
# "Both variants use two voice settings: Stability and Similarity ... Style and Speed sliders are not available in
# Eleven v4" (docs, Eleven v4 page).
V4_SETTINGS = ("stability", "similarity_boost")
SAVED_TTL_S = 600.0
_saved: dict[str, tuple[float, dict]] = {}


def takes_tags(model: str) -> bool:
    return model.startswith(_TAG_MODELS)


async def saved_settings(voice: str) -> dict:
    """The voice's saved settings (GET /v1/voices/{id}/settings), cached for SAVED_TTL_S; {} if they can't be had
    (the agent's own values still go)."""
    hit = _saved.get(voice)
    if hit and time.monotonic() - hit[0] < SAVED_TTL_S:
        return hit[1]
    try:
        async with _http().get(f"{API}/v1/voices/{voice}/settings", headers={"xi-api-key": _key()},
                               timeout=aiohttp.ClientTimeout(total=3)) as r:
            d = await r.json(content_type=None) if r.status == 200 else {}
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        d = {}
    got = {k: d[k] for k in VOICE_SETTINGS if isinstance(d, dict) and d.get(k) is not None}
    _saved[voice] = (time.monotonic(), got)
    return got


_http_session: tuple[asyncio.AbstractEventLoop, aiohttp.ClientSession] | None = None


def _http() -> aiohttp.ClientSession:
    """One HTTP session for every ElevenLabs voice (agents' brains, previews), kept alive between requests, so the
    requests of a reply after the first don't each open a new TLS connection. A session belongs to one event
    loop (tests and tools run several), so a new loop gets a new one."""
    global _http_session
    loop = asyncio.get_running_loop()
    if _http_session is None or _http_session[0] is not loop or _http_session[1].closed:
        _http_session = (loop, aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)))
    return _http_session[1]


class ElevenLabsTTS:
    """Streams 16 kHz PCM from POST /v1/text-to-speech/{voice}/stream, over the shared session (_http).

    `previous_text` / `next_text` (stream API body fields) tell the model what was said before this request and
    what comes after it, so a reply spoken in several requests keeps its intonation across them instead of each
    sentence starting fresh and ending as if it were the last."""

    takes_context = True

    def __init__(self, voice: str, model: str = "eleven_flash_v2_5", speed: float | None = None,
                 stability: float | None = None, similarity_boost: float | None = None, style: float | None = None,
                 tags: bool = False):
        self.name = f"elevenlabs/{model}"
        self.voice = voice
        self.model = model
        self.speed = speed
        # the agent's own delivery settings; None leaves the voice's saved one
        self.overrides = {k: float(v) for k, v in (("stability", stability), ("similarity_boost", similarity_boost),
                                                   ("style", style), ("speed", speed)) if v not in (None, "")}
        self.tags = bool(tags) and takes_tags(model)       # audio tags reach the model (D96); else they're removed

    async def voice_settings(self) -> dict:
        """What goes in voice_settings: nothing when the agent sets nothing (the voice's saved settings apply, as
        the API does without the field); else the agent's values over the voice's saved ones (fetched once), so
        setting one never resets the others. Eleven v4 takes only stability and similarity."""
        if not self.overrides:
            return {}
        merged = {**await saved_settings(self.voice), **self.overrides}
        allowed = V4_SETTINGS if self.model.startswith("eleven_v4") else VOICE_SETTINGS
        return {k: v for k, v in merged.items() if k in allowed}

    def request(self, text: str, previous_text: str = "", next_text: str = "",
                settings: dict | None = None) -> tuple[str, dict]:
        """The URL and JSON body for one request."""
        body: dict = {"text": text, "model_id": self.model}
        if settings:
            body["voice_settings"] = settings
        if previous_text:
            body["previous_text"] = previous_text[-PREVIOUS_TEXT_CHARS:]
        if next_text:
            body["next_text"] = next_text
        q = {"output_format": "pcm_16000"}
        if takes_latency_param(self.model):
            q["optimize_streaming_latency"] = "3"
        return f"{API}/v1/text-to-speech/{self.voice}/stream?{urlencode(q)}", body

    async def synthesize(self, text: str, previous_text: str = "", next_text: str = "") -> AsyncIterator[bytes]:
        url, body = self.request(text, previous_text, next_text, await self.voice_settings())
        async with _http().post(url, json=body, headers={"xi-api-key": _key()}) as r:
            if r.status != 200:
                raise RuntimeError(f"tts {r.status}: {(await r.text())[:200]}")
            carry = b""
            async for chunk in r.content.iter_chunked(3200):
                chunk = carry + chunk
                cut = len(chunk) - (len(chunk) % 2)
                carry = chunk[cut:]
                if cut:
                    yield chunk[:cut]
