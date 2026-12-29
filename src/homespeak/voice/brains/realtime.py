# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Realtime brain: one speech-to-speech session per exchange, OpenAI Realtime protocol (GA event names).

The same adapter talks to OpenAI directly and to OpenRouter's Realtime API (public alpha, OpenAI-Realtime events,
so only the endpoint and model change). Gemini Live direct (Google's own protocol) would be a second adapter behind
the same Brain interface; it isn't built while there's no Google key.

Audio: the device speaks 16 kHz; the protocol wants 24 kHz PCM both ways, so we resample at the edges.
Endpointing is the vendor's server VAD. Barge-in is the hub's job (it cancels the turn), so interrupt_response is off.
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any

import aiohttp
import numpy as np

from ..audio import resample
from ..keys import key
from .base import Turn, TurnEvent, WorkingCue, quiet_round, run_tool_calls
from .chain import LAST_ROUND_NOTE, OUT_OF_STEPS

# All model access goes through OpenRouter. Another provider that speaks the OpenAI Realtime protocol
# can be added later with `url:` and `key:` in voice.yaml; none is configured or tested.
VENDORS = {
    "openrouter": {"url": "wss://openrouter.ai/api/alpha/realtime", "key": "openrouter"},   # public alpha
}
RATE = 24000
MAX_ROUNDS = 5


def earcon(rate: int = 16000) -> bytes:
    """A soft two-note cue (about 0.3 s, quiet) played while a slow tool runs (#59): the realtime model speaks for
    itself, so there is no voice of ours to say "one moment" in. 16 kHz mono PCM, like the rest of reply_audio."""
    out = []
    for f, ms in ((660, 120), (880, 160)):
        t = np.arange(int(rate * ms / 1000)) / rate
        env = np.minimum(1, np.minimum(t, t[::-1]) / 0.02)          # 20 ms fade in and out, no clicks
        out.append(np.sin(2 * np.pi * f * t) * env * 3000)
    return np.concatenate(out).astype("<i2").tobytes()


EARCON = earcon()


class RealtimeError(RuntimeError):
    pass


class RealtimeBrain:
    kind = "realtime"

    def __init__(self, name: str, system_prompt: str, vendor: str, model: str, voice: str | None = None,
                 url: str | None = None, transcribe_model: str | None = None, tools_enabled: bool = True,
                 text_only: bool = False, silence_ms: int = 500, api_key: str | None = None,
                 key_name: str | None = None):
        if vendor not in VENDORS and not url:
            raise ValueError(f"unknown realtime vendor {vendor}")
        self.name = name
        self.system_prompt = system_prompt
        self.vendor = vendor
        self.model = model
        self.voice = voice
        self.url = url or VENDORS[vendor]["url"]
        self.transcribe_model = transcribe_model
        self.tools_enabled = tools_enabled
        self.text_only = text_only
        self.silence_ms = silence_ms
        self.api_key = api_key or key(key_name or VENDORS.get(vendor, {}).get("key", "openrouter"))

    @property
    def models(self) -> dict[str, str]:
        return {"realtime": f"{self.vendor}/{self.model}"}

    def session_config(self, turn: Turn, text_mode: bool) -> dict[str, Any]:
        tools = [t.for_openai_realtime() for t in turn.tools.for_brain(self.name)] if self.tools_enabled else []
        prompt = turn.system_prompt if turn.system_prompt is not None else self.system_prompt
        instructions = prompt + ("\n\n" + turn.context if turn.context else "")
        s: dict[str, Any] = {"type": "realtime", "instructions": instructions,
                             "output_modalities": ["text"] if text_mode else ["audio"]}
        if tools:
            s["tools"] = tools
            s["tool_choice"] = "auto"
        if not text_mode:
            inp: dict[str, Any] = {
                "format": {"type": "audio/pcm", "rate": RATE},
                "turn_detection": {"type": "server_vad", "silence_duration_ms": self.silence_ms,
                                   "prefix_padding_ms": 300, "create_response": True, "interrupt_response": False},
            }
            if self.transcribe_model:
                inp["transcription"] = {"model": self.transcribe_model, "language": "en"}
            out: dict[str, Any] = {"format": {"type": "audio/pcm", "rate": RATE}}
            if self.voice:
                out["voice"] = self.voice
            s["audio"] = {"input": inp, "output": out}
        return s

    async def run_turn(self, turn: Turn) -> list[dict[str, Any]]:
        if not self.api_key:
            raise RealtimeError(f"no API key for {self.vendor}")
        text_mode = self.text_only or turn.text is not None
        # a typed turn's watchdog runs from now, through the connection and setup too (#31); it plays nothing
        # itself (the page plays its own earcon on the wait event)
        cue = WorkingCue(turn, _no_audio) if text_mode else None
        if cue is not None:
            cue.start()
        url = f"{self.url}?model={self.model}"
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(url, headers={"Authorization": f"Bearer {self.api_key}"}, heartbeat=20,
                                           max_msg_size=16 * 1024 * 1024) as ws:
                    return await Session(self, ws, turn, text_mode, cue).run()
        finally:
            if cue is not None:
                await cue.stop()


async def _no_audio() -> None:
    """A typed turn's cue: only the wait event, no audio."""


class Session:
    def __init__(self, brain: RealtimeBrain, ws, turn: Turn, text_mode: bool, cue: WorkingCue | None = None):
        self.b = brain
        self.ws = ws
        self.turn = turn
        self.text_mode = text_mode
        self.heard = ""
        self.reply: list[str] = []
        self.added: list[dict[str, Any]] = []
        self.pending_calls: list[dict[str, Any]] = []
        self.done = asyncio.Event()
        self.audio_carry = b""
        self.rounds = 0
        self.quiet = False           # a round ended the exchange with nothing more to say (#143)
        self.allowed = {x.name for x in turn.tools.for_brain(brain.name)} if brain.tools_enabled else set()
        # nothing heard 2 s after the end of speech: the earcon (#31); a typed turn's comes from run_turn, started
        # before the socket was opened
        self.cue = cue if cue is not None else WorkingCue(turn, self._earcon)
        # the watchdog's earcon comes from its own task: one reply_audio at a time, so it can't interleave with the
        # answer's first frames at the deadline
        self.audio_lock = asyncio.Lock()

    async def _earcon(self) -> None:
        if not self.text_mode and self.turn.speak:
            async with self.audio_lock:
                if self.cue.is_said:          # the answer's audio got here first: no cue in front of the rest of it
                    return
                pcm = EARCON if self.turn.cue_pcm is None else self.turn.cue_pcm     # the night's cue (D115)
                if pcm:
                    await self.turn.emit(TurnEvent("reply_audio", {"filler": True, "filler_start": True}, audio=pcm))

    async def send(self, ev: dict[str, Any]) -> None:
        await self.ws.send_str(json.dumps(ev))

    async def run(self) -> list[dict[str, Any]]:
        try:
            return await self._run()
        finally:
            await self.cue.stop()        # whatever failed, no cue is left to play after the turn

    async def _run(self) -> list[dict[str, Any]]:
        t = self.turn
        await self.send({"type": "session.update", "session": self.b.session_config(t, self.text_mode)})
        for m in t.history:      # earlier exchanges in this conversation, as text
            if m["role"] in ("user", "assistant") and m.get("text"):
                role = m["role"]
                await self.send({"type": "conversation.item.create", "item": {
                    "type": "message", "role": role,
                    "content": [{"type": "input_text" if role == "user" else "output_text", "text": m["text"]}]}})
        pump = None
        if self.text_mode:
            self.heard = (t.text or "").strip()
            await t.emit(TurnEvent("heard_final", {"text": self.heard}))
            if not self.heard or t.cancelled.is_set():
                # nothing to say, or the server handled it ("stop", "never mind", a ring's "OK"): as the chain brain
                # does, the model is never asked (D134)
                await t.emit(TurnEvent("reply_done", {"empty": True}))
                return []
            t.conversation.user_text = self.heard
            await self.send({"type": "conversation.item.create", "item": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": self.heard}]}})
            self.cue.start()            # started already for a typed turn: a no-op
            await self._response()
        else:
            pump = asyncio.create_task(self._pump_audio())
        try:
            await self._read()
        finally:
            await self.cue.stop()
            if pump:
                pump.cancel()
        await t.emit(TurnEvent("reply_done", {"text": "".join(self.reply).strip(),
                                              **({"quiet": True} if self.quiet else {})}))
        user = {"role": "user", "text": self.heard}
        return [user, *self.added, {"role": "assistant", "text": "".join(self.reply).strip(), "tool_calls": []}]

    async def _response(self, last: bool = False) -> None:
        """Ask for the next response. last: tools are off and the model is told it has no steps left, so it
        must answer in words (#56); its instructions are the session's plus that note."""
        await self.turn.emit(TurnEvent("llm_request", {"model": self.b.model, **({"last_round": True} if last else {})}))
        if not last:
            await self.send({"type": "response.create"})
            return
        instructions = self.b.session_config(self.turn, self.text_mode)["instructions"]
        await self.send({"type": "response.create", "response": {
            "tool_choice": "none", "instructions": f"{instructions}\n\n{LAST_ROUND_NOTE}"}})

    async def _pump_audio(self) -> None:
        async for frame in self.turn.audio_in:
            await self.send({"type": "input_audio_buffer.append",
                             "audio": base64.b64encode(resample(frame, 16000, RATE)).decode()})
        # audio ended without the vendor's VAD closing the turn: commit what we have
        try:
            await self.send({"type": "input_audio_buffer.commit"})
            await self._response()
        except Exception:  # noqa: BLE001
            pass

    async def _read(self) -> None:
        t = self.turn
        async for m in self.ws:
            if m.type != aiohttp.WSMsgType.TEXT:
                if m.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    raise RealtimeError("realtime socket closed")
                continue
            if t.cancelled.is_set():
                await self.send({"type": "response.cancel"})
                return
            ev = json.loads(m.data)
            k = ev.get("type", "")
            if k == "error":
                err = ev.get("error") or {}
                raise RealtimeError(f"{err.get('code') or err.get('type')}: {err.get('message')}")
            elif k == "input_audio_buffer.speech_stopped":
                self.cue.start()
                await t.emit(TurnEvent("end_of_speech", {}))
            elif k == "input_audio_buffer.committed":
                self.cue.start()
                await t.emit(TurnEvent("end_of_speech", {}))
                if not self.b.transcribe_model:
                    await t.emit(TurnEvent("heard_final", {"text": ""}))
            elif k == "conversation.item.input_audio_transcription.delta":
                await t.emit(TurnEvent("heard_partial", {"text": ev.get("delta", "")}))
            elif k == "conversation.item.input_audio_transcription.completed":
                self.heard = (ev.get("transcript") or "").strip()
                if t.clean_text is not None:      # the wake word said again ("Hey Jarvis, snooze" over a ring)
                    self.heard = t.clean_text(self.heard)
                t.conversation.user_text = self.heard
                await t.emit(TurnEvent("heard_final", {"text": self.heard}))
            elif k in ("response.output_audio.delta", "response.audio.delta"):
                pcm = self.audio_carry + base64.b64decode(ev.get("delta", ""))
                cut = len(pcm) - len(pcm) % 2
                self.audio_carry = pcm[cut:]
                if cut and t.speak:
                    self.cue.said()
                    async with self.audio_lock:
                        await t.emit(TurnEvent("reply_audio", audio=resample(pcm[:cut], RATE, 16000)))
            elif k in ("response.output_audio_transcript.delta", "response.audio_transcript.delta",
                       "response.output_text.delta", "response.text.delta"):
                self.reply.append(ev.get("delta", ""))
                if ev.get("delta", "").strip() and (self.text_mode or not t.speak):
                    self.cue.said()     # spoken: only the audio counts (a transcript can come before it)
                await t.emit(TurnEvent("reply_text", {"delta": ev.get("delta", "")}))
            elif k == "response.function_call_arguments.done":
                self.pending_calls.append({"id": ev.get("call_id"), "name": ev.get("name"),
                                           "args": ev.get("arguments") or "{}"})
            elif k == "response.done":
                resp = ev.get("response") or {}
                await t.emit(TurnEvent("llm_response", {"text": "".join(self.reply), "usage": resp.get("usage") or {},
                                                        "tool_calls": self.pending_calls}))
                status = resp.get("status")
                if status == "failed":
                    det = (resp.get("status_details") or {}).get("error") or {}
                    raise RealtimeError(f"response failed: {det.get('message') or det}")
                if not self.pending_calls:
                    return
                calls, self.pending_calls = self.pending_calls, []
                self.rounds += 1
                if self.rounds >= MAX_ROUNDS:
                    # the last response was asked with tools off and still called one: run nothing more, and
                    # say so ourselves (text only; this path has no speech of its own)
                    if not "".join(self.reply).strip():
                        self.reply.append(OUT_OF_STEPS)
                        await t.emit(TurnEvent("reply_text", {"delta": OUT_OF_STEPS}))
                    return
                for c in calls:
                    try:
                        c["args"] = json.loads(c["args"]) if isinstance(c["args"], str) else c["args"]
                    except json.JSONDecodeError:
                        c["args"] = {}
                if t.cancelled.is_set():
                    return
                async def cue() -> None:
                    pcm = EARCON if t.cue_pcm is None else t.cue_pcm
                    if not self.text_mode and t.speak and pcm:
                        await t.emit(TurnEvent("reply_audio", {"filler": True, "filler_start": True}, audio=pcm))

                done = await run_tool_calls(t, calls, self.allowed, on_slow=cue)
                for c, rec in done:
                    args = c["args"]
                    self.added.append({"role": "assistant", "text": "", "tool_calls": [
                        {"id": c["id"], "name": c["name"], "args": args}]})
                    self.added.append({"role": "tool", "id": c["id"], "name": c["name"], "result": rec.result})
                    await self.send({"type": "conversation.item.create", "item": {
                        "type": "function_call_output", "call_id": c["id"], "output": json.dumps(rec.result)}})
                if t.cancelled.is_set():
                    return
                if len(done) == len(calls) and quiet_round([rec.result for _, rec in done]):
                    self.quiet = True       # the sound starting was the answer (#143): no response after it
                    return
                await self._response(last=self.rounds >= MAX_ROUNDS - 1)   # as the chain: MAX_ROUNDS responses


def make_realtime(name: str, cfg: dict[str, Any], system_prompt: str, text_only: bool = False) -> RealtimeBrain:
    return RealtimeBrain(name, system_prompt, vendor=cfg.get("vendor", "openrouter"), model=cfg["model"],
                         voice=cfg.get("voice"), url=cfg.get("url"), transcribe_model=cfg.get("transcribe_model"),
                         tools_enabled=cfg.get("tools", True), text_only=text_only,
                         silence_ms=int(cfg.get("silence_ms", 500)), key_name=cfg.get("key"))
