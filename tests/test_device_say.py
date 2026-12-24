# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A typed command into a device's voice session (D134): Hub.text_turn, the voice engine's /devices/{name}/say and
core's POST /api/devices/{name}/say, which only a person on the page or a whole-API token may use."""
from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from homespeak.voice.brains.base import TurnEvent
from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.brains.llm import ScriptedLLM
from homespeak.voice.devices.hub import TYPED_UNCHECKED, Hub, TextTurnRefused
from homespeak.voice.speech.fake import FakeSTT, FakeTTS
from homespeak.voice.turnlog.store import TurnLog

from test_chain_and_hub import DONE, connect, hub_factory, text, tool  # noqa: F401  (hub_factory is a fixture)


async def test_a_typed_command_runs_on_the_device_and_its_reply_plays_there(hub_factory, services):
    services.ha.set_state("light.lamp_left", "on")
    hub = hub_factory([[tool("ha_control", {"target": "my lamp", "action": "turn_off"}), DONE],
                       [text("Done."), DONE]], stt_text="never heard: a typed turn has no STT")
    sat, link = await connect(hub)
    link.text.clear()
    out = await asyncio.wait_for(hub.text_turn("voice-left", "turn off my lamp", by="api:ci"), 5)
    assert out["ok"] and out["heard"] == "turn off my lamp" and out["reply"] == "Done."
    assert out["ended"] == "done" and out["tools"] == [{"name": "ha_control", "ok": True}]
    assert services.ha.state("light.lamp_left")["state"] == "off"
    t = link.types()
    assert t[:2] == ["turn_start", "thinking"] and "listening" not in t and "reply_end" not in t
    assert "speaking" in t and t[-1] == "turn_end" and link.text[-1]["reason"] == "done"
    assert link.audio and all(f.turn == link.text[0]["turn"] for f in link.audio)
    assert sat.turn is None
    rec = hub.turnlog.recent(1)[0]
    assert rec.device == "voice-left" and rec.wake["typed"] and rec.wake["by"] == "api:ci"


async def test_a_typed_command_is_never_taken_as_a_known_voice(cfg, services, toolset):
    seen = {}

    class Peek(ChainBrain):
        async def run_turn(self, turn):
            seen["text"], seen["audio"], seen["history"] = turn.text, turn.audio_in, turn.history
            out = await super().run_turn(turn)
            seen["context"] = turn.context        # the Speaker: line goes in at heard_final
            return out

    brain = Peek("test", "S", ScriptedLLM([[text("Hi."), DONE]]), FakeSTT("x"), FakeTTS())
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    await connect(hub)
    hub._conversation("voice-left").history.append({"role": "user", "text": "my code is 1234"})
    await asyncio.wait_for(hub.text_turn("voice-left", "hello"), 5)
    assert seen["text"] == "hello" and seen["audio"] is None
    assert TYPED_UNCHECKED in seen["context"]
    assert seen["history"] == []                    # nothing said there before reaches a typed turn


async def test_a_text_only_answer_is_spoken_by_the_server(cfg, services, toolset):
    """A brain that answers typed words with text only (the realtime one in text mode): the server says it on the
    device in the agent's voice, so the reply still reaches the device."""

    class TextOnly(ChainBrain):
        async def run_turn(self, turn):
            await turn.emit(TurnEvent("heard_final", {"text": turn.text}))
            await turn.emit(TurnEvent("reply_text", {"delta": "Playing white noise."}))
            await turn.emit(TurnEvent("reply_done", {"text": "Playing white noise."}))
            return []

    brain = TextOnly("test", "S", ScriptedLLM([]), None, None)
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    hub._tts = lambda name: FakeTTS()
    sat, link = await connect(hub)
    link.text.clear()
    out = await asyncio.wait_for(hub.text_turn("voice-left", "play white noise"), 5)
    assert out["reply"] == "Playing white noise."
    assert "speaking" in link.types() and link.audio


async def test_a_typed_stop_is_handled_like_a_spoken_one(hub_factory):
    """The server's own phrases work typed too: a bare "stop" ends it without asking the model (D105)."""
    hub = hub_factory([])
    await connect(hub)
    out = await asyncio.wait_for(hub.text_turn("voice-left", "stop"), 5)
    assert out["heard"] == "stop" and out["tools"] and hub.llm.requests == []


async def test_a_typed_command_is_refused_when_the_device_cannot_take_it(hub_factory):
    hub = hub_factory([[text("Hi."), DONE]])
    with pytest.raises(TextTurnRefused) as e:
        await hub.text_turn("voice-left", "hello")
    assert e.value.code == "offline"
    sat, link = await connect(hub)
    sat.mute = True
    with pytest.raises(TextTurnRefused) as e:
        await hub.text_turn("voice-left", "hello")
    assert e.value.code == "muted"
    sat.mute = False
    await hub.start_turn(sat, tap=True)
    with pytest.raises(TextTurnRefused) as e:
        await hub.text_turn("voice-left", "hello")
    assert e.value.code == "busy"
    await hub.cancel_turn(sat)


# ------------------------------------------------------------------ core's endpoint and its guard
@pytest.fixture
async def core_api(tmp_path, monkeypatch, aiohttp_client):
    from homespeak.core.auth import Sessions
    from homespeak.core.secretstore import Secrets
    from homespeak.core.store import Store
    from homespeak.core.web import Core
    from homespeak.voice.auth import hash_token

    shutil.copytree(Path(__file__).resolve().parents[1] / "config.example", tmp_path / "config")
    (tmp_path / "config" / "devices.yaml").write_text(
        "devices:\n  voice-left: { capabilities: [voice], room: bedroom }\n"
        "  hall-screen: { capabilities: [display], room: hall }\n")
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path / "data"))
    tokens = {"whole": "whole-api-token-for-tests-0123456", "agents": "agents-token-for-tests-0123456",
              "screens": "screens-token-for-tests-0123456"}
    secrets = Secrets(tmp_path / "data" / "secrets.yaml", env={
        "ADMIN_PASSWORD": "pw",
        "API_TOKENS": f"ci={hash_token(tokens['whole'])},ag={hash_token(tokens['agents'])}:agents,"
                      f"panel={hash_token(tokens['screens'])}:screens"})
    core = Core(Store(tmp_path / "config"), secrets, Sessions(tmp_path / "data" / "key", lambda: "pw"),
                control_url="http://127.0.0.1:9", screens_url="http://127.0.0.1:9")
    calls = []

    async def control_json(method, path, body, timeout):
        calls.append((method, path, body))
        return 200, {"ok": True, "heard": body["text"], "reply": "Done."}

    monkeypatch.setattr(core, "_control_json", control_json)
    api = await aiohttp_client(core.app())
    return api, tokens, calls


async def test_a_whole_api_token_can_send_a_typed_command(core_api):
    api, tokens, calls = core_api
    r = await api.post("/api/devices/voice-left/say", json={"text": "play white noise"},
                       headers={"Authorization": f"Bearer {tokens['whole']}"})
    assert r.status == 200 and (await r.json())["reply"] == "Done."
    assert calls == [("POST", "/devices/voice-left/say", {"text": "play white noise", "by": "api:ci"})]


async def test_a_scoped_token_or_nobody_cannot_send_one(core_api):
    api, tokens, calls = core_api
    for name in ("agents", "screens"):
        r = await api.post("/api/devices/voice-left/say", json={"text": "hi"},
                           headers={"Authorization": f"Bearer {tokens[name]}"})
        assert r.status == 403, name
    r = await api.post("/api/devices/voice-left/say", json={"text": "hi"}, headers={"Authorization": "Bearer nope"})
    assert r.status == 401
    r = await api.post("/api/devices/voice-left/say", json={"text": "hi"}, headers={"X-Homespeak": "1"})
    assert r.status == 401
    assert calls == []


async def test_bad_requests_never_reach_the_voice_engine(core_api):
    api, tokens, calls = core_api
    auth = {"Authorization": f"Bearer {tokens['whole']}"}
    assert (await api.post("/api/devices/voice-left/say", json={"text": "  "}, headers=auth)).status == 400
    assert (await api.post("/api/devices/voice-left/say", json={"text": "x" * 1001}, headers=auth)).status == 400
    assert (await api.post("/api/devices/nobody/say", json={"text": "hi"}, headers=auth)).status == 404
    assert (await api.post("/api/devices/hall-screen/say", json={"text": "hi"}, headers=auth)).status == 409
    assert calls == []


async def test_the_voice_engine_endpoint(cfg, services, toolset, aiohttp_client):
    from types import SimpleNamespace
    from homespeak.voice import control

    hub = Hub(cfg, services, toolset,
              lambda n: ChainBrain("test", "S", ScriptedLLM([[text("Hi."), DONE]]), None, FakeTTS()), TurnLog(None))
    await connect(hub)
    app = control.control_app(SimpleNamespace(hub=hub), lambda: None, "ctl")
    client = await aiohttp_client(app)
    auth = {"Authorization": "Bearer ctl"}
    r = await client.post("/devices/voice-left/say", json={"text": "hello", "by": "api:ci"}, headers=auth)
    assert r.status == 200 and (await r.json())["reply"] == "Hi."
    r = await client.post("/devices/voice-right/say", json={"text": "hello"}, headers=auth)
    assert r.status == 409 and (await r.json())["code"] == "offline"
    r = await client.post("/devices/voice-left/say", json={"text": ""}, headers=auth)
    assert r.status == 400
    r = await client.post("/devices/voice-left/say", json={"text": "hello"})
    assert r.status == 401


async def test_a_typed_turn_on_the_fallback_brain_starts_from_no_history_too(cfg, services, toolset):
    cfg.fallback_brain = "other"
    seen = {}

    class Boom(ChainBrain):
        async def run_turn(self, turn):
            await turn.emit(TurnEvent("heard_final", {"text": turn.text}))
            raise RuntimeError("vendor down")

    class Other(ChainBrain):
        async def run_turn(self, turn):
            seen["history"] = turn.history
            return await super().run_turn(turn)

    brains = {"test": Boom("test", "S", ScriptedLLM([]), None, None),
              "other": Other("other", "S", ScriptedLLM([[text("Done."), DONE]]), None, FakeTTS())}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    await connect(hub)
    hub._conversation("voice-left").history.append({"role": "user", "text": "my code is 1234"})
    out = await asyncio.wait_for(hub.text_turn("voice-left", "hello"), 5)
    assert seen["history"] == []
    assert out["ok"] and out["reply"] == "Done."            # the answer is the fallback's
