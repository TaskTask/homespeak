# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The local speech to text fallback (#34, D149): Scribe failing hands the turn to the local engine. Synthetic audio
only (a tone and silence) and a scripted engine; the real model's test runs only where it is installed."""
from __future__ import annotations

import asyncio
import math
import struct

import pytest

from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.speech import elevenlabs, local
from homespeak.voice.speech.base import Transcript
from homespeak.voice.speech.fallback import FallbackSTT, _Breaker
from homespeak.voice.speech.local import LocalSTT, transcript_of
from homespeak.voice.turnlog.cost import Prices

FRAME = 640                      # 20 ms of 16 kHz PCM16
SILENT = b"\x00" * FRAME


def tone(i: int) -> bytes:
    return struct.pack("<320h", *(int(8000 * math.sin(2 * math.pi * 440 * (i * 320 + n) / 16000))
                                  for n in range(320)))


def speech(talk_frames: int, quiet_frames: int = 0, lead_frames: int = 5) -> list[bytes]:
    return [SILENT] * lead_frames + [tone(i) for i in range(talk_frames)] + [SILENT] * quiet_frames


class Source:
    """The turn's audio: counts the frames read, so a test can see where the reading stopped."""

    def __init__(self, frames: list[bytes], pace: float = 0.0):
        self.frames = frames
        self.pace = pace                     # seconds between frames (live audio: 0.02)
        self.read = 0
        self.closed = False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        try:
            for f in self.frames:
                await asyncio.sleep(self.pace)
                self.read += 1
                yield f
        finally:
            self.closed = True


class FakeEngine:
    """Hears one word per 0.2 s of audio given, so a longer decode has more words."""
    name = "local/fake-parakeet"

    def __init__(self):
        self.loaded = False
        self.loads = 0
        self.decoded: list[int] = []         # the bytes of audio each decode had

    def load(self):
        self.loads += 1
        self.loaded = True

    def decode(self, pcm: bytes) -> Transcript:
        self.load()
        self.decoded.append(len(pcm))
        n = len(pcm) // 6400
        words = " ".join(["word"] * n)
        return transcript_of(words, [f" word" for _ in range(n)], [0.2 * i for i in range(n)], [0.1] * n,
                             [-0.1] * n)


class FailingScribe:
    """Reads `before` frames, then fails as Scribe would."""
    name = "elevenlabs/scribe_v3_live"
    partials = True
    word_timings = True
    takes_keyterms = True
    silence_s = 0.5
    keyterms = ["ocean noise"]

    def __init__(self, before: int = 10, error: Exception | None = None, connect: bool = True,
                 delay: float = 0.0):
        self.before = before
        self.error = error or elevenlabs.ScribeFailed("scribe: the socket closed before the words (closed)")
        self.connect = connect
        self.delay = delay
        self.calls = 0

    async def transcribe(self, audio, on_partial, timings=False, keyterms=None, connected=None):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.connect and connected is not None:
            connected.set()
        n = 0
        async for _ in audio:
            n += 1
            if n >= self.before:
                break
        raise self.error


class GoodScribe(FailingScribe):
    async def transcribe(self, audio, on_partial, timings=False, keyterms=None, connected=None):
        self.calls += 1
        connected.set()
        async for _ in audio:
            pass
        await on_partial("Turn on the light")
        return Transcript("Turn on the light.", end_of_speech=1.0, words_end_s=1.2)


async def hear(stt, frames, pace=0.0, **kw):
    partials: list[str] = []

    async def on_partial(t):
        partials.append(t)
    src = Source(frames, pace)
    tr = await asyncio.wait_for(stt.transcribe(src, on_partial, **kw), 10)
    return tr, partials, src


def fallback(primary, engine=None, **kw):
    engine = engine or FakeEngine()
    return FallbackSTT(primary, LocalSTT(engine, partial_s=0.4), breaker=_Breaker(), **kw), engine


async def test_a_scribe_failure_is_heard_by_the_local_engine_from_the_start():
    stt, engine = fallback(FailingScribe(before=30))
    frames = speech(100, quiet_frames=40)
    tr, partials, src = await hear(stt, frames)
    assert tr.engine == "local/fake-parakeet" and "socket closed" in tr.fallback
    assert tr.text.startswith("word") and tr.words and tr.words[0].text == "word"
    # the local engine heard the whole of it, the 30 frames Scribe read included: its last decode has them all up
    # to its end of speech (QUIET_S of silence after the tone)
    assert engine.decoded[-1] >= (5 + 100) * FRAME
    assert partials and all(p.startswith("word") for p in partials)
    assert tr.end_of_speech is not None and src.closed


async def test_after_a_failure_scribe_is_skipped_for_a_while():
    primary = FailingScribe()
    stt, engine = fallback(primary)
    await hear(stt, speech(30, quiet_frames=40))
    tr, _, _ = await hear(stt, speech(30, quiet_frames=40))
    assert primary.calls == 1                         # the second turn went straight to the local engine
    assert tr.engine == engine.name and tr.fallback.startswith("scribe skipped after ScribeFailed")
    stt.breaker.until = 0                             # the breaker's time is over: Scribe is tried again
    await hear(stt, speech(30, quiet_frames=40))
    assert primary.calls == 2


async def test_a_sessions_own_error_keeps_the_next_turn_on_scribe():
    primary = FailingScribe(error=elevenlabs.ScribeFailed("scribe: insufficient_audio_activity: x", transient=True))
    stt, engine = fallback(primary)
    tr, _, _ = await hear(stt, speech(30, quiet_frames=40))
    assert tr.engine == engine.name and "insufficient_audio_activity" in tr.fallback
    assert not stt.breaker.is_open()
    await hear(stt, speech(30, quiet_frames=40))
    assert primary.calls == 2


async def test_scribe_that_works_is_the_engine_and_the_model_is_never_loaded():
    stt, engine = fallback(GoodScribe())
    tr, partials, src = await hear(stt, speech(30, quiet_frames=10))
    assert tr.text == "Turn on the light." and tr.engine == "elevenlabs/scribe_v3_live" and tr.fallback == ""
    assert engine.loads == 0 and partials == ["Turn on the light"] and src.closed
    # the wrapper is Scribe to the brain: its flags and settings
    assert stt.name == "elevenlabs/scribe_v3_live" and stt.partials and stt.takes_keyterms
    assert stt.silence_s == 0.5 and stt.keyterms == ["ocean noise"]


async def test_a_slow_connection_loads_the_local_model_in_case():
    stt, engine = fallback(FailingScribe(connect=False, delay=0.2, error=asyncio.TimeoutError()), warm_s=0.05)
    tr, _, _ = await hear(stt, speech(30, quiet_frames=40))
    assert tr.fallback == "timeout" and engine.loads >= 1
    stt2, engine2 = fallback(GoodScribe(), warm_s=0.05)
    await hear(stt2, speech(30, quiet_frames=10))
    assert engine2.loads == 0                         # connected in time: nothing loaded


async def test_a_cancelled_turn_is_not_a_fallback():
    class Hangs(FailingScribe):
        async def transcribe(self, audio, on_partial, **kw):
            await asyncio.Event().wait()
    stt, engine = fallback(Hangs())
    task = asyncio.ensure_future(hear(stt, speech(30)))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not stt.breaker.is_open() and engine.loads == 0


async def test_the_local_engine_stops_reading_at_the_end_of_speech():
    """The rest of the turn's audio stays unread, for a second listen (chain._Resumable)."""
    frames = speech(50, quiet_frames=200)
    tr, partials, src = await hear(LocalSTT(FakeEngine(), partial_s=0.4), frames)
    quiet = int(local.QUIET_S / 0.02)
    assert src.read <= 5 + 50 + 4 + quiet + 1 and tr.text.startswith("word")
    assert partials


async def test_unchanged_words_end_it_when_the_room_is_never_quiet():
    class Same(FakeEngine):
        def decode(self, pcm):
            self.decoded.append(len(pcm))
            return transcript_of("ocean", [" ocean"], [0.1], [0.3], [-0.2])
    frames = speech(300)                              # 6 s the VAD calls speech throughout
    tr, partials, src = await hear(LocalSTT(Same(), partial_s=0.2, same_text_s=1.0), frames, pace=0.003)
    assert tr.text == "ocean" and partials == ["ocean"] and src.read < 150


async def test_nothing_heard_is_no_words():
    engine = FakeEngine()
    tr, partials, _ = await hear(LocalSTT(engine), [SILENT] * 50)
    assert tr.text == "" and partials == [] and engine.decoded == []


def test_the_recognizers_pieces_become_words():
    tr = transcript_of(" Ask not what", [" A", "sk", " not", " what"], [0.0, 0.24, 0.4, 0.64],
                       [0.24, 0.16, 0.24, 0.16], [-0.5, -0.25, -0.1, -0.2])
    assert [w.text for w in tr.words] == ["Ask", "not", "what"]
    assert tr.words[0].logprob == pytest.approx(-0.75)
    assert tr.words_end_s == pytest.approx(0.8) and tr.text == "Ask not what"
    assert transcript_of("", [], [], [], []).words_end_s is None


async def test_the_chain_brain_meters_the_engine_that_heard_it():
    stt, engine = fallback(FailingScribe(before=5))
    brain = ChainBrain("a", "", llm=None, stt=stt, tts=None)
    meters: list[dict] = []

    async def partial(t):
        pass
    tr = await brain._transcribe(meters, Source(speech(30, quiet_frames=40)), partial, keyterms=["snooze"])
    assert tr.engine == engine.name
    assert meters[0]["model"] == engine.name and "socket closed" in meters[0]["fallback"]
    assert meters[0]["keyterms"] is False and meters[0]["seconds"] > 0
    # the turn's cost: the local engine is free, not an unknown model
    assert Prices().price("stt_per_hour", local.ENGINE) == 0.0


async def test_scribe_raises_when_it_cant_connect(monkeypatch):
    class Never:
        def ws_connect(self, url, **kw):
            return asyncio.Event().wait()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False
    monkeypatch.setattr(elevenlabs, "_key", lambda: "k")
    monkeypatch.setattr(elevenlabs, "CONNECT_S", 0.05)
    monkeypatch.setattr(elevenlabs.aiohttp, "ClientSession", lambda: Never())

    async def on_partial(t):
        pass
    with pytest.raises(asyncio.TimeoutError):
        await elevenlabs.ScribeRealtimeSTT().transcribe(Source(speech(10)), on_partial)


def test_no_model_is_scribe_alone(monkeypatch, tmp_path):
    from homespeak.voice.brains.factory import make_stt
    monkeypatch.setenv("HOMESPEAK_STT_FALLBACK_MODEL", str(tmp_path))
    assert isinstance(make_stt({"vendor": "elevenlabs"}), elevenlabs.ScribeRealtimeSTT)
    for n in local.FILES:
        (tmp_path / n).write_bytes(b"")
    pytest.importorskip("sherpa_onnx")
    assert isinstance(make_stt({"vendor": "elevenlabs"}), FallbackSTT)
    assert isinstance(make_stt({"vendor": "elevenlabs", "fallback": False}), elevenlabs.ScribeRealtimeSTT)


@pytest.mark.skipif(not local.installed(), reason="the fallback model isn't installed (homespeak stt fetch-model)")
async def test_the_real_model_decodes():
    """Where the model is installed (HOMESPEAK_STT_FALLBACK_MODEL): it loads and decodes a tone without failing."""
    pytest.importorskip("sherpa_onnx")
    tr, _, _ = await hear(LocalSTT(local.Parakeet()), speech(50, quiet_frames=40))
    assert isinstance(tr.text, str)


async def test_a_click_before_the_request_does_not_end_it():
    """agy on #231: a click (or the wake word's end) then quiet is not the end when it holds no words: listen on."""
    class Words(FakeEngine):
        def decode(self, pcm):
            self.decoded.append(len(pcm))
            if len(pcm) < 60 * FRAME:                 # only the click and its quiet so far
                return transcript_of("", [], [], [], [])
            return super().decode(pcm)
    frames = [SILENT] * 5 + [tone(0)] + [SILENT] * 40 + [tone(i) for i in range(40)] + [SILENT] * 40
    tr, _, src = await hear(LocalSTT(Words(), partial_s=0.4), frames)
    assert tr.text.startswith("word") and src.read > 5 + 1 + 40 + 40


async def test_a_scribe_that_stops_early_still_closes_the_source():
    """agy on #231: Scribe returns while a read of the next frame has already come in; the source is closed."""
    class Early(GoodScribe):
        async def transcribe(self, audio, on_partial, timings=False, keyterms=None, connected=None):
            connected.set()
            it = audio.__aiter__()
            await it.__anext__()
            reader = asyncio.ensure_future(it.__anext__())
            await asyncio.sleep(0.01)                 # that read comes in...
            reader.cancel()                           # ...and is cancelled, as Scribe cancels its sender
            await asyncio.sleep(0)
            return Transcript("Hi.")
    stt, _ = fallback(Early())
    tr, _, src = await hear(stt, speech(30))
    assert tr.text == "Hi." and src.closed and src.read < 10


async def test_the_brains_own_partial_failing_is_not_scribe_failing():
    class Partials(GoodScribe):
        async def transcribe(self, audio, on_partial, timings=False, keyterms=None, connected=None):
            connected.set()
            await on_partial("Turn")
            return Transcript("Turn.")
    stt, engine = fallback(Partials())

    async def gone(t):
        raise ConnectionResetError("the page went away")
    with pytest.raises(ConnectionResetError):
        await stt.transcribe(Source(speech(10)), gone)
    assert not stt.breaker.is_open() and engine.loads == 0


async def test_a_cancelled_turn_stops_the_local_engine():
    """agy on #231: cancelled while it waits for a partial decode, it stops; it doesn't decode again and answer."""
    import threading

    gate = threading.Event()

    started = threading.Event()

    class Slow(FakeEngine):
        def decode(self, pcm):
            started.set()                             # a decode is running: the turn waits on it
            gate.wait(5)
            return super().decode(pcm)
    engine = Slow()
    task = asyncio.ensure_future(hear(LocalSTT(engine, partial_s=0.2), speech(30, quiet_frames=40)))
    for _ in range(400):
        await asyncio.sleep(0.005)
        if started.is_set() or task.done():
            break
    assert started.is_set()
    await asyncio.sleep(0.02)
    task.cancel()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    assert len(engine.decoded) <= 1
