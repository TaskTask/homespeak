# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Chain brain: speech-to-text, then an LLM with tools, then text-to-speech sentence by sentence."""
from __future__ import annotations

import asyncio
import time
from typing import Any

from ..speech.base import STT, TTS
from .base import LeadStrip, Turn, TurnEvent, run_tool_calls, split_sentences
from .llm import LLM

MAX_ROUNDS = 5
# The last round runs with tools off and this note on the system prompt, so a request that needs more steps than
# MAX_ROUNDS still ends with something spoken (#56): what was found, and what wasn't done.
LAST_ROUND_NOTE = ("[This is your last step for this request: no more tools can run now. Answer the user from what "
                   "the tools returned so far, and say briefly what you could not finish.]")
# Spoken if the last round still gives no words (the model asked for tools anyway, or said nothing).
OUT_OF_STEPS = "Sorry, that took more steps than I can do at once, so I couldn't finish it."
# Said in the agent's voice when a tool round is slow and the model said nothing before it (#59). Spoken only: it
# is not part of the reply's text or the history.
FILLER = "One moment."


class Filler(str):
    """A speech queue item that is the slow-tool filler: its audio is marked so the turn log keeps first_audio
    for the answer."""


class ChainBrain:
    kind = "chain"

    def __init__(self, name: str, system_prompt: str, llm: LLM, stt: STT | None, tts: TTS | None):
        self.name = name
        self.system_prompt = system_prompt
        self.llm = llm
        self.stt = stt
        self.tts = tts

    @property
    def models(self) -> dict[str, str]:
        return {"llm": self.llm.model, "stt": getattr(self.stt, "name", ""), "tts": getattr(self.tts, "name", "")}

    @property
    def partials(self) -> bool:
        """Its STT streams partial transcripts while words are heard."""
        return bool(getattr(self.stt, "partials", False))

    async def run_turn(self, turn: Turn) -> list[dict[str, Any]]:
        # ---- hear
        if turn.text is not None:
            text = turn.text.strip()
            await turn.emit(TurnEvent("heard_final", {"text": text}))
        else:
            if self.stt is None or turn.audio_in is None:
                raise RuntimeError("chain brain needs an STT and audio, or text")

            async def partial(t: str) -> None:
                await turn.emit(TurnEvent("heard_partial", {"text": t}))

            tr = await self.stt.transcribe(turn.audio_in, partial)
            text = tr.text
            await turn.emit(TurnEvent("end_of_speech", {}, t=tr.end_of_speech or time.monotonic()))
            await turn.emit(TurnEvent("heard_final", {"text": text}))
        if not text or turn.cancelled.is_set():
            await turn.emit(TurnEvent("reply_done", {"empty": True}))
            return []
        turn.conversation.user_text = text

        # ---- think and speak
        user_text = f"{turn.context}\n\n{text}" if turn.context else text
        added: list[dict[str, Any]] = [{"role": "user", "text": text}]
        messages = list(turn.history) + [{"role": "user", "text": user_text}]
        tools = turn.tools.for_brain(self.name)
        speech_q: asyncio.Queue[str | None] = asyncio.Queue()
        speaker = asyncio.create_task(self._speak(turn, speech_q)) if (turn.speak and self.tts) else None
        reply_parts: list[str] = []
        try:
            for rnd in range(MAX_ROUNDS):
                if turn.cancelled.is_set():
                    break
                last = rnd == MAX_ROUNDS - 1 and bool(tools)
                await turn.emit(TurnEvent("llm_request", {"model": self.llm.model, "messages": len(messages),
                                                          **({"last_round": True} if last else {})}))
                buf, round_text, calls, usage = "", "", [], {}
                lead = LeadStrip()
                prompt = turn.system_prompt if turn.system_prompt is not None else self.system_prompt
                # the tools stay in the request (a history holding tool calls needs them) but none may be called
                extra: dict[str, Any] = {"tool_choice": "none"} if last else {}
                if last:
                    prompt = f"{prompt}\n\n{LAST_ROUND_NOTE}"
                async for ev in self.llm.stream(prompt, messages, tools, **extra):
                    if turn.cancelled.is_set():
                        break
                    if ev.kind == "text":
                        text = lead.feed(ev.text)
                        if not text:
                            continue
                        round_text += text
                        buf += text
                        await turn.emit(TurnEvent("reply_text", {"delta": text}))
                        sentences, buf = split_sentences(buf)
                        for s in sentences:
                            await speech_q.put(s)
                    elif ev.kind == "tool_call":
                        calls.append(ev.tool_call)
                    elif ev.kind == "done":
                        usage = ev.usage
                rest = lead.flush()
                if rest:
                    round_text += rest
                    buf += rest
                    await turn.emit(TurnEvent("reply_text", {"delta": rest}))
                if buf.strip():
                    await speech_q.put(buf.strip())
                if last and calls:
                    calls = []      # a vendor that ignored tool_choice: nothing runs past the last round
                if last and not round_text.strip() and not turn.cancelled.is_set():
                    round_text = OUT_OF_STEPS
                    await turn.emit(TurnEvent("reply_text", {"delta": round_text}))
                    await speech_q.put(round_text)
                await turn.emit(TurnEvent("llm_response", {"text": round_text, "tool_calls": calls,
                                                           "usage": usage}))
                if round_text:
                    reply_parts.append(round_text.strip())
                assistant = {"role": "assistant", "text": round_text, "tool_calls": calls}
                messages.append(assistant)
                added.append(assistant)
                if not calls:
                    break
                async def filler(said=bool(round_text.strip())) -> None:
                    if speaker is not None and not said:      # nothing said before the tools: say we're on it
                        await speech_q.put(Filler(FILLER))

                for c, rec in await run_tool_calls(turn, calls, {t.name for t in tools}, on_slow=filler):
                    tm = {"role": "tool", "id": c["id"], "name": c["name"], "result": rec.result}
                    messages.append(tm)
                    added.append(tm)
        finally:
            await speech_q.put(None)
            if speaker:
                if turn.cancelled.is_set():
                    speaker.cancel()
                try:
                    await speaker
                except asyncio.CancelledError:
                    pass
        await turn.emit(TurnEvent("reply_done", {"text": " ".join(reply_parts)}))
        return added

    async def _speak(self, turn: Turn, q: asyncio.Queue) -> None:
        while True:
            s = await q.get()
            if s is None:
                return
            data = {"filler": True} if isinstance(s, Filler) else {}
            async for pcm in self.tts.synthesize(str(s)):
                if turn.cancelled.is_set():
                    return
                await turn.emit(TurnEvent("reply_audio", data, audio=pcm))
