# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Local speech only for test traffic (D155): a flagged turn, a device in test mode, or the environment is heard by
Parakeet and spoken by Supertonic, and ElevenLabs' speech refuses to run. Scripted voices only."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.brains.llm import ScriptedLLM
from homespeak.voice.devices.hub import Hub
from homespeak.voice.speech import mode
from homespeak.voice.speech.elevenlabs import ElevenLabsTTS, ScribeBatchSTT, ScribeRealtimeSTT
from homespeak.voice.speech.fallback import _Breaker
from homespeak.voice.speech.fake import FakeSTT
from homespeak.voice.speech.fish import FishTTS
from homespeak.voice.speech.tts_fallback import FallbackTTS
from homespeak.voice.turnlog.cost import Prices
from homespeak.voice.turnlog.store import TurnLog

from test_chain_and_hub import DONE, connect, feed, speech_frame, text
from test_device_say import core_api  # noqa: F401  (a fixture)
from test_stt_fallback import GoodScribe, fallback, hear, speech
from test_tts_fallback import Local, Primary, say


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv(mode.ENV, raising=False)


# -- the switch ---------------------------------------------------------------------------------------------------

async def test_off_by_default_and_on_within_the_block_and_its_tasks():
    assert mode.local_only() == ""
    with mode.local_speech("requested"):
        assert mode.local_only() == "requested"

        async def inner():
            return mode.local_only()
        assert await asyncio.create_task(inner()) == "requested"      # asyncio copies the context
    assert mode.local_only() == ""
    with mode.local_speech(""):
        assert mode.local_only() == ""

    async def child():
        return mode.local_only()
    assert await mode.task(child(), "test mode") == "test mode"
    assert mode.local_only() == ""                                    # only in the task it started
    assert await mode.task(child()) == ""


def test_the_environment_turns_it_on(monkeypatch):
    monkeypatch.setenv(mode.ENV, "1")
    assert mode.local_only() == "the environment"
    monkeypatch.setenv(mode.ENV, "0")
    assert mode.local_only() == ""


# -- the voices -----------------------------------------------------------------------------------------------------

async def test_the_tts_fallback_goes_straight_to_the_local_voice():
    p, loc = Primary(), Local()
    b = _Breaker()
    with mode.local_speech("requested"):
        pcm, meter = await say(FallbackTTS(p, loc, breaker=b))
    assert p.calls == [] and loc.said == ["The kettle timer is set."]
    assert meter["model"] == "local/fake-supertonic" and meter["fallback"] == "local speech only (requested)"
    assert not b.is_open()                          # not a failure: ElevenLabs is tried again once it's off
    _, meter = await say(FallbackTTS(p, loc, breaker=b))
    assert len(p.calls) == 1 and meter["model"] == "elevenlabs/eleven_flash_v2_5"


async def test_the_stt_fallback_goes_straight_to_the_local_engine():
    primary = GoodScribe()
    stt, engine = fallback(primary)
    with mode.local_speech("test mode"):
        tr, _, src = await hear(stt, speech(30, quiet_frames=40))
    assert primary.calls == 0 and tr.engine == engine.name
    assert tr.fallback == "local speech only (test mode)" and src.closed
    assert not stt.breaker.is_open()
    tr, _, _ = await hear(stt, speech(30, quiet_frames=10))
    assert primary.calls == 1 and tr.engine == "elevenlabs/scribe_v3_live"


async def test_elevenlabs_scribe_and_fish_refuse(monkeypatch):
    async def on_partial(t):
        pass

    async def audio():
        yield b"\x00" * 640
    with mode.local_speech("requested"):
        with pytest.raises(mode.LocalOnly, match="ElevenLabs text to speech"):
            [c async for c in ElevenLabsTTS(voice="v1").synthesize("hi")]
        with pytest.raises(mode.LocalOnly, match="Scribe"):
            await ScribeBatchSTT().transcribe(audio(), on_partial)
        with pytest.raises(mode.LocalOnly, match="Scribe"):
            await ScribeRealtimeSTT().transcribe(audio(), on_partial)
        monkeypatch.setattr("homespeak.voice.speech.fish.key", lambda name: "k")
        with pytest.raises(mode.LocalOnly, match="Fish"):
            await say(FishTTS("rocky"))
        # a Fish voice with the local voice behind its fallback says it locally, never asking Fish
        _, meter = await say(FishTTS("rocky", fallback=FallbackTTS(Primary(), Local(), breaker=_Breaker())))
        assert meter["model"] == "local/fake-supertonic"


# -- the hub: a flagged typed command, and a device in test mode ---------------------------------------------------

def _hub(cfg, services, toolset, responses, primary=None, loc=None):
    primary, loc = primary or Primary(), loc or Local()
    brain = ChainBrain("test", "S", ScriptedLLM(responses), FakeSTT("what time is it"),
                       FallbackTTS(primary, loc, breaker=_Breaker()))
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    hub._tts = lambda name: FallbackTTS(primary, loc, breaker=_Breaker())
    return hub, primary, loc


async def test_a_flagged_typed_command_is_spoken_locally_and_costs_nothing(cfg, services, toolset):
    hub, primary, loc = _hub(cfg, services, toolset, [[text("It's noon."), DONE], [text("It's noon."), DONE]])
    await connect(hub)
    out = await asyncio.wait_for(hub.text_turn("voice-left", "what time is it", local_speech=True), 5)
    assert out["reply"] == "It's noon." and out["local_speech"] == "requested"
    assert primary.calls == [] and loc.said == ["It's noon."]
    rec = hub.turnlog.recent(1)[0]
    assert rec.wake["local_speech"] == "requested"
    tts = rec.usage["tts"]
    assert tts[0]["model"] == "local/fake-supertonic" and "local speech only" in tts[0]["fallback"]
    assert Prices().price("tts_per_1k_chars", tts[0]["model"]) == 0.0
    # the next one, not flagged, goes to ElevenLabs
    out = await asyncio.wait_for(hub.text_turn("voice-left", "what time is it"), 5)
    assert out["local_speech"] == "" and len(primary.calls) == 1
    assert "local_speech" not in hub.turnlog.recent(1)[0].wake


async def test_test_mode_makes_spoken_and_typed_turns_local_until_it_ends(cfg, services, toolset):
    hub, primary, loc = _hub(cfg, services, toolset, [[text("It's noon."), DONE]] * 3)
    sat, link = await connect(hub)
    until = hub.set_test_mode("voice-left", 30)
    assert 29 * 60 < until - time.time() <= 30 * 60 and hub.test_mode_until("voice-left") == until
    assert hub.test_mode_until("voice-right") == 0.0
    # a spoken turn
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)
    sat.turn.queue.put_nowait(None)                 # the fake STT hears until the audio ends
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    rec = hub.turnlog.recent(1)[0]
    assert rec.wake["local_speech"] == "test mode" and rec.usage["tts"][0]["model"] == "local/fake-supertonic"
    # a typed one
    out = await asyncio.wait_for(hub.text_turn("voice-left", "what time is it"), 5)
    assert out["local_speech"] == "test mode"
    assert primary.calls == [] and len(loc.said) == 2
    # it ends by itself
    hub.test_mode["voice-left"] = time.time() - 1
    assert hub.test_mode_until("voice-left") == 0.0 and "voice-left" not in hub.test_mode
    out = await asyncio.wait_for(hub.text_turn("voice-left", "what time is it"), 5)
    assert out["local_speech"] == "" and len(primary.calls) == 1


def test_test_mode_is_at_most_two_hours_and_zero_turns_it_off(cfg, services, toolset):
    hub, _, _ = _hub(cfg, services, toolset, [])
    until = hub.set_test_mode("voice-left", 600)
    assert until - time.time() <= mode.TEST_MODE_MAX_MIN * 60 + 1
    assert hub.set_test_mode("voice-left", 0) == 0.0 and hub.test_mode_until("voice-left") == 0.0


async def test_an_announcement_in_test_mode_is_said_locally(cfg, services, toolset):
    hub, primary, loc = _hub(cfg, services, toolset, [])
    sat, _ = await connect(hub)
    hub.set_test_mode("voice-left", 10)
    await hub.speak_unprompted(sat, "Reminder: water the plants.", wake={"reminder": True})
    assert primary.calls == [] and loc.said == ["Reminder: water the plants."]
    rec = hub.turnlog.recent(1)[0]
    assert rec.wake["local_speech"] == "test mode" and rec.usage["tts"][0]["model"] == "local/fake-supertonic"
    hub.set_test_mode("voice-left", 0)
    await hub.speak_unprompted(sat, "Reminder: feed the cat.")
    assert len(primary.calls) == 1


# -- the endpoints -------------------------------------------------------------------------------------------------

async def test_the_voice_engines_endpoints(cfg, services, toolset, aiohttp_client):
    from homespeak.voice import control

    hub, primary, loc = _hub(cfg, services, toolset, [[text("Hi."), DONE]])
    await connect(hub)
    client = await aiohttp_client(control.control_app(SimpleNamespace(hub=hub, cfg=cfg), lambda: None, "ctl"))
    auth = {"Authorization": "Bearer ctl"}
    r = await client.post("/devices/voice-left/say", json={"text": "hello", "local_speech": True}, headers=auth)
    assert r.status == 200 and (await r.json())["local_speech"] == "requested" and primary.calls == []
    r = await client.post("/devices/voice-left/test-mode", json={"minutes": 120, "by": "api:ci"}, headers=auth)
    body = await r.json()
    assert r.status == 200 and body["ok"] and body["test_mode_until"] > time.time() + 119 * 60
    assert body["max_minutes"] == mode.TEST_MODE_MAX_MIN and hub.test_mode_until("voice-left")
    r = await client.post("/devices/voice-left/test-mode", json={"minutes": 0}, headers=auth)
    assert (await r.json())["test_mode_until"] == 0 and not hub.test_mode_until("voice-left")
    for bad in ({"minutes": 121}, {"minutes": -1}, {"minutes": "60"}, {"minutes": True}, {}, []):
        r = await client.post("/devices/voice-left/test-mode", json=bad, headers=auth)
        assert r.status == 400, bad
    r = await client.post("/devices/nobody/test-mode", json={"minutes": 5}, headers=auth)
    assert r.status == 404
    r = await client.post("/devices/voice-left/test-mode", json={"minutes": 5})
    assert r.status == 401


async def test_cores_test_mode_needs_a_person_or_a_whole_api_token(core_api):  # noqa: F811
    api, tokens, calls = core_api
    for name in ("agents", "screens"):
        r = await api.post("/api/devices/voice-left/test-mode", json={"minutes": 5},
                           headers={"Authorization": f"Bearer {tokens[name]}"})
        assert r.status == 403, name
    r = await api.post("/api/devices/voice-left/test-mode", json={"minutes": 5}, headers={"X-Homespeak": "1"})
    assert r.status == 401
    assert calls == []
    auth = {"Authorization": f"Bearer {tokens['whole']}"}
    r = await api.post("/api/devices/voice-left/test-mode", json={"minutes": 5}, headers=auth)
    assert r.status == 200
    assert calls == [("POST", "/devices/voice-left/test-mode", {"minutes": 5, "by": "api:ci"})]
    assert (await api.post("/api/devices/hall-screen/test-mode", json={"minutes": 5}, headers=auth)).status == 409
    assert (await api.post("/api/devices/nobody/test-mode", json={"minutes": 5}, headers=auth)).status == 404


async def test_cores_say_passes_the_flag_on(core_api):  # noqa: F811
    api, tokens, calls = core_api
    auth = {"Authorization": f"Bearer {tokens['whole']}"}
    await api.post("/api/devices/voice-left/say", json={"text": "hi", "local_speech": True}, headers=auth)
    await api.post("/api/devices/voice-left/say", json={"text": "hi", "local_speech": "yes"}, headers=auth)
    assert calls == [("POST", "/devices/voice-left/say", {"text": "hi", "by": "api:ci", "local_speech": True}),
                     ("POST", "/devices/voice-left/say", {"text": "hi", "by": "api:ci"})]


# -- web chat ------------------------------------------------------------------------------------------------------

async def test_a_web_chat_turn_under_the_flag_is_logged_as_local(cfg, services, toolset):
    from homespeak.voice.webchat import WebChat
    from test_webchat import Sink

    hub, _, _ = _hub(cfg, services, toolset, [[text("Noon."), DONE], [text("Noon."), DONE]])
    chat = WebChat(hub)
    with mode.local_speech("requested"):
        await chat.run(Sink(), user="admin", agent=None, conversation="c1", text="what time is it")
    assert hub.turnlog.recent(1)[0].wake["local_speech"] == "requested"
    await chat.run(Sink(), user="admin", agent=None, conversation="c1", text="what time is it")
    assert "local_speech" not in hub.turnlog.recent(1)[0].wake


async def test_a_spoken_turn_in_test_mode_is_heard_by_the_local_engine(cfg, services, toolset):
    """The hub starts the turn's task with local speech only in its context: the STT the brain calls sees it."""
    primary = GoodScribe()
    stt, engine = fallback(primary)
    brain = ChainBrain("test", "S", ScriptedLLM([[text("Noon."), DONE]]), stt,
                       FallbackTTS(Primary(), Local(), breaker=_Breaker()))
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    sat, _ = await connect(hub)
    hub.set_test_mode("voice-left", 5)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 30)
    sat.turn and sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 5)
    rec = hub.turnlog.recent(1)[0]
    assert primary.calls == 0 and engine.decoded
    stt_use = rec.usage["stt"][0]
    assert stt_use["model"] == engine.name and stt_use["fallback"] == "local speech only (test mode)"


# -- review fixes: the flag stays with its own turn -----------------------------------------------------------------

async def test_a_task_started_with_no_reason_never_inherits_the_flag():
    async def child():
        return mode.local_only()
    with mode.local_speech("requested"):
        assert await mode.task(child()) == ""                 # another device's alert started by a flagged turn
        with mode.local_speech(""):
            assert mode.local_only() == ""                    # an announcement on a device not in test mode
        assert mode.local_only() == "requested"


async def test_a_flagged_turn_never_makes_another_turn_local(cfg, services, toolset):
    """The hub asks only the turn's own wake and the device's test mode, never the task that started it."""
    hub, primary, loc = _hub(cfg, services, toolset, [])
    sat, _ = await connect(hub)
    with mode.local_speech("requested"):                      # e.g. a flagged typed turn's end firing a timer
        assert hub.local_speech_for("voice-left") == ""
        await hub.speak_unprompted(sat, "Good morning.", wake={"morning_brief": True})
    assert primary.calls and loc.said == []
    assert "local_speech" not in hub.turnlog.recent(1)[0].wake


async def test_the_environment_is_logged_on_device_turns(cfg, services, toolset, monkeypatch):
    monkeypatch.setenv(mode.ENV, "1")
    hub, primary, loc = _hub(cfg, services, toolset, [[text("Noon."), DONE]])
    await connect(hub)
    out = await asyncio.wait_for(hub.text_turn("voice-left", "what time is it"), 5)
    assert out["local_speech"] == "the environment" and primary.calls == []
    assert hub.turnlog.recent(1)[0].wake["local_speech"] == "the environment"


async def test_a_refused_paid_voice_is_billed_as_nothing(monkeypatch):
    from homespeak.voice.speech.base import tts_usage

    tts = ElevenLabsTTS(voice="v1")
    with mode.local_speech("requested"):
        with pytest.raises(mode.LocalOnly):
            [c async for c in tts.synthesize("hello there")]
        u = tts_usage(tts, "hello there")
        assert u["model"] == "local/none" and "local speech only (requested)" in u["fallback"]
        assert Prices().price("tts_per_1k_chars", u["model"]) == 0.0
        assert tts_usage(tts, "hi", used="local/supertonic-3")["model"] == "local/supertonic-3"
    assert tts_usage(tts, "hi")["model"].startswith("elevenlabs/")


async def test_a_timer_announcement_in_test_mode_is_logged_as_local(cfg, services, toolset):
    hub, primary, loc = _hub(cfg, services, toolset, [])
    sat, _ = await connect(hub)
    hub.set_test_mode("voice-left", 10)
    at = SimpleNamespace(sat=sat, wake={"alert": True, "local_speech": "test mode"}, cancelled=asyncio.Event(),
                         phase="alert", number=1)
    hub._send_speaker = lambda *a, **k: asyncio.sleep(0)
    with mode.local_speech("test mode"):
        await hub._announce(at, "The tea timer is done.")
    rec = next(r for r in hub.turnlog.recent(5) if r.reply == "The tea timer is done.")
    assert rec.wake["local_speech"] == "test mode" and rec.usage["tts"][0]["model"] == "local/fake-supertonic"
    assert primary.calls == []
