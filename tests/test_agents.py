# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Voice agents (#27): the shared base and each agent's persona, voice and lines; the Fish Audio TTS."""
import json
from pathlib import Path

import numpy as np
import pytest
from aiohttp import web

from homespeak.voice.agents import Agent
from homespeak.voice.brains.factory import BrainCache
from homespeak.voice.config import ConfigError, load_config
from homespeak.voice.speech import fish
from homespeak.voice.speech.elevenlabs import ElevenLabsTTS
from homespeak.voice.speech.fish import FishTTS, Leveler

ROOT = Path(__file__).parent.parent
ENV = {"HA_URL": "http://x:8123"}
BASE = (ROOT / "prompts" / "base.md").read_text().strip()
ROCKY = {**ENV, "VOICE_DEVICE_AGENTS": "voice-jordan=rocky"}


def test_default_agent_prompt_hash_is_pinned():
    """The default agent's prompt hash is pinned, so a prompt change is a deliberate one (it re-keys the eval replay
    cache). It was the old prompts/system.md byte for byte (1aa0bb6a07a3) until the screen and recipe lines (04e24ed54130, Dec 14), then the endings
    and named-speaker lines from the Dec 14 eval re-record, then the travel rule (#30, Dec 16), then the phone rule (send_to_phone, Dec 16), then the car rule (send_to_car, Dec 16), then "my lamp" without a side of the bed (Dec 17, cache re-keyed),
    then extend_timer and "act only on the newest message" (#90, #71, Dec 21; the re-record waits on G1), then the
    translation rule (say_translation, #36, Dec 21; the re-record waits on G1), then the misheard-request rule
    (ask instead of silence, item 264, Dec 27; the re-record waits on Ryan's approval)."""
    c = load_config(ROOT / "evals/house/voice.yaml", env=ENV)
    assert c.agents.default == "default" and c.agents.devices == {}
    assert c.prompt_hash == "88ec9c4b6d2a"
    assert c.prompt_text.startswith("You are the voice assistant on a bedside nightstand")


def test_every_agent_gets_the_shared_base_exactly_once():
    c = load_config(ROOT / "evals/house/voice.yaml", env=ENV)
    assert set(c.agents.agents) == {"default", "rocky"}
    first = BASE.splitlines()[0]
    for name in c.agents.agents:
        p = c.prompt_for(name)
        assert p.count(BASE) == 1 and p.count(first) == 1, name
        assert "{rules}" not in p and "{human}" not in p and "<!--" not in p
    assert c.prompt_hash_for("rocky") != c.prompt_hash


def test_rocky_persona():
    p = load_config(ROOT / "evals/house/voice.yaml", env=ENV).prompt_for("rocky")
    assert p.startswith("You are Rocky, the Eridian engineer")
    assert "Your human is Jordan" in p and "cgro00" not in p       # the credit comment stays out of the prompt
    for gone in ("camera you see", "track_face", "pictionary", "[happy]", "desk robot", "emotion tag",
                 "Never pretend to be a person"):           # the last is the default agent's, not the base's
        assert gone not in p
    assert "Amaze" in p and "Fist my bump" in p
    p = load_config(ROOT / "evals/house/voice.yaml", env={**ENV, "HUMAN_NAME": "Sam"}).prompt_for("rocky")
    assert "Your human is Sam" in p


def test_each_agent_uses_its_own_voice():
    c = load_config(ROOT / "evals/house/voice.yaml", env=ROCKY)
    cache = BrainCache(c)
    for brain in ("chain-haiku", "chain-sonnet"):
        d, r = cache(brain), cache(f"rocky/{brain}")
        assert isinstance(d.tts, ElevenLabsTTS) and d.tts.voice == "21m00Tcm4TlvDq8ikWAM"
        assert d.tts.model == "eleven_flash_v2_5"
        assert isinstance(r.tts, FishTTS) and r.tts.voice == "6dd07916890445e59c5f019ad0fc7879"
        assert r.tts.model == "s2.1-pro-free" and isinstance(r.tts.fallback, ElevenLabsTTS)
        assert d.system_prompt == c.prompt_text and r.system_prompt == c.prompt_for("rocky")
    c2 = load_config(ROOT / "evals/house/voice.yaml", env={**ROCKY, "ROCKY_FISH_MODEL": "default"})
    assert BrainCache(c2)("rocky/chain-haiku").tts.model == ""          # Fish's default model: no model header
    rt = c.agent("rocky").brain_cfg(c.brains["gemini-live"])
    assert rt == c.brains["gemini-live"]                     # realtime brains keep their own voices


def test_device_assignment():
    c = load_config(ROOT / "evals/house/voice.yaml", env=ROCKY)
    assert c.agents.for_device("voice-jordan").name == "rocky"
    assert c.agents.for_device("voice-mac").name == "default" and c.agents.for_device(None).name == "default"
    assert c.devices["voice-jordan"].agent == "rocky"
    c = load_config(ROOT / "evals/house/voice.yaml", env={**ENV, "VOICE_AGENT": "rocky", "VOICE_DEVICE_AGENTS": "voice-mac=default"})
    assert c.agents.for_device("voice-jordan").name == "rocky" and c.agents.for_device("voice-mac").name == "default"
    with pytest.raises(ConfigError, match="not one of"):
        load_config(ROOT / "evals/house/voice.yaml", env={**ENV, "VOICE_DEVICE_AGENTS": "voice-jordan=nobody"})
    with pytest.raises(ConfigError, match="device=agent"):
        load_config(ROOT / "evals/house/voice.yaml", env={**ENV, "VOICE_DEVICE_AGENTS": "voice-jordan"})


def test_bad_agent_blocks(tmp_path):
    (tmp_path / "p.md").write_text("You are X.\n{rules}\n")
    (tmp_path / "q.md").write_text("You are X.\n")
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "base.md").write_text("Rules.\n")
    base = "brain: a\nbrains: {a: {kind: chain}}\n"
    for body, msg in [("agent: nope\n", "not one of"),
                      ("agents: {x: {persona: missing.md}}\nagent: x\n", "does not exist"),
                      ("agents: {x: {}}\nagent: x\n", "needs a persona"),
                      ("agents: {x: {persona: p.md, voice: y}}\nagent: x\n", "unknown keys"),
                      ("agents: {x: {persona: p.md, tts: {vendor: fish}}}\nagent: x\n", "needs a voice"),
                      ("agents: {x: {persona: p.md, tts: {vendor: say, voice: v}}}\nagent: x\n", "vendor"),
                      ("agents: {x: {persona: p.md, brain: b}}\nagent: x\n", "brain 'b'"),
                      ("agents: {x: {persona: p.md, lines: {wake: '{text}'}}}\nagent: x\n", "lines can only"),
                      ("agents: {x: {persona: p.md, lines: {reminder: hi}}}\nagent: x\n", "needs {text}"),
                      ("agents: {x: {persona: p.md}}\nagent: x\ndevices: {d: {room: r, agent: y}}\n", "agent 'y'")]:
        f = tmp_path / "v.yaml"
        f.write_text(base + body)
        with pytest.raises(ConfigError, match=msg):
            load_config(f, env={})
    f.write_text(base + "agents: {x: {persona: q.md}}\nagent: x\n")
    with pytest.raises(ValueError, match="exactly once"):
        load_config(f, env={}).prompt_text
    f.write_text(base)                                  # no agents at all: the base as it is
    c = load_config(f, env={})
    assert c.agents.default == "default" and c.prompt_text == "Rules.\n"


def test_lines():
    a = Agent(name="r", human_name="Jordan", lines={"reminder": "{text} I remember for you, {human}."})
    assert a.line("reminder", "Reminder: bins.") == "Reminder: bins. I remember for you, Jordan."
    assert a.line("alert", "The pasta timer is done.") == "The pasta timer is done."


async def test_hub_uses_the_devices_agent(cfg, services, toolset, clock):
    """voice-left on agent r: its turns, announcements and reminders use "r/test", in r's words."""
    from test_chain_and_hub import FakeLink, connect
    from homespeak.voice.agents import Agents
    from homespeak.voice.brains.chain import ChainBrain
    from homespeak.voice.brains.llm import ScriptedLLM
    from homespeak.voice.devices.hub import Hub
    from homespeak.voice.reminders.store import ReminderStore
    from homespeak.voice.speech.fake import FakeSTT, FakeTTS
    from homespeak.voice.turnlog.store import TurnLog
    cfg.agents = Agents("default", {"default": Agent(), "r": Agent(name="r", human_name="Jordan", lines={
        "reminder": "{text} I remember for you, {human}."})}, {"voice-left": "r"})
    tts = {"test": FakeTTS(), "r/test": FakeTTS()}
    asked = []

    def factory(n):
        asked.append(n)
        return ChainBrain(n, "S", ScriptedLLM([]), FakeSTT(""), tts[n])
    services.reminders = ReminderStore(now=clock)
    hub = Hub(cfg, services, toolset, factory, TurnLog(None))
    assert hub._brain_key("voice-left") == "r/test" and hub._brain_key("voice-right") == "test"
    assert hub._brain_key("voice-left", "other") == "r/other"
    await services.reminders.add("voice-left", "take out the bins", clock.t - 1, "7 PM")
    sat, link = await connect(hub)
    scr = FakeLink()
    await hub.screen_connected("nightstand-left", scr)
    await services.reminders.fire_due()
    said = "Reminder: take out the bins. I remember for you, Jordan."
    assert {"t": "reply", "text": said, "final": True} in scr.text
    assert tts["r/test"].spoken == [said] and tts["test"].spoken == []
    assert "r/test" in asked and "test" not in asked


def test_leveler_holds_loudness_and_peaks():
    lev = Leveler(level=0.12, max_gain=6.0, ceiling=0.8)
    t = np.arange(1600) / 16000
    quiet = (0.02 * np.sin(2 * np.pi * 220 * t) * 32767).astype(np.int16).tobytes()
    out = b"".join(lev.process(quiet) for _ in range(20))
    y = np.frombuffer(out, np.int16)[-1600:] / 32768
    assert 0.08 < np.sqrt(np.mean(y * y)) < 0.13           # brought up toward the level
    loud = (0.99 * np.sign(np.sin(2 * np.pi * 220 * t)) * 32767).astype(np.int16).tobytes()
    y = np.frombuffer(lev.process(loud), np.int16)[-800:] / 32768
    assert np.abs(y).max() <= 0.81                          # never past the ceiling
    assert lev.process(b"") == b""


class _Echo:
    def __init__(self, text: str):
        self.text = text

    async def synthesize(self, text):
        yield f"fallback:{text}".encode()


async def _collect(tts, text):
    return b"".join([c async for c in tts.synthesize(text)])


async def test_fish_without_a_key_speaks_with_the_fallback(monkeypatch):
    monkeypatch.delenv("FISH_AUDIO_API_KEY", raising=False)
    monkeypatch.delenv("FISH_AUDIO_TOKEN", raising=False)
    assert await _collect(FishTTS("v", fallback=_Echo("")), "hi") == b"fallback:hi"
    with pytest.raises(RuntimeError):
        await _collect(FishTTS("v"), "hi")


async def test_fish_request_and_stream(aiohttp_server, monkeypatch):
    seen = {}
    pcm = np.full(4801, 1000, np.int16).tobytes()

    async def tts(req):
        seen["body"] = await req.json()
        seen["headers"] = dict(req.headers)
        if seen["body"]["text"] == "fail":
            return web.Response(status=402, text="no credit")
        resp = web.StreamResponse()
        await resp.prepare(req)
        for i in range(0, len(pcm), 1001):                  # odd chunk edges split samples
            await resp.write(pcm[i:i + 1001])
        return resp

    app = web.Application()
    app.router.add_post("/v1/tts", tts)
    srv = await aiohttp_server(app)
    monkeypatch.setattr(fish, "URL", str(srv.make_url("/v1/tts")))
    monkeypatch.setenv("FISH_AUDIO_API_KEY", "k")

    out = await _collect(FishTTS("rocky-voice", level=0), "Amaze!")
    assert out == pcm
    b = seen["body"]
    assert (b["reference_id"], b["format"], b["sample_rate"], b["text"]) == ("rocky-voice", "pcm", 16000, "Amaze!")
    assert seen["headers"]["Authorization"] == "Bearer k" and "model" not in {k.lower() for k in seen["headers"]}

    await _collect(FishTTS("v", model="drama-3", level=0), "x")
    assert seen["headers"]["model"] == "drama-3"

    leveled = await _collect(FishTTS("v"), "x")
    assert len(leveled) == len(pcm) and leveled != pcm      # the gain control ran

    assert await _collect(FishTTS("v", fallback=_Echo("")), "fail") == b"fallback:fail"
    with pytest.raises(RuntimeError, match="402"):
        await _collect(FishTTS("v"), "fail")
    assert json.dumps(b)                                     # the body is plain JSON
