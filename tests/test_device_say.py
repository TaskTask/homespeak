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
        return 200, {"ok": True, "heard": body.get("text", ""), "reply": "Done."}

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


# ------------------------------------------------------------------ the review of #196
class SlowBrain(ChainBrain):
    """Waits at heard_final until released, so the test can act while the typed turn is open."""

    def __init__(self, *a, gate=None, **kw):
        super().__init__(*a, **kw)
        self.gate = gate
        self.seen = {}

    async def run_turn(self, turn):
        self.seen["turn"] = turn
        if self.gate is not None:
            await self.gate.wait()
        return await super().run_turn(turn)


async def test_a_typed_turn_never_hears_or_keeps_the_room(cfg, services, toolset):
    from test_chain_and_hub import speech_frame
    gate = asyncio.Event()
    brain = SlowBrain("test", "S", ScriptedLLM([[text("Hi."), DONE]]), None, FakeTTS(), gate=gate)
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    sat, link = await connect(hub)
    task = asyncio.create_task(hub.text_turn("voice-left", "hello"))
    for _ in range(50):
        await asyncio.sleep(0.01)
        if sat.turn is not None and sat.turn.recorder is not None:
            break
    at = sat.turn
    for _ in range(20):
        hub.satellite_audio(sat, at.number, speech_frame())
    gate.set()
    await asyncio.wait_for(task, 5)
    assert len(at.recorder.mic) == 0
    left = [at.queue.get_nowait() for _ in range(at.queue.qsize())]
    assert all(x is None for x in left)                     # no frame of the room went to the STT queue


async def test_a_typed_turn_has_a_conversation_of_its_own(cfg, services, toolset):
    brain = SlowBrain("test", "S", ScriptedLLM([[text("Hi."), DONE]]), None, FakeTTS())
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    await connect(hub)
    spoken = hub._conversation("voice-left")
    spoken.history.append({"role": "user", "text": "my code is 1234"})
    spoken.conv.pending_confirm = {"tool": "something"}
    before = list(spoken.history)
    await asyncio.wait_for(hub.text_turn("voice-left", "hello"), 5)
    turn = brain.seen["turn"]
    assert turn.tool_ctx.conversation is not spoken.conv and turn.tool_ctx.conversation.pending_confirm is None
    assert hub.convs["voice-left"] is spoken and spoken.history == before       # nothing typed went into it


async def test_report_a_bug_and_voice_commands_are_not_for_typed_turns(hub_factory, services, monkeypatch):
    from types import SimpleNamespace
    from homespeak.voice.devices import hub as hub_mod
    hub = hub_factory([[text("Okay."), DONE], [text("Okay."), DONE], [text("Okay."), DONE]])
    filed = []

    class Bugs:
        def enabled(self):
            return True

        def waiting(self, device):
            return object()              # a draft waits, and still a typed "yes" can't answer it (D145)

        def drop(self, device):
            pass

        async def draft(self, *a, **kw):
            filed.append(a)

        async def confirm(self, *a, **kw):
            filed.append(a)
    hub.bugs = Bugs()
    services.speakers = SimpleNamespace(active=False)
    seen = []
    monkeypatch.setattr(hub_mod.voice_id, "voice_command", lambda t: seen.append(t) or ("whoami", ""))
    await connect(hub)
    out = await asyncio.wait_for(hub.text_turn("voice-left", "report a bug the timer is wrong"), 5)
    assert filed == [] and out["reply"] == "Okay."
    out = await asyncio.wait_for(hub.text_turn("voice-left", "yes"), 5)
    assert filed == [] and out["reply"] == "Okay."
    await asyncio.wait_for(hub.text_turn("voice-left", "who am I"), 5)
    assert seen == []
    services.speakers = None


async def test_a_mute_while_the_turn_opens_runs_nothing(cfg, services, toolset):
    brain = SlowBrain("test", "S", ScriptedLLM([[text("Hi."), DONE]]), None, FakeTTS())
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    sat, link = await connect(hub)
    real = sat.send

    async def send(m):
        ok = await real(m)
        if '"turn_start"' in m:
            await hub.satellite_message(sat, {"t": "mute", "state": True})
        return ok
    sat.send = send
    with pytest.raises(TextTurnRefused):
        await asyncio.wait_for(hub.text_turn("voice-left", "hello"), 5)
    assert "turn" not in brain.seen and sat.turn is None


async def test_a_typed_turn_waits_for_a_wake_and_a_firmware_update(hub_factory):
    from types import SimpleNamespace
    hub = hub_factory([[text("Hi."), DONE]])
    sat, link = await connect(hub)
    hub._wakes["voice-left"] = {"word": "hey_jarvis", "score": 0.9}
    with pytest.raises(TextTurnRefused) as e:
        await hub.text_turn("voice-left", "hello")
    assert e.value.code == "busy"
    del hub._wakes["voice-left"]
    stopped = []
    hub.firmware = SimpleNamespace(updating=lambda sat_, scr="": True,
                                   turn_started=lambda *a: stopped.append(a))
    with pytest.raises(TextTurnRefused) as e:
        await hub.text_turn("voice-left", "hello")
    assert e.value.code == "updating" and stopped == []


async def test_a_typed_fallback_keeps_typed_in_the_log_and_plays_out(cfg, services, toolset):
    cfg.fallback_brain = "other"

    class Boom(ChainBrain):
        async def run_turn(self, turn):
            raise RuntimeError("connect failed")          # before heard_final, as a realtime connect failure

    class TextOnly(ChainBrain):
        async def run_turn(self, turn):
            await turn.emit(TurnEvent("heard_final", {"text": turn.text}))
            await turn.emit(TurnEvent("reply_text", {"delta": "Done."}))
            await turn.emit(TurnEvent("reply_done", {"text": "Done."}))
            return []

    brains = {"test": Boom("test", "S", ScriptedLLM([]), None, None),
              "other": TextOnly("other", "S", ScriptedLLM([]), None, None)}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    hub._tts = lambda name: FakeTTS()
    sat, link = await connect(hub)
    link.text.clear()
    out = await asyncio.wait_for(hub.text_turn("voice-left", "turn off my lamp", by="api:ci"), 5)
    assert out["reply"] == "Done." and link.audio                 # the fallback ran and was spoken
    rec = next(r for r in hub.turnlog.recent(5) if r.brain == "other")
    assert rec.wake["typed"] and rec.wake["by"] == "api:ci" and rec.wake["fallback"]
    assert out["error"] == ""


async def test_the_answer_is_honest_about_how_it_went(hub_factory):
    from homespeak.voice.devices.hub import _tool_ok
    assert not _tool_ok({"name": "x"})                            # cut short before it answered
    assert not _tool_ok({"name": "x", "result": {"refused": "safe mode"}})
    assert _tool_ok({"name": "x", "result": {"ok": True}})


async def test_an_encoded_slash_doesnt_get_a_scoped_token_in(core_api):
    api, tokens, calls = core_api
    r = await api.post("/api/devices/a%2Fb/say", json={"text": "hi"},
                       headers={"Authorization": f"Bearer {tokens['agents']}"})
    assert r.status == 403 and calls == []


# ------------------------------------------------------------------ the review of #198
async def test_a_typed_phrase_the_server_handles_never_reaches_a_brain(cfg, services, toolset):
    """A typed "stop" is the server's before any brain runs: a brain that would fail first (a realtime connect
    failure) and its fallback never see it."""
    cfg.fallback_brain = "other"
    asked = []

    class Never(ChainBrain):
        async def run_turn(self, turn):
            asked.append(self.name)
            raise RuntimeError("connect failed")

    brains = {"test": Never("test", "S", ScriptedLLM([]), None, None),
              "other": Never("other", "S", ScriptedLLM([]), None, None)}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    await connect(hub)
    out = await asyncio.wait_for(hub.text_turn("voice-left", "stop"), 5)
    assert asked == [] and out["heard"] == "stop" and out["tools"]


async def test_no_thinking_after_the_turn_ended_while_it_opened(cfg, services, toolset):
    brain = SlowBrain("test", "S", ScriptedLLM([[text("Hi."), DONE]]), None, FakeTTS())
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    sat, link = await connect(hub)
    real = sat.send

    async def send(m):
        ok = await real(m)
        if '"turn_start"' in m:
            await hub.satellite_message(sat, {"t": "mute", "state": True})
        return ok
    sat.send = send
    link.text.clear()
    with pytest.raises(TextTurnRefused):
        await hub.text_turn("voice-left", "hello")
    t = link.types()
    assert "thinking" not in t[t.index("turn_start"):]


async def test_a_typed_turn_waits_while_a_wake_is_arbitrated(hub_factory):
    hub = hub_factory([[text("Hi."), DONE]])
    await connect(hub)
    hub._arbiter = asyncio.get_running_loop().create_future()      # running
    with pytest.raises(TextTurnRefused) as e:
        await hub.text_turn("voice-left", "hello")
    assert e.value.code == "busy"
    hub._arbiter.cancel()


async def test_updating_counts_an_offer_on_its_way_and_not_an_abandoned_one():
    from homespeak.voice.firmware import OFFER_TTL_S, FirmwareRelay, Offer
    now = {"t": 1000.0}
    relay = FirmwareRelay(send=None, clock=lambda: now["t"])
    relay.sending.add(("voice", "voice-left"))
    assert relay.updating("voice-left")
    relay.sending.clear()
    relay.offers["o"] = Offer(id="o", kind="voice", device="voice-left", path=Path("x"), size=1, sha256="",
                              version="v", created=now["t"])
    assert relay.updating("voice-left") and not relay.updating("voice-right")
    now["t"] += OFFER_TTL_S + 1
    assert not relay.updating("voice-left")                  # abandoned: it doesn't block typed commands


def test_only_the_say_path_is_held_to_a_whole_api_token():
    from types import SimpleNamespace
    from homespeak.core.web import is_device_say

    def req(path, raw=None):
        return SimpleNamespace(path=path, raw_path=raw or path)
    assert is_device_say(req("/api/devices/voice-left/say"))
    assert is_device_say(req("/api/devices/a/b/say", "/api/devices/a%2Fb/say"))
    assert not is_device_say(req("/api/devices/say"))          # a device called "say"
    assert not is_device_say(req("/api/devices/voice-left/agent"))


async def test_the_fallbacks_playout_wait_ends_on_a_barge_in(cfg, services, toolset):
    """agy on #198: a barge-in during the fallback's wait for its reply to play out ends the wait at once."""
    import time as _time
    from types import SimpleNamespace
    hub = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))
    sat, link = await connect(hub)
    at = SimpleNamespace(sat=sat, cancelled=asyncio.Event(), exchange_cancel=asyncio.Event(), wake={}, number=1,
                         queue=None, recorder=None, phase="speaking", closing=False, end_why="", end_reason="")

    class Quiet(ChainBrain):
        async def run_turn(self, turn):
            return []
    hub.brain_factory = lambda n: Quiet("other", "S", ScriptedLLM([]), None, None)
    from homespeak.voice.devices.hub import DeviceConversation
    clock = {"start": _time.monotonic(), "samples": 16000 * 3}        # 3 s still to play
    asyncio.get_running_loop().call_later(0.2, at.exchange_cancel.set)
    t0 = _time.monotonic()
    await asyncio.wait_for(hub._text_retry(at, "hi", "other", DeviceConversation(), clock=clock), 5)
    assert _time.monotonic() - t0 < 1.0


async def test_a_turn_the_device_ends_while_its_reply_plays_says_why(hub_factory, caplog):
    """Dec 25 2026, 03:46:06: a typed "turn it down" ran its tool and its reply played, and the result said
    ok=false with nothing in the server's log or the turn log about why. The row is written before the reply has
    finished playing; the device's stop word (or button) ended the turn in that wait. Now the device says what
    ended it (1.14), the server logs it, and the row gets it."""
    long_reply = " ".join(["quieter"] * 300)         # 6 s of reply
    hub = hub_factory([[text(long_reply), DONE]])
    sat, link = await connect(hub)
    sat.lead_s = 30.0           # it all goes out at once, so all of it is still playing when the row is written
    saved = asyncio.Event()
    save = hub.turnlog.save

    def spy(rec, *a, **k):
        save(rec, *a, **k)
        if not k.get("progress"):
            saved.set()
    hub.turnlog.save = spy
    caplog.set_level("INFO", logger="homespeak.voice.devices.hub")
    task = asyncio.create_task(hub.text_turn("voice-left", "turn it down"))
    await asyncio.wait_for(saved.wait(), 5)        # the row is in; the reply is still playing on the device
    turn = sat.turn.number
    await hub.satellite_message(sat, {"t": "turn_end", "turn": turn, "reason": "cancelled", "by": "stop_word"})
    out = await asyncio.wait_for(task, 5)
    assert out["ok"] is False and out["ended"] == "cancelled" and out["reply"] == long_reply
    rec = hub.turnlog.recent(1)[0]
    assert rec.ended == "cancelled (device: stop_word)" and rec.status == "cancelled"
    assert f"voice-left: the device ended turn {turn} (cancelled, stop_word)" in caplog.text


async def test_a_device_turn_end_from_before_1_14_or_with_a_bad_by(hub_factory, caplog):
    hub = hub_factory([])
    sat, link = await connect(hub)
    caplog.set_level("INFO", logger="homespeak.voice.devices.hub")
    for by, reason in ((None, "cancelled"), ("Stop Word!", "cancelled"), (7, "x\nforged line"), ("button", 7)):
        at = await hub.start_turn(sat, wake={"word": "hey_jarvis"})
        turn = at.number
        m = {"t": "turn_end", "turn": turn, "reason": reason, **({"by": by} if by is not None else {})}
        await hub.satellite_message(sat, m)
        assert sat.turn is None and at.end_reason == "cancelled"      # a bad reason is taken as cancelled
        said = "" if by != "button" else ", button"
        assert f"voice-left: the device ended turn {turn} (cancelled{said})" in caplog.text
    assert "forged" not in caplog.text


async def test_a_fallback_reply_the_device_ends_while_it_plays_says_why_too(cfg, services, toolset):
    """agy on #204: the fallback's own wait for its reply to play out puts the end in its row as well."""
    cfg.fallback_brain = "other"
    long_reply = " ".join(["quieter"] * 300)

    class Boom(ChainBrain):
        async def run_turn(self, turn):
            raise RuntimeError("connect failed")

    class TextOnly(ChainBrain):
        async def run_turn(self, turn):
            await turn.emit(TurnEvent("heard_final", {"text": turn.text}))
            await turn.emit(TurnEvent("reply_text", {"delta": long_reply}))
            await turn.emit(TurnEvent("reply_done", {"text": long_reply}))
            return []

    brains = {"test": Boom("test", "S", ScriptedLLM([]), None, None),
              "other": TextOnly("other", "S", ScriptedLLM([]), None, None)}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    hub._tts = lambda name: FakeTTS()
    sat, link = await connect(hub)
    sat.lead_s = 30.0
    saved = asyncio.Event()
    save = hub.turnlog.save

    def spy(rec, *a, **k):
        save(rec, *a, **k)
        if rec.brain == "other" and not k.get("progress"):
            saved.set()
    hub.turnlog.save = spy
    task = asyncio.create_task(hub.text_turn("voice-left", "turn it down"))
    await asyncio.wait_for(saved.wait(), 5)
    await hub.satellite_message(sat, {"t": "turn_end", "turn": sat.turn.number, "reason": "cancelled", "by": "button"})
    out = await asyncio.wait_for(task, 5)
    assert out["ok"] is False and out["ended"] == "cancelled"
    rec = next(r for r in hub.turnlog.recent(5) if r.brain == "other")
    assert rec.ended == "cancelled (device: button)" and rec.status == "cancelled"


async def test_a_typed_turn_that_acted_is_said_again_not_run_again(cfg, services, toolset):
    """#237, D153: a typed "set a timer" whose reply's speech failed: one timer, the written answer played in the
    fallback's voice (and waited for before the turn ends), and the answer is ok with its reply."""
    from test_chain_and_hub import _QuotaTTS
    cfg.fallback_brain = "other"
    first = ChainBrain("test", "S", ScriptedLLM([[tool("set_timer", {"minutes": 5, "label": "kettle"}), DONE],
                                                 [text("Kettle timer set for 5 minutes."), DONE]]), None, _QuotaTTS())
    other = ChainBrain("other", "S", ScriptedLLM([[tool("set_timer", {"minutes": 5}), DONE]]), None, FakeTTS())
    brains = {"test": first, "other": other}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    sat, link = await connect(hub)
    link.text.clear()
    out = await asyncio.wait_for(hub.text_turn("voice-left", "set a five minute kettle timer", by="api:ci"), 5)
    assert len(services.timers.list()) == 1
    assert not other.llm.requests
    assert out["ok"] is True and out["error"] == "" and out["reply"] == "Kettle timer set for 5 minutes."
    assert link.audio
    types = link.types()
    assert types.index("speaking") < types.index("turn_end")
    rec = hub.turnlog.recent(1)[0]
    assert rec.wake["respoken"] == "other" and rec.status != "error"
