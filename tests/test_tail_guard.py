# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The device hearing itself, and sleep sounds that start with nothing said.

#142, Dec 22 at 23:17 on the Satellite1: "Play ocean sounds" was answered "Ocean sounds, all night." The follow-up
window then heard "All noise.", which nobody said. That was the reply's last syllables, still sounding when the
server's clock said the reply had played, plus the ocean holding the VAD open. Now the follow-up's pre-speech ring is
cleared when the window opens, and its first TAIL_GUARD_S of mic is dropped.

#143: "play white noise", "ocean sounds": the sound starting is the answer. A successful play_sound ends the
exchange with no second model round, nothing spoken and no follow-up window. #144: the default level is 6."""
import asyncio

import pytest

from homespeak.voice.brains.base import quiet_round
from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.brains.llm import ScriptedLLM
from homespeak.voice.devices.hub import Hub
from homespeak.voice.sounds.catalog import DEFAULT_VOLUME
from homespeak.voice.sounds.controller import DeviceSound
from homespeak.voice.speech.fake import FakeSTT, FakeTTS
from homespeak.voice.turnlog.store import TurnLog

from test_chain_and_hub import DONE, SILENCE, connect, feed, run_text_turn, speech_frame, text, tool


class HearingSTT(FakeSTT):
    """FakeSTT that keeps every frame it was given, exchange by exchange."""

    def __init__(self, text):
        super().__init__(text)
        self.heard: list[list[bytes]] = []

    async def transcribe(self, audio, on_partial):
        frames: list[bytes] = []
        self.heard.append(frames)

        async def keep():
            async for f in audio:
                frames.append(f)
                yield f
        return await super().transcribe(keep(), on_partial)


@pytest.fixture
def make_hub(cfg, services, toolset):
    def make(responses, stt_text="what time is it"):
        llm = ScriptedLLM(responses)
        stt = HearingSTT(stt_text)
        brain = ChainBrain("test", "S", llm, stt, FakeTTS())
        hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
        hub.llm, hub.stt = llm, stt
        return hub
    return make


async def follow_up(sat):
    for _ in range(300):
        if sat.turn and sat.turn.phase == "follow_up":
            return sat.turn
        await asyncio.sleep(0.01)
    raise AssertionError("no follow-up window")


def echo_frame():
    """The reply's tail as the mic hears it: loud enough for the VAD, and told apart from the words after it."""
    return speech_frame()[:-2] + b"\x01\x7f"


# ------------------------------------------------------------------ the tail guard (#142)
@pytest.mark.tail_guard
async def test_the_reply_tail_neither_opens_the_follow_up_nor_reaches_its_words(make_hub, monkeypatch, cfg):
    import homespeak.voice.devices.hub as hub_mod
    monkeypatch.setattr(hub_mod, "TAIL_GUARD_S", 0.3)
    cfg.turns.follow_up_seconds = 0.3                   # the tests' window: the guard comes on top of it
    hub = make_hub([[text("Ocean sounds, all night."), DONE], [text("Okay."), DONE]])
    sat, link = await connect(hub)
    at = await hub.start_turn(sat, tap=True)
    await feed(hub, sat, [speech_frame()] * 12)
    at.queue.put_nowait(None)
    at = await follow_up(sat)
    assert not at.ring                                  # what it held was the reply
    # the reply's echo tail, 200 ms of it, right as the window opens: neither speech nor pre-speech audio
    await feed(hub, sat, [echo_frame()] * 10, gap=0.02)
    assert at.phase == "follow_up" and not at.speech.is_set() and not at.ring
    await asyncio.sleep(0.15)                           # past the guard, and still in the window
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.sleep(0.02)
    assert at.phase in ("listening", "thinking", "speaking")
    at.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(hub.llm.requests) == 2
    heard = hub.stt.heard[1]                            # the follow-up's audio, as its STT got it
    assert heard and echo_frame() not in heard          # the words from their own start: no tail in front


@pytest.mark.tail_guard
async def test_noise_inside_the_guard_is_not_speech(make_hub, monkeypatch, cfg):
    import homespeak.voice.devices.hub as hub_mod
    monkeypatch.setattr(hub_mod, "TAIL_GUARD_S", 0.5)
    cfg.turns.follow_up_seconds = 0.4
    hub = make_hub([[text("It's 11:03 PM."), DONE]])
    sat, link = await connect(hub)
    at = await hub.start_turn(sat, tap=True)
    await feed(hub, sat, [speech_frame()] * 12)
    at.queue.put_nowait(None)
    at = await follow_up(sat)
    hub.turn_done.clear()
    await feed(hub, sat, [echo_frame()] * 15, gap=0.02)     # all inside the guard
    await asyncio.wait_for(hub.turn_done.wait(), 3)         # the window closes on its own: nothing opened it
    assert len(hub.llm.requests) == 1


@pytest.mark.tail_guard
def test_the_guard_default():
    import homespeak.voice.devices.hub as hub_mod
    assert hub_mod.TAIL_GUARD_S == 0.5


# ------------------------------------------------------------------ a started sound says nothing (#143)
def test_quiet_round():
    assert quiet_round([{"ok": True, "sound": "Ocean", "quiet": True}])
    assert not quiet_round([])
    assert not quiet_round([{"ok": True, "sound": "Ocean", "quiet": True}, {"ok": True}])
    assert not quiet_round([{"error": "offline", "quiet": True}])
    assert not quiet_round([{"ok": True, "quiet": "yes"}])


async def test_play_sound_ends_the_exchange_with_nothing_said(toolset, ctx, services, device_send):
    llm = ScriptedLLM([[tool("play_sound", {"sound": "ocean"}), DONE], [text("Ocean sounds, all night."), DONE]])
    tts = FakeTTS()
    brain = ChainBrain("test", "SYSTEM", llm, None, tts)
    events, added = await run_text_turn(brain, toolset, ctx, "play ocean sounds")
    assert len(llm.requests) == 1                       # no second round
    assert tts.spoken == []
    assert events[-1].kind == "reply_done" and events[-1].data == {"text": "", "quiet": True}
    assert [m["role"] for m in added] == ["user", "assistant", "tool"]
    assert added[-1]["result"]["ok"] and added[-1]["result"]["quiet"] is True
    assert {"t": "sound.play", "sound": "ocean"} in device_send.sent


async def test_a_sound_that_fails_is_still_answered(toolset, ctx, services):
    services.sounds.dev("voice-left").online = False
    llm = ScriptedLLM([[tool("play_sound", {"sound": "ocean"}), DONE], [text("The speaker is offline."), DONE]])
    tts = FakeTTS()
    brain = ChainBrain("test", "SYSTEM", llm, None, tts)
    events, added = await run_text_turn(brain, toolset, ctx, "play ocean sounds")
    assert len(llm.requests) == 2 and tts.spoken == ["The speaker is offline."]
    assert "quiet" not in events[-1].data


async def test_a_sound_with_another_tool_in_the_round_is_answered(toolset, ctx, services):
    llm = ScriptedLLM([[tool("play_sound", {"sound": "ocean"}, id="a"),
                        tool("ha_control", {"target": "my lamp", "action": "turn_off"}, id="b"), DONE],
                       [text("Lamp's off, and the ocean's on."), DONE]])
    tts = FakeTTS()
    brain = ChainBrain("test", "SYSTEM", llm, None, tts)
    events, _ = await run_text_turn(brain, toolset, ctx, "lamp off and play the ocean")
    assert len(llm.requests) == 2 and tts.spoken == ["Lamp's off, and the ocean's on."]


async def test_the_hub_ends_the_turn_after_a_started_sound(make_hub, device_send):
    hub = make_hub([[tool("play_sound", {"sound": "ocean"}), DONE], [text("Ocean sounds, all night."), DONE]],
                   stt_text="play ocean sounds")
    sat, link = await connect(hub)
    at = await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)
    at.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert sat.turn is None
    assert "reply_end" not in link.types() and "speaking" not in link.types()    # no reply, no follow-up window
    assert [m for m in link.text if m["t"] == "turn_end"][-1]["reason"] == "done"
    assert not [f for f in link.audio if f.turn == at.number]
    assert len(hub.llm.requests) == 1
    rec = hub.turnlog.recent(1)[0]
    assert rec.heard == "play ocean sounds" and not rec.reply and rec.tool_calls[0]["name"] == "play_sound"
    assert not rec.wake.get("missed_cue")              # acted on: no missed cue either


async def test_other_requests_keep_their_reply_and_follow_up(make_hub):
    hub = make_hub([[text("It's 11:03 PM."), DONE]])
    sat, link = await connect(hub)
    at = await hub.start_turn(sat, tap=True)
    await feed(hub, sat, [speech_frame()] * 12)
    at.queue.put_nowait(None)
    await follow_up(sat)
    assert "reply_end" in link.types() and "speaking" in link.types()
    await hub.cancel_turn(sat)


async def test_bare_stop_still_stops_the_sound_on_this_device(make_hub, services):
    hub = make_hub([], stt_text="stop")
    sat, link = await connect(hub)
    await services.sounds.device_state("voice-left", {"playing": True, "sound": "ocean", "volume": 6})
    at = await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12 + [SILENCE])
    at.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert {"t": "sound.stop"} in link.text and hub.llm.requests == []


# ------------------------------------------------------------------ the default level (#144)
def test_sleep_sounds_start_at_level_6():
    assert DEFAULT_VOLUME == 6
    assert DeviceSound().volume == 6
    # 4 dB a step under full scale: -8 dB, so a -18 LUFS loop plays about as loud as a reply (-25 dB measured)
    assert (DEFAULT_VOLUME - 8) * 4 == -8


def test_the_laptop_mixer_starts_at_the_default_level():
    from homespeak.voice.laptop.mixer import Mixer
    assert Mixer(16000).volume == DEFAULT_VOLUME


# ------------------------------------------------------------------ the review's follow-ups (#143)
def fake_realtime_sound(log):
    """A realtime server whose first response starts the ocean; any later response would speak."""
    import json

    from aiohttp import web

    async def handler(req):
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        async for m in ws:
            t = json.loads(m.data)["type"]
            log.append(t)
            if t == "response.create" and log.count("response.create") == 1:
                await ws.send_json({"type": "response.function_call_arguments.done", "call_id": "c1",
                                    "name": "play_sound", "arguments": json.dumps({"sound": "ocean"})})
                await ws.send_json({"type": "response.done", "response": {"status": "completed"}})
            elif t == "response.create":
                await ws.send_json({"type": "response.output_text.delta", "delta": "Ocean sounds, all night."})
                await ws.send_json({"type": "response.done", "response": {"status": "completed"}})
        return ws
    app = web.Application()
    app.router.add_get("/v1/realtime", handler)
    return app


async def test_realtime_ends_after_a_started_sound(aiohttp_server, toolset, ctx, services):
    from homespeak.voice.brains.base import Turn
    from homespeak.voice.brains.realtime import RealtimeBrain
    log = []
    srv = await aiohttp_server(fake_realtime_sound(log))
    b = RealtimeBrain("rt", "SYSTEM", "openrouter", "text-model",
                      url=str(srv.make_url("/v1/realtime")).replace("http", "ws"), api_key="k")
    events = []

    async def emit(ev):
        events.append(ev)

    added = await b.run_turn(Turn(id="t", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=emit,
                                  text="play ocean sounds", context="[Now: x]"))
    assert log.count("response.create") == 1           # no response after the sound started
    assert events[-1].kind == "reply_done" and events[-1].data == {"text": "", "quiet": True}
    assert any(m.get("role") == "tool" and m["result"].get("quiet") for m in added)


async def test_a_play_the_link_did_not_take_is_an_error(services, device_send):
    async def dropped(device, m):
        return False
    services.sounds.send = dropped
    from homespeak.voice.sounds.controller import SoundError
    with pytest.raises(SoundError):
        await services.sounds.play("voice-left", "ocean")


async def test_play_sound_that_did_not_reach_the_device_is_answered(toolset, ctx, services):
    async def dropped(device, m):
        return False
    services.sounds.send = dropped
    llm = ScriptedLLM([[tool("play_sound", {"sound": "ocean"}), DONE], [text("The speaker didn't get it."), DONE]])
    tts = FakeTTS()
    events, _ = await run_text_turn(ChainBrain("test", "SYSTEM", llm, None, tts), toolset, ctx, "play ocean sounds")
    assert len(llm.requests) == 2 and tts.spoken == ["The speaker didn't get it."]


def test_the_sound_cases_must_be_silent():
    """The eval cases for starting a sound say nothing is spoken (must_pass), so a model that talks over the
    sound fails them."""
    import yaml
    from pathlib import Path
    cases = {c["id"]: c for c in yaml.safe_load((Path(__file__).parents[1] / "evals/cases/sounds.yaml").read_text())}
    for cid in ("ocean-start", "white-noise-is-ocean"):
        assert cases[cid]["must_pass"] and cases[cid]["expect"]["silent"] is True


def test_ocean_start_eval_with_a_scripted_model(monkeypatch, tmp_path):
    """The case passes when the sound starts with nothing said, and fails when the model speaks in the same round
    as the call (its words are on their way before the result is known)."""
    from homespeak.voice.brains.llm import LLMEvent
    from scripted_cases import run_cases, turn
    cid = "ocean-start"
    answers = {"play ocean noise": turn("Ocean sounds, all night.", ("play_sound", {"sound": "ocean"}))}
    r = run_cases(monkeypatch, tmp_path, answers, [cid])[cid]
    assert r.passed, r.fails
    answers["play ocean noise"] = [[LLMEvent("text", text="Ocean sounds, all night."),
                                    LLMEvent("tool_call", tool_call={"id": "c0", "name": "play_sound",
                                                                     "args": {"sound": "ocean"}}),
                                    LLMEvent("done")]]
    assert not run_cases(monkeypatch, tmp_path, answers, [cid])[cid].passed
