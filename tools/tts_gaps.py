# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Where the pauses in a spoken reply come from: the chain brain's speech path, timed against real TTS.

    ELEVENLABS_API_KEY=... python tools/tts_gaps.py [--model eleven_flash_v2_5] [--voice <id>] [--runs 3]
        [--wav /tmp/reply.wav]

It runs the real ChainBrain with a scripted LLM that streams a few multi-sentence replies at about 60 tokens a
second, and plays its reply_audio through a copy of the hub's pacing (_send_speaker: 20 ms frames, at most ~400 ms
ahead of real time) into a model of the device's speaker, which plays frames back to back and goes silent when
none has arrived. For each reply it prints:

- first audio: ms from the first LLM text to the first PCM byte;
- each TTS request: ms to its first byte, ms to its last, and the silence inside its clip (lead/tail);
- underruns: where the device ran out of audio, how long, and after which request;
- padding: zero bytes the 20 ms framing added inside the reply (a PCM chunk whose size isn't a whole frame).

Keys come from the environment only; nothing is saved but the optional WAV of what the device would play."""
from __future__ import annotations

import argparse
import asyncio
import statistics
import time
import wave

import numpy as np

from homespeak.voice.brains.base import Turn, TurnEvent
from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.brains.factory import make_tts
from homespeak.voice.brains.llm import LLMEvent
from homespeak.voice.protocol import FRAME_BYTES, frames
from homespeak.voice.speech import elevenlabs

REPLIES = [
    "The kitchen lights are off now. The living room is still on, at about half brightness. "
    "Want me to turn that one off too?",
    "Tomorrow looks cool and grey, around twelve degrees. Rain starts after lunch and keeps going into the evening. "
    "You'll want a coat if you're heading out.",
    "Sure. I set a timer for ten minutes. I'll let you know when it goes off.",
]
TOKEN_CHARS, TOKEN_S = 4, 1 / 60


class ScriptLLM:
    model = "script"

    def __init__(self, text: str):
        self.text = text
        self.t0 = 0.0

    async def stream(self, system, messages, tools, tool_choice=None):
        self.t0 = time.monotonic()
        for i in range(0, len(self.text), TOKEN_CHARS):
            yield LLMEvent("text", text=self.text[i:i + TOKEN_CHARS])
            await asyncio.sleep(TOKEN_S)
        yield LLMEvent("done")


class TimedTTS:
    """Wraps a TTS and records each request: when it started, its first and last byte, and its audio."""

    def __init__(self, tts):
        self.tts = tts
        self.name = tts.name
        self.calls: list[dict] = []

    def __getattr__(self, k):
        return getattr(self.tts, k)

    async def synthesize(self, text: str, **kw):
        rec = {"text": text, "kw": {k: v for k, v in kw.items() if v}, "t0": time.monotonic(), "first": None,
               "last": None, "pcm": bytearray()}
        self.calls.append(rec)
        async for pcm in self.tts.synthesize(text, **kw) if kw else self.tts.synthesize(text):
            if rec["first"] is None:
                rec["first"] = time.monotonic()
            rec["pcm"] += pcm
            rec["last"] = time.monotonic()
            yield pcm


class Device:
    """The hub's pacing (a copy of Hub._send_speaker) and a speaker that plays 20 ms frames back to back."""

    def __init__(self, calls: list[dict]):
        self.calls = calls
        self.clock = {"start": 0.0, "samples": 0}
        self.play_end = None
        self.gaps: list[tuple[float, float, int]] = []    # (at s into playback, ms, requests started so far)
        self.padding = 0
        self.pads = 0
        self.out = bytearray()
        self.first_audio = None

    async def send(self, pcm: bytes) -> None:
        if self.first_audio is None:
            self.first_audio = time.monotonic()
            self.clock["start"] = self.first_audio
        if len(pcm) % FRAME_BYTES:
            self.pads += 1
            self.padding += FRAME_BYTES - len(pcm) % FRAME_BYTES
        for f in frames(pcm):
            ahead = self.clock["start"] + self.clock["samples"] / 16000 - time.monotonic()
            if ahead > 0.4:
                await asyncio.sleep(ahead - 0.3)
            now = time.monotonic()
            if self.play_end is None:
                self.play_end = now
            elif now > self.play_end + 0.005:
                gap = now - self.play_end
                self.gaps.append((self.play_end - self.first_audio, gap * 1000, len(self.calls)))
                self.out += b"\x00" * (int(gap * 16000) * 2)
                self.play_end = now
            self.play_end += len(f) / 2 / 16000
            self.out += f
            self.clock["samples"] += len(f) // 2


def silence_ms(pcm: bytes) -> tuple[float, float]:
    """Leading and trailing quiet in a clip (10 ms windows under -45 dBFS RMS)."""
    x = np.frombuffer(bytes(pcm), dtype=np.int16).astype(np.float32) / 32768
    n = len(x) // 160
    if not n:
        return 0.0, 0.0
    rms = np.sqrt((x[:n * 160].reshape(n, 160) ** 2).mean(axis=1))
    loud = np.nonzero(rms > 10 ** (-45 / 20))[0]
    if not len(loud):
        return n * 10.0, 0.0
    return loud[0] * 10.0, (n - 1 - loud[-1]) * 10.0


def pauses(pcm: bytes, min_ms: float = 80) -> list[float]:
    """Quiet runs of at least `min_ms` inside a clip (not its start or end): the pauses a listener hears."""
    x = np.frombuffer(bytes(pcm), dtype=np.int16).astype(np.float32) / 32768
    n = len(x) // 160
    rms = np.sqrt((x[:n * 160].reshape(n, 160) ** 2).mean(axis=1)) if n else np.zeros(0)
    loud = rms > 10 ** (-45 / 20)
    idx = np.nonzero(loud)[0]
    if len(idx) < 2:
        return []
    out, run = [], 0
    for v in loud[idx[0]:idx[-1] + 1]:
        if v:
            if run * 10 >= min_ms:
                out.append(run * 10.0)
            run = 0
        else:
            run += 1
    return out


async def whole(tts_cfg: dict, text: str) -> list[float]:
    """The reference: the whole reply in one request, as the voice would say it read straight through."""
    tts = make_tts(tts_cfg)
    pcm = b"".join([c async for c in tts.synthesize(text)])
    return pauses(pcm)


class LegacyChain(ChainBrain):
    """The speech path before D93, for comparison: one request per sentence, each started only once the last one
    has been sent to the device at its playing pace, with no context and a new connection every time."""

    async def _speak(self, turn, q, upcoming=None):
        while True:
            s = await q.get()
            if s is None:
                return
            if elevenlabs._http_session is not None:          # a new connection for every request, as before
                await elevenlabs._http_session[1].close()
            async for pcm in self.tts.synthesize(s):
                if turn.cancelled.is_set():
                    return
                await turn.emit(TurnEvent("reply_audio", audio=pcm))


LEGACY = False


async def one(tts_cfg: dict, text: str) -> dict:
    tts = TimedTTS(make_tts(tts_cfg))
    llm = ScriptLLM(text)
    brain = (LegacyChain if LEGACY else ChainBrain)("gaps", "", llm, None, tts)
    dev = Device(tts.calls)

    async def emit(ev: TurnEvent) -> None:
        if ev.kind == "reply_audio":
            await dev.send(ev.audio)

    class NoTools:
        def for_brain(self, name):
            return []

    turn = Turn(id="gaps", device=None, tools=NoTools(), tool_ctx=None, emit=emit, text=text)
    turn.tool_ctx = type("C", (), {"conversation": type("V", (), {"user_text": ""})()})()
    await brain.run_turn(turn)
    # let the speaker finish playing what it was sent
    if dev.play_end:
        await asyncio.sleep(max(0.0, dev.play_end - time.monotonic()))
    return {"t0": llm.t0, "dev": dev, "calls": tts.calls}


def report(r: dict) -> dict:
    dev, calls, t0 = r["dev"], r["calls"], r["t0"]
    first = (dev.first_audio - t0) * 1000 if dev.first_audio else float("nan")
    print(f"  first audio {first:5.0f} ms after the first LLM text; {len(calls)} TTS request(s); "
          f"padding {dev.padding / 32:.0f} ms in {dev.pads} places")
    for i, c in enumerate(calls):
        lead, tail = silence_ms(c["pcm"])
        ttfb = (c["first"] - c["t0"]) * 1000 if c["first"] else float("nan")
        whole = (c["last"] - c["t0"]) * 1000 if c["last"] else float("nan")
        dur = len(c["pcm"]) / 32
        ctx = f" ctx={sorted(c['kw'])}" if c["kw"] else ""
        print(f"   #{i + 1} at {(c['t0'] - t0) * 1000:5.0f} ms: first byte {ttfb:4.0f} ms, last {whole:5.0f} ms, "
              f"audio {dur:5.0f} ms (lead {lead:3.0f}, tail {tail:3.0f}){ctx}  {c['text'][:50]!r}")
    for at, ms, n in dev.gaps:
        print(f"   underrun {ms:4.0f} ms at {at:5.2f} s ({n} of {len(calls)} requests started by then)")
    inner = [silence_ms(c["pcm"]) for c in calls]
    seams = [inner[i][1] + inner[i + 1][0] for i in range(len(inner) - 1)]
    heard = pauses(dev.out)
    print(f"   pauses the device plays (>= 80 ms): {', '.join(f'{p:.0f}' for p in heard) or 'none'}")
    return {"first": first, "gaps": [g[1] for g in dev.gaps], "seams": seams, "pauses": heard, "pad": dev.padding / 32,
            "ttfb": [(c["first"] - c["t0"]) * 1000 for c in calls if c["first"]], "out": dev.out}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="eleven_flash_v2_5", help="one model, or several separated by commas")
    ap.add_argument("--voice", default="21m00Tcm4TlvDq8ikWAM")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--wav", default="")
    ap.add_argument("--legacy", action="store_true", help="the speech path before D93, for comparison")
    a = ap.parse_args()
    global LEGACY
    LEGACY = a.legacy
    for model in a.model.split(","):
        await run_model(a, model.strip(), f"{a.wav.removesuffix('.wav')}-{model.strip()}.wav" if a.wav else "")
    if elevenlabs._http_session is not None:
        await elevenlabs._http_session[1].close()


async def run_model(a, model: str, wav: str) -> None:
    cfg = {"vendor": "elevenlabs", "voice": a.voice, "model": model}
    await one(cfg, "Hello.")                         # not counted: DNS and the first connection
    firsts, gaps, seams, ttfbs, out, heard, ref, pad = [], [], [], [], bytearray(), [], [], 0.0
    for run in range(a.runs):
        for text in REPLIES:
            print(f"run {run + 1}: {text[:60]!r}")
            r = report(await one(cfg, text))
            heard += r["pauses"]
            pad += r["pad"]
            w = await whole(cfg, text)
            ref += w
            print(f"   the same reply in one request pauses: {', '.join(f'{p:.0f}' for p in w) or 'none'}")
            firsts.append(r["first"])
            gaps += r["gaps"]
            seams += r["seams"]
            ttfbs += r["ttfb"]
            out += r["out"] + b"\x00" * 16000
    n = len(firsts)
    print(f"\n{model}{' (legacy path)' if LEGACY else ''}: {n} replies. First audio median {statistics.median(firsts):.0f} ms "
          f"(min {min(firsts):.0f}, max {max(firsts):.0f}). TTS first byte median {statistics.median(ttfbs):.0f} ms "
          f"over {len(ttfbs)} requests.")
    print(f"Zero padding from the framing: {pad:.0f} ms over {n} replies.")
    print(f"Underruns: {len(gaps)} in {n} replies, total {sum(gaps):.0f} ms, "
          f"median {statistics.median(gaps) if gaps else 0:.0f} ms, max {max(gaps) if gaps else 0:.0f} ms.")
    print(f"Pauses the device plays: {len(heard)} in {n} replies, median {statistics.median(heard) if heard else 0:.0f} ms,"
          f" total {sum(heard):.0f} ms. The same replies read in one request: {len(ref)} pauses, median "
          f"{statistics.median(ref) if ref else 0:.0f} ms, total {sum(ref):.0f} ms.")
    print(f"Silence baked into the clips at each seam between requests (tail + next lead): "
          f"median {statistics.median(seams) if seams else 0:.0f} ms over {len(seams)} seams.")
    if wav:
        with wave.open(wav, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(bytes(out))
        print(f"wrote {wav}\n")


if __name__ == "__main__":
    asyncio.run(main())
