# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The local text to speech fallback (D154): ElevenLabs failing hands the line to the local voice. Scripted voices
only; the real model's test runs only where it is installed."""
from __future__ import annotations

import asyncio
import logging
import time

import aiohttp
import numpy as np
import pytest

from homespeak.voice.brains import factory
from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.devices.hub import Hub
from homespeak.voice.speech import local_tts
from homespeak.voice.speech.fallback import _Breaker
from homespeak.voice.speech.fish import FishTTS
from homespeak.voice.speech.local_tts import LocalTTS, resample, sentences
from homespeak.voice.speech.tts_fallback import NETWORK_S, QUOTA_S, FallbackTTS, classify
from homespeak.voice.turnlog.cost import Prices
from homespeak.voice.turnlog.store import TurnLog

from test_chain_and_hub import DONE, ScriptedLLM, connect, feed, speech_frame, text, tool

CHUNK = b"\x01\x00" * 1600          # 100 ms of 16 kHz PCM16


class Primary:
    """An ElevenLabs-like voice: `fail` is raised before any audio (or after `after` chunks), `hang` never answers."""
    name = "elevenlabs/eleven_flash_v2_5"
    takes_context = True
    takes_language = True
    tags = False

    def __init__(self, fail: BaseException | None = None, after: int = 0, hang: bool = False, chunks: int = 3):
        self.fail, self.after, self.hang, self.chunks = fail, after, hang, chunks
        self.calls: list[dict] = []
        self.closed = 0

    def billed_model(self, language=None):
        return self.name

    async def synthesize(self, text, **kw):
        self.calls.append({"text": text, **kw})
        try:
            if self.hang:
                await asyncio.sleep(30)
            for i in range(self.chunks):
                if self.fail is not None and i == self.after:
                    raise self.fail
                yield CHUNK
        finally:
            self.closed += 1


class Local:
    name = "local/fake-supertonic"

    def __init__(self, fail: BaseException | None = None):
        self.said: list[str] = []
        self.fail = fail

    async def synthesize(self, text, **kw):
        self.said.append(text)
        if self.fail is not None:
            raise self.fail
        yield b"\x02\x00" * 1600
        yield b"\x02\x00" * 1600


async def say(tts, line="The kettle timer is set.", **kw):
    meter: dict = {}
    pcm = b"".join([c async for c in tts.synthesize(line, meter=meter, **kw)])
    return pcm, meter


QUOTA = RuntimeError('tts 401: {"detail":{"status":"quota_exceeded","message":"This request exceeds your quota"}}')


# -- when it falls back, and for how long ---------------------------------------------------------------------------

async def test_a_quota_error_is_said_by_the_local_voice_and_skips_elevenlabs_for_15_minutes():
    b = _Breaker()
    p, loc = Primary(fail=QUOTA), Local()
    pcm, meter = await say(FallbackTTS(p, loc, breaker=b))
    assert pcm == b"\x02\x00" * 3200                                   # the local voice, all of it
    assert loc.said == ["The kettle timer is set."]
    assert meter["model"] == "local/fake-supertonic"
    assert "quota_exceeded" in meter["fallback"]
    assert b.is_open() and 890 < b.until - time.monotonic() <= QUOTA_S
    assert p.closed == 1                                               # the request was closed, not left open


async def test_a_bad_or_missing_key_counts_as_the_quota():
    for e in (RuntimeError('tts 401: {"detail":{"status":"invalid_api_key"}}'),
              RuntimeError("ELEVENLABS_API_KEY is not set"), RuntimeError("tts 403: forbidden")):
        assert classify(e)[1] == QUOTA_S


def test_a_request_error_that_mentions_a_setting_is_not_a_key_error():
    assert classify(RuntimeError('tts 400: {"detail":"voice_settings.style is not set"}'))[1] is None


async def test_a_network_error_falls_back_for_60_seconds():
    b = _Breaker()
    loc = Local()
    pcm, meter = await say(FallbackTTS(Primary(fail=aiohttp.ClientConnectionError("Cannot connect to host")), loc,
                                       breaker=b))
    assert pcm and loc.said
    assert meter["model"] == loc.name and "ClientConnectionError" in meter["fallback"]
    assert b.is_open() and 55 < b.until - time.monotonic() <= NETWORK_S
    for e in (OSError("Network is unreachable"), aiohttp.ServerDisconnectedError(), RuntimeError("tts 503: busy"),
              RuntimeError("tts 429: too many")):
        assert classify(e)[1] == NETWORK_S


async def test_no_audio_within_the_deadline_is_a_timeout():
    b = _Breaker()
    p, loc = Primary(hang=True), Local()
    t0 = time.monotonic()
    pcm, meter = await say(FallbackTTS(p, loc, first_audio_s=0.05, breaker=b))
    assert time.monotonic() - t0 < 1.0                                 # it didn't wait for ElevenLabs' 30 s
    assert pcm and meter["model"] == loc.name
    assert meter["fallback"] == "no audio after 0.1 s"
    assert b.is_open() and b.until - time.monotonic() <= NETWORK_S
    assert p.closed == 1                                               # the hung request was cancelled


async def test_a_bad_request_is_said_locally_but_skips_nothing():
    b = _Breaker()
    pcm, meter = await say(FallbackTTS(Primary(fail=RuntimeError("tts 400: text too long")), Local(), breaker=b))
    assert meter["model"] == "local/fake-supertonic"
    assert not b.is_open()


async def test_while_skipped_elevenlabs_is_not_asked_and_after_the_window_it_is_again():
    b = _Breaker()
    loc = Local()
    bad = Primary(fail=QUOTA)
    await say(FallbackTTS(bad, loc, breaker=b))
    _, meter = await say(FallbackTTS(bad, loc, breaker=b))
    assert len(bad.calls) == 1                                         # skipped: never asked the second time
    assert meter["fallback"].startswith("elevenlabs skipped after RuntimeError: tts 401")
    b.until = time.monotonic() - 1                                     # the 15 minutes are over
    good = Primary()
    pcm, meter = await say(FallbackTTS(good, loc, breaker=b))
    assert len(good.calls) == 1 and pcm == CHUNK * 3
    assert meter == {"model": "elevenlabs/eleven_flash_v2_5"}          # ElevenLabs spoke: no fallback noted
    assert len(loc.said) == 2


async def test_a_failure_after_audio_played_is_raised_not_repeated():
    b = _Breaker()
    loc = Local()
    tts = FallbackTTS(Primary(fail=aiohttp.ClientPayloadError("cut"), after=1), loc, breaker=b)
    got = []
    with pytest.raises(aiohttp.ClientPayloadError):
        async for c in tts.synthesize("A long line.", meter={}):
            got.append(c)
    assert got == [CHUNK]                                              # the start played once; nothing said again
    assert loc.said == []
    assert b.is_open()                                                 # the next line goes to the local voice


async def test_the_local_voice_failing_too_is_raised():
    with pytest.raises(RuntimeError, match="no model"):
        await say(FallbackTTS(Primary(fail=QUOTA), Local(fail=RuntimeError("no model")), breaker=_Breaker()))


async def test_the_wrapper_passes_the_primarys_settings_through():
    p = Primary()
    tts = FallbackTTS(p, Local(), breaker=_Breaker())
    assert tts.name == p.name and tts.takes_context and tts.takes_language and tts.tags is False
    assert tts.takes_meter
    await say(tts, "Hi.", previous_text="Before.", next_text="After.")
    assert p.calls[0] == {"text": "Hi.", "previous_text": "Before.", "next_text": "After."}


async def test_the_engine_used_is_logged(caplog):
    caplog.set_level(logging.INFO, logger="homespeak.voice.speech.tts_fallback")
    await say(FallbackTTS(Primary(fail=QUOTA), Local(), breaker=_Breaker()))
    msgs = [r.getMessage() for r in caplog.records]
    assert any("elevenlabs/eleven_flash_v2_5 failed (RuntimeError: tts 401" in m and "skipped for 900 s" in m
               for m in msgs)
    assert any(m.startswith("text to speech: local/fake-supertonic said 24 characters") and "first audio after" in m
               for m in msgs)


# -- in a turn ------------------------------------------------------------------------------------------------------

async def test_a_turn_out_of_quota_is_spoken_locally_with_one_timer_and_no_rerun(cfg, services, toolset):
    """The bench case (Jan 1 2027): the reply's voice out of quota after set_timer ran. Now the local voice says the
    reply: one timer, the fallback brain never asked, no error, and the turn log names the engine."""
    cfg.fallback_brain = "other"
    asked = {"fallback": 0}

    class Counting(ScriptedLLM):
        def stream(self, *a, **kw):
            asked["fallback"] += 1
            return super().stream(*a, **kw)

    class Heard(ChainBrain):
        async def run_turn(self, turn):
            turn.text = "set a five minute kettle timer"
            return await super().run_turn(turn)

    loc = Local()
    first = Heard("test", "S", ScriptedLLM([[tool("set_timer", {"minutes": 5, "label": "kettle"}), DONE],
                                            [text("Kettle timer set for 5 minutes."), DONE]]),
                  None, FallbackTTS(Primary(fail=QUOTA), loc, breaker=_Breaker()))
    other = ChainBrain("other", "S", Counting([[text("Done."), DONE]]), None, None)
    brains = {"test": first, "other": other}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(services.timers.list()) == 1
    assert asked["fallback"] == 0
    assert loc.said == ["Kettle timer set for 5 minutes."]
    types = link.types()
    assert "turn_error" not in types and "speaking" in types
    assert link.audio
    rec = next(r for r in hub.turnlog.recent(5) if r.reply == "Kettle timer set for 5 minutes.")
    assert not rec.error
    tts = rec.usage["tts"]
    assert tts and tts[0]["model"] == "local/fake-supertonic" and "quota_exceeded" in tts[0]["fallback"]


def test_the_local_voice_costs_nothing():
    assert Prices().price("tts_per_1k_chars", "local/supertonic-3") == 0.0


# -- how the voices are made ----------------------------------------------------------------------------------------

def test_make_tts_puts_the_local_voice_behind_elevenlabs_when_the_model_is_there(monkeypatch):
    monkeypatch.setattr(local_tts, "available", lambda: (True, ""))
    monkeypatch.setattr(local_tts, "shared", lambda: _FakeEngine())
    tts = factory.make_tts({"voice": "v1"})
    assert isinstance(tts, FallbackTTS) and tts.name == "elevenlabs/eleven_flash_v2_5"
    assert not isinstance(factory.make_tts({"voice": "v1", "local_fallback": False}), FallbackTTS)
    assert not isinstance(factory.make_tts({"voice": "v1"}, local_fallback=False), FallbackTTS)   # the preview
    fish = factory.make_tts({"vendor": "fish", "voice": "rocky", "fallback": {"voice": "v1"}})
    assert isinstance(fish, FishTTS) and isinstance(fish.fallback, FallbackTTS)
    fish = factory.make_tts({"vendor": "fish", "voice": "rocky", "local_fallback": False,
                             "fallback": {"voice": "v1"}})
    assert not isinstance(fish.fallback, FallbackTTS)                 # the Fish block's own setting counts
    monkeypatch.setattr(local_tts, "available", lambda: (False, "not installed"))
    assert not isinstance(factory.make_tts({"voice": "v1"}), FallbackTTS)


async def test_a_fish_voice_falling_back_says_when_the_local_voice_spoke(monkeypatch):
    monkeypatch.setattr("homespeak.voice.speech.fish.key", lambda name: "")       # no Fish key: its fallback
    fish = FishTTS("rocky", fallback=FallbackTTS(Primary(fail=QUOTA), Local(), breaker=_Breaker()))
    _, meter = await say(fish)
    assert meter["model"] == "local/fake-supertonic" and "quota_exceeded" in meter["fallback"]


# -- the local engine -----------------------------------------------------------------------------------------------

class _FakeEngine:
    name = "local/supertonic-3"
    loaded = True

    def __init__(self, sr=44100, delay=0.0):
        self.sr, self.delay = sr, delay
        self.spoken: list[str] = []
        self.made = 0

    def load(self):
        pass

    def speak(self, text, on_audio, stop=None):
        self.spoken.append(text)
        for s in sentences(text):
            if stop is not None and stop.is_set():
                return
            time.sleep(self.delay)
            t = np.arange(int(self.sr * 0.25)) / self.sr
            self.made += 1
            on_audio((0.08 * np.sin(2 * np.pi * 440 * t)).astype(np.float32), self.sr)


async def test_the_local_voice_gives_16khz_chunks_without_audio_tags():
    eng = _FakeEngine()
    pcm = b"".join([c async for c in LocalTTS(eng).synthesize("[laughs] Okay, it's set. The kettle is on.")])
    assert eng.spoken == ["Okay, it's set. The kettle is on."]
    assert len(pcm) == 2 * 2 * 4000                                    # two sentences of 0.25 s at 16 kHz, PCM16
    x = np.frombuffer(pcm, "<i2") / 32768
    assert 0.08 < float(np.sqrt(np.mean(x[2000:-2000] ** 2))) < 0.2     # held near its level, not left quiet


async def test_a_stopped_line_makes_no_more_sentences():
    """agy on #239: a "stop" during the first sentence of a long local line frees the engine after that sentence,
    not after the whole line (the next turn would wait for it)."""
    eng = _FakeEngine(delay=0.05)
    line = " ".join(f"This is sentence number {i} of the line." for i in range(6))
    gen = LocalTTS(eng).synthesize(line)
    await gen.__anext__()
    await gen.aclose()
    await asyncio.sleep(0.3)
    assert eng.made <= 2


def test_the_resampler_keeps_the_voice_band_and_drops_what_would_alias():
    sr = 44100
    t = np.arange(sr) / sr

    def level(f):
        y = resample(np.sin(2 * np.pi * f * t).astype(np.float32), sr, 16000)[2000:-2000]
        return 20 * np.log10(np.sqrt(np.mean(y ** 2)) / np.sqrt(0.5))
    assert len(resample(np.zeros(sr, np.float32), sr, 16000)) == 16000
    assert abs(level(1000)) < 0.1 and abs(level(6000)) < 0.5
    assert level(10000) < -50 and level(15000) < -50
    assert len(resample(np.zeros(22050, np.float32), 22050, 16000)) == 16000


def test_a_line_is_said_a_sentence_at_a_time():
    assert sentences('Okay. I set it for 3:30 PM. "Done!" she said. It is 3.30 now? Yes') == [
        'Okay. I set it for 3:30 PM. "Done!" she said.', "It is 3.30 now? Yes"]
    assert sentences("It's 72 degrees and sunny, with a high of 78. The kettle is on.") == [
        "It's 72 degrees and sunny, with a high of 78.", "The kettle is on."]


@pytest.mark.skipif(not local_tts.available()[0], reason="the local text to speech model isn't installed")
async def test_the_real_model_says_a_sentence():
    t0 = time.monotonic()
    pcm = b"".join([c async for c in LocalTTS().synthesize("Okay, I've set a timer for ten minutes.")])
    assert 1.5 < len(pcm) / 32000 < 5.0
    assert time.monotonic() - t0 < 10
