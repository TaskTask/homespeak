# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Speaker recognition (nightstand-voice #14): the voiceprint store, matching, enrollment by voice and from the page,
"my phone" / "my car" from who is talking, the turn log, and that nothing security-sensitive ever reads it.

The model here is a fake (a voice is a tone; its embedding says which pitch). The real model runs on synthetic
voices in tests/test_speakers_model.py when it is installed. No real voices anywhere."""
import asyncio
import json
import os
import re
import sqlite3
import stat
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.brains.llm import ScriptedLLM
from homespeak.voice.config import ConfigError, Features, parse_cars, parse_phones, parse_speakers
from homespeak.voice.devices.hub import Hub
from homespeak.voice.speakers import commands
from homespeak.voice.speakers.recognizer import (PAD_FRAMES, Match, Settings, Speakers, speaker_of, speech_frames,
                                                 speech_only)
from homespeak.voice.speakers.store import SpeakerStore
from homespeak.voice.speech.fake import FakeTTS
from homespeak.voice.tools.base import Conversation, DeviceContext, ToolContext
from homespeak.voice.turnlog.store import TurnLog, TurnRecord

from test_chain_and_hub import DONE, connect, feed, text, tool
from test_homespeak import cfgdir, web_client  # noqa: F401 (fixtures)
from test_endings import SeqSTT, ended, wait_follow_up

RATE = 16000
PITCH = {"alex": 140.0, "sam": 240.0, "stranger": 400.0, "alex-twin": 150.0}


def voice(who: str, seconds: float = 1.6, quiet: float = 0.2) -> bytes:
    """A "voice": a tone at the person's pitch with two harmonics, quiet on each side."""
    t = np.arange(int(seconds * RATE)) / RATE
    f = PITCH[who]
    x = 0.3 * np.sin(2 * np.pi * f * t) + 0.1 * np.sin(4 * np.pi * f * t) + 0.05 * np.sin(6 * np.pi * f * t)
    pad = np.zeros(int(quiet * RATE))
    return (np.concatenate([pad, x, pad]) * 32767).astype("<i2").tobytes()


class FakeEmbedder:
    """The embedding says which pitch it heard: a bump over 64 pitch bins (close pitches score close)."""
    model_id = "fake-v1"

    def __init__(self):
        self.calls = 0

    def embed(self, samples: np.ndarray) -> np.ndarray:
        self.calls += 1
        spec = np.abs(np.fft.rfft(samples * np.hanning(len(samples))))
        f0 = np.argmax(spec[: len(spec) // 4]) * RATE / len(samples)
        bins = np.arange(64)
        v = np.exp(-0.5 * ((bins - (np.log2(max(f0, 50) / 50) * 16)) / 1.5) ** 2).astype(np.float32)
        return v / np.linalg.norm(v)


def make_speakers(tmp_path, settings=None, emb=None) -> Speakers:
    st = settings or Settings()
    e = emb or FakeEmbedder()
    return Speakers(SpeakerStore(tmp_path / "speakers.json"), lambda: st, lambda: e)


def enroll(sp, who, as_=None, via="web:test", replace=True):
    return sp.enroll_sync(as_ or who, [voice(who), voice(who, 1.4), voice(who, 1.8)], via, replace)


# ------------------------------------------------------------------ matching and enrollment
def test_does_nothing_until_someone_enrolls(tmp_path):
    loads = []
    sp = Speakers(SpeakerStore(tmp_path / "s.json"), Settings, lambda: loads.append(1))
    assert not sp.active and sp.identify_sync(voice("alex")) is None
    sp.warm()
    assert loads == []                                      # the model isn't even loaded
    assert asyncio.run(sp.identify(voice("alex"))) is None


def test_enroll_then_identify(tmp_path):
    sp = make_speakers(tmp_path)
    assert enroll(sp, "alex").ok and enroll(sp, "sam").ok and sp.active
    m = sp.identify_sync(voice("alex", 2.0))
    assert m.person == "alex" and m.reason == "match" and m.score > 0.9 and m.second < 0.2
    assert sp.identify_sync(voice("sam")).person == "sam"
    m = sp.identify_sync(voice("stranger"))
    assert m.person is None and m.reason == "low_score"          # never guesses
    m = sp.identify_sync(voice("alex", 0.5))
    assert m.person is None and m.reason == "too_short"
    log = m.log()
    assert set(log) <= {"person", "score", "reason", "seconds", "ms", "best", "second"}


def test_close_call_is_no_match(tmp_path):
    sp = make_speakers(tmp_path, Settings(threshold=0.3, margin=0.1))
    assert enroll(sp, "alex").ok
    sp.store.add("twin", sp.store.people["alex"].prints[0])          # the same print under another name
    m = sp.identify_sync(voice("alex"))
    assert m.person is None and m.reason == "close_call"


def test_enrollment_checks(tmp_path):
    sp = make_speakers(tmp_path)
    r = sp.enroll_sync("alex", [voice("alex"), voice("alex", 0.5), voice("alex", 0.4)], "web:t", True)
    assert not r.ok and r.reason == "too_few" and "alex" not in sp.store.people
    r = sp.enroll_sync("alex", [voice("alex"), voice("sam"), voice("alex")], "web:t", True)
    assert not r.ok and r.reason == "inconsistent"
    assert enroll(sp, "alex").ok
    r = enroll(sp, "alex", as_="sam")                               # alex's voice under a second name
    assert not r.ok and r.reason == "sounds_like" and r.other == "alex"
    r = enroll(sp, "stranger", as_="alex", via="voice:voice-left", replace=False)   # someone else, by voice
    assert not r.ok and r.reason == "not_the_same"
    assert enroll(sp, "alex", via="voice:voice-left", replace=False).ok      # alex again, from a nightstand
    assert [p.via for p in sp.store.people["alex"].prints] == ["web:test", "voice:voice-left"]
    assert enroll(sp, "stranger", as_="alex", replace=True).ok       # the page may replace it


def test_off_without_the_model(tmp_path):
    sp = Speakers(SpeakerStore(tmp_path / "s.json"), Settings, lambda: None)
    assert not sp.available and sp.enroll_sync("alex", [voice("alex")] * 3, "web:t", True).reason == "off"


def test_store_is_private_has_no_audio_and_deletes(tmp_path):
    sp = make_speakers(tmp_path)
    enroll(sp, "alex")
    p = tmp_path / "speakers.json"
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    data = json.loads(p.read_text())
    pr = data["people"]["alex"]["prints"][0]
    assert set(pr) == {"embedding", "via", "at", "samples", "seconds", "model"} and len(pr["embedding"]) == 64
    assert sp.store.summary()[0]["person"] == "alex"
    other = SpeakerStore(p)                                  # `homespeak speakers delete` while the server runs
    assert other.delete("alex")
    assert "alex" not in sp.store.people and not sp.active
    assert not sp.delete("alex")


def test_prints_from_another_model_dont_count(tmp_path):
    sp = make_speakers(tmp_path)
    enroll(sp, "alex")
    sp2 = Speakers(SpeakerStore(tmp_path / "speakers.json"), Settings,
                   lambda: SimpleNamespace(model_id="other", embed=FakeEmbedder().embed))
    assert sp2.identify_sync(voice("alex")) is None


def test_speech_only_drops_quiet():
    pcm = voice("alex", 1.0, quiet=1.0)
    # the speech and 200 ms either side (word edges stay in); the seconds of speech are the speech alone
    assert len(speech_only(pcm)) / RATE == pytest.approx(1.0 + 2 * PAD_FRAMES * 0.02, abs=0.03)
    samples, seconds = speech_frames(pcm)
    assert seconds == pytest.approx(1.0, abs=0.05)
    assert len(speech_only(b"")) == 0 and speech_frames(b"")[1] == 0.0
    assert len(speech_only(voice("alex", 1.0, quiet=0))) / RATE == pytest.approx(1.0, abs=0.03)


def test_padding_doesnt_wrap_around():
    """Speech at the very end of a clip doesn't pull frames from its start (np.roll did)."""
    x = np.zeros(RATE, dtype=np.float32)
    x[-3200:] = 0.3 * np.sin(2 * np.pi * 200 * np.arange(3200) / RATE)
    s = speech_only((x * 32767).astype("<i2").tobytes())
    assert len(s) == 3200 + PAD_FRAMES * 320


async def test_speaker_of_waits_for_recognition_and_never_raises():
    assert await speaker_of(DeviceContext("d", "r")) is None
    assert await speaker_of(DeviceContext("d", "r", speaker="sam")) == "sam"

    async def later(m, delay=0.05):
        await asyncio.sleep(delay)
        return m
    dev = DeviceContext("d", "r", speaker_task=asyncio.create_task(later(Match("alex", "alex", 0.8))))
    assert await speaker_of(dev) == "alex"
    dev = DeviceContext("d", "r", speaker_task=asyncio.create_task(later(Match(None, "alex", 0.4))))
    assert await speaker_of(dev) is None
    dev = DeviceContext("d", "r", speaker_task=asyncio.create_task(later(Match("alex"), 5)))
    assert await speaker_of(dev, wait_s=0.05) is None

    async def boom():
        raise RuntimeError("x")
    assert await speaker_of(DeviceContext("d", "r", speaker_task=asyncio.create_task(boom()))) is None


# ------------------------------------------------------------------ the words and the people
@pytest.mark.parametrize("said, want", [
    ("learn my voice", ("learn", "")), ("Learn my voice, I'm Alex.", ("learn", "alex")),
    ("hey jarvis, can you learn my voice please", ("learn", "")), ("remember me", ("learn", "")),
    ("learn my voice for Sam", ("learn", "sam")), ("set up voice recognition for Sam", ("learn", "sam")),
    ("recognize the voice of Sam", ("learn", "sam")), ("learn who I am", ("learn", "")),
    ("who am I?", ("who", "")), ("do you recognize my voice", ("who", "")), ("who's talking", ("who", ""))])
def test_voice_commands(said, want):
    assert commands.voice_command(said) == want


@pytest.mark.parametrize("said", ["remember me to call mom", "remember to buy milk", "save me", "learn French",
                                  "who is at the door", "who's this", "who sings this", "learn my voice teacher's name",
                                  "what's my name", "send that to my phone", ""])
def test_not_voice_commands(said):
    assert commands.voice_command(said) is None


def test_people_and_names():
    f = Features(phones=parse_phones({"people": {"alex": {"notify": "mobile_app_a", "aliases": ["dad"]},
                                                  "sam": {"notify": "mobile_app_s", "say": "Sam"}}}),
                 cars=parse_cars({"vehicles": {"truck": {"provider": "rivian", "device_id": "abcdef123",
                                                         "drivers": ["jo"]}}}))
    known = commands.people(f, {"kim": None})
    assert sorted(known) == ["alex", "jo", "kim", "sam"]
    assert commands.find_person(known, "Dad") == ("alex", "Alex")
    assert commands.find_person(known, "sam lee") == ("sam", "Sam")
    assert commands.find_person(known, "pat") == (None, "")
    assert commands.find_person({}, "Pat") == ("pat", "Pat")         # nobody set up: a name is its own key
    assert commands.said_name("it's Sam.") == "sam" and commands.said_name("I'm Alex") == "alex"


def test_config():
    assert parse_speakers(None) == Settings()
    s = parse_speakers({"threshold": 0.6, "margin": 0.15, "voice_enrollment": False})
    assert s.threshold == 0.6 and s.margin == 0.15 and s.voice_enrollment is False and s.enabled
    for bad in ({"threshold": 2}, {"enabled": "yes"}, {"colour": 1}, {"min_seconds": "x"}, ["x"]):
        with pytest.raises(ConfigError):
            parse_speakers(bad)
    f = Features.parse({"speakers": {"enabled": False}})
    assert f.speakers.enabled is False and Features().merged({}).speakers is None


# ------------------------------------------------------------------ the turn log
def test_turn_log_keeps_who_spoke_and_upgrades_an_old_log(tmp_path):
    db = tmp_path / "turns.sqlite"
    old = sqlite3.connect(db)
    old.execute("CREATE TABLE turns (id TEXT PRIMARY KEY, started_at REAL, heard TEXT)")
    old.execute("INSERT INTO turns (id, started_at, heard) VALUES ('t0', 1, 'hi')")
    old.commit()
    old.close()
    log = TurnLog(db)
    assert log.get("t0").speaker == {}
    log.save(TurnRecord(id="t1", started_at=2, speaker={"person": "alex", "score": 0.81, "reason": "match"}))
    assert log.get("t1").speaker["person"] == "alex"


# ------------------------------------------------------------------ the hub: enrollment by voice, "my phone"
def tone_frames(who, seconds=1.6):
    pcm = voice(who, seconds, quiet=0)
    return [pcm[i:i + 640] for i in range(0, len(pcm) - 639, 640)]


@pytest.fixture
def two_phones(services, tmp_path):
    services.features = Features(phones=parse_phones({"people": {
        "alex": {"notify": "mobile_app_alex", "platform": "ios"},
        "sam": {"notify": "mobile_app_sam", "platform": "android", "say": "Sam"}}}))
    services.speakers = make_speakers(tmp_path)
    return services


@pytest.fixture
def make_hub(cfg, two_phones, toolset):
    def make(responses, texts):
        llm = ScriptedLLM(responses)
        brain = ChainBrain("test", "S", llm, SeqSTT(texts), FakeTTS())
        hub = Hub(cfg, two_phones, toolset, lambda n: brain, TurnLog(None))
        hub.llm = llm
        return hub
    return make


async def speak(hub, sat, who, seconds=1.6):
    at = sat.turn
    await feed(hub, sat, tone_frames(who, seconds))
    await asyncio.sleep(0.02)
    at.queue.put_nowait(None)


def heard(hub):
    return [(r.heard, r.reply, [c["name"] for c in r.tool_calls]) for r in reversed(hub.turnlog.recent(20))]


async def test_learn_my_voice_on_a_nightstand(make_hub, two_phones):
    hub = make_hub([], ["learn my voice", "it's Sam", "the quick brown fox", "what's the weather",
                        "send the shopping list"])
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await speak(hub, sat, "sam")
    for _ in range(4):
        await wait_follow_up(sat)
        await speak(hub, sat, "sam")
    await ended(hub)
    assert hub.llm.requests == []                            # the model never heard any of it
    log = heard(hub)
    assert [h[1] for h in log] == [
        "Sure. Who's speaking? Say your name.",
        f"OK Sam, I'll learn your voice. Repeat each sentence after me. First: {commands.PHRASES[0]}",
        f"Now: {commands.PHRASES[1]}", f"Now: {commands.PHRASES[2]}", "Got it, Sam. I'll know your voice now."]
    assert all(h[2] == ["learn_voice"] for h in log)
    last = hub.turnlog.recent(1)[0].tool_calls[0]["result"]
    assert last["ok"] and last["person"] == "sam" and last["samples"] == 3
    sp = two_phones.speakers
    assert [p.via for p in sp.store.people["sam"].prints] == ["voice:voice-left"]
    assert "speaking" in link.types() and link.audio                   # said aloud, in the agent's voice
    assert hub.convs["voice-left"].conv.enroll is None


async def test_never_mind_stops_an_enrollment_and_keeps_nothing(make_hub, two_phones):
    hub = make_hub([], ["learn my voice I'm Alex", "the quick brown fox", "never mind"])
    sat, _ = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await speak(hub, sat, "alex")
    await wait_follow_up(sat)
    await speak(hub, sat, "alex")
    await wait_follow_up(sat)
    await speak(hub, sat, "alex")
    await ended(hub)
    assert "alex" not in two_phones.speakers.store.people and hub.llm.requests == []
    assert heard(hub)[-1][2] == ["end_conversation"]


async def test_an_unknown_name_isnt_enrolled(make_hub, two_phones):
    hub = make_hub([], ["learn my voice for Pat"])
    sat, _ = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await speak(hub, sat, "alex")
    await ended(hub)
    assert heard(hub)[-1][1] == "I don't know Pat here. The people set up are Alex or Sam."
    assert not two_phones.speakers.store.people


async def test_a_short_phrase_is_asked_again(make_hub, two_phones):
    hub = make_hub([], ["learn my voice I'm Alex", "the"])
    sat, _ = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await speak(hub, sat, "alex")
    await wait_follow_up(sat)
    await speak(hub, sat, "alex", seconds=0.4)
    await wait_follow_up(sat)
    assert heard(hub)[-1][1] == f"I didn't catch enough of that. Again: {commands.PHRASES[0]}"
    await hub.cancel_turn(sat)


async def test_voice_enrollment_can_be_turned_off(make_hub, two_phones):
    two_phones.speakers.settings = lambda: Settings(voice_enrollment=False)
    hub = make_hub([], ["learn my voice"])
    sat, _ = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await speak(hub, sat, "alex")
    await ended(hub)
    assert "turned off" in heard(hub)[-1][1]


async def test_my_phone_goes_to_who_is_talking(make_hub, two_phones):
    enroll(two_phones.speakers, "alex")
    enroll(two_phones.speakers, "sam")
    hub = make_hub([[tool("send_to_phone", {})], [text("Sent it to your phone."), DONE]], ["send that to my phone"])
    sat, _ = await connect(hub)
    dc = hub._conversation("voice-left")
    from homespeak.voice.tools import phone
    phone.remember(dc.conv, phone.Share("answer", "Weather", "Rain later."))
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await speak(hub, sat, "sam")
    await ended(hub)
    notes = [c for c in two_phones.ha.calls if c.domain == "notify"]
    assert [c.service for c in notes] == ["mobile_app_sam"]
    rec = hub.turnlog.recent(1)[0]
    assert rec.speaker["person"] == "sam" and rec.speaker["reason"] == "match" and rec.speaker["score"] > 0.9
    assert rec.tool_calls[0]["result"]["to"] == "the user's own phone"


async def test_an_unknown_voice_still_asks_whose_phone(make_hub, two_phones):
    enroll(two_phones.speakers, "alex")
    hub = make_hub([[tool("send_to_phone", {})], [text("Whose phone, Alex's or Sam's?"), DONE]],
                   ["send that to my phone"])
    sat, _ = await connect(hub)
    from homespeak.voice.tools import phone
    phone.remember(hub._conversation("voice-left").conv, phone.Share("answer", "Weather", "Rain later."))
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await speak(hub, sat, "stranger")
    await ended(hub)
    rec = hub.turnlog.recent(1)[0]
    assert rec.tool_calls[0]["result"].get("needs_person") and not two_phones.ha.calls
    assert rec.speaker["person"] is None and rec.speaker["reason"] == "low_score"


async def test_nobody_enrolled_changes_nothing(make_hub, two_phones):
    emb = FakeEmbedder()
    two_phones.speakers = make_speakers(Path(two_phones.speakers.store.path).parent / "x", emb=emb)
    hub = make_hub([[text("Hi."), DONE]], ["hello"])
    sat, _ = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await speak(hub, sat, "alex")
    await ended(hub)
    assert hub.turnlog.recent(1)[0].speaker == {} and emb.calls == 0


async def test_who_am_i(make_hub, two_phones):
    enroll(two_phones.speakers, "alex")
    hub = make_hub([], ["who am I"])
    sat, _ = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await speak(hub, sat, "alex")
    await wait_follow_up(sat)
    assert heard(hub)[-1][1] == "You sound like Alex." and hub.llm.requests == []
    await hub.cancel_turn(sat)


async def test_my_car_goes_to_who_is_talking(services, tmp_path, toolset):
    from homespeak.voice.cars.base import Destination
    from homespeak.voice.travel.base import Point
    from homespeak.voice.tools import phone
    services.features = Features(cars=parse_cars({"vehicles": {
        "truck": {"provider": "rivian", "device_id": "truck01", "drivers": ["alex"]},
        "van": {"provider": "rivian", "device_id": "van0001", "drivers": ["sam"]}}}))
    sp = make_speakers(tmp_path)
    enroll(sp, "alex")
    enroll(sp, "sam")
    m = await sp.identify(voice("sam"))
    conv = Conversation(turn_index=1)
    phone.remember(conv, phone.Share("route", "Route to School", "", place=Destination("School", "1 Main", Point(47.0, -122.0))))
    ctx = ToolContext(services, DeviceContext("voice-left", "bedroom", speaker_task=asyncio.create_task(
        asyncio.sleep(0, m))), conv)
    r = (await toolset.call("send_to_car", {}, ctx)).result
    assert r.get("car") == "van" and r["dry_run"], r


# ------------------------------------------------------------------ never for security
def test_safe_mode_never_reads_who_is_talking():
    src = Path(__file__).parents[1] / "src" / "homespeak" / "voice"
    for f in ("ha/safety.py", "tools/ha_tools.py", "tools/good_night.py", "ha/entities.py"):
        code = (src / f).read_text()
        code = re.sub(r'""".*?"""', "", code, flags=re.S)                # the docstrings may say why
        assert "speaker_of" not in code and "speaker_task" not in code and ".speaker" not in code, f


async def test_a_recognised_voice_cant_unlock(toolset):
    from test_safe_mode import call, make
    ha, ctx = make()
    ctx.device.speaker = "alex"
    ctx.device.speaker_task = asyncio.create_task(asyncio.sleep(0, Match("alex", "alex", 0.99)))
    for target, action in (("front door", "unlock"), ("garage door", "open")):
        r = await call(toolset, ctx, "ha_control", target=target, action=action)
        assert r["refused"] == "safe_mode", (target, action, r)
    assert not ha.calls


# ------------------------------------------------------------------ the page: list, enroll, delete
async def test_control_api_voices(tmp_path, aiohttp_client, two_phones):
    from homespeak.voice.control import control_app
    srv = SimpleNamespace(services=two_phones)
    c = await aiohttp_client(control_app(srv, lambda: None, "tok"))
    A = {"Authorization": "Bearer tok"}
    v = await (await c.get("/voices", headers=A)).json()
    assert v["available"] and not v["active"] and [p["person"] for p in v["people"]] == ["alex", "sam"]
    assert v["phrases"] == commands.PHRASES and v["needed"] == 3
    clips = [voice("alex"), voice("alex", 1.4), voice("alex", 1.8)]
    q = ",".join(str(len(x)) for x in clips)
    r = await c.post(f"/voices/alex/enroll?clips={q}&user=admin", data=b"".join(clips), headers=A)
    assert r.status == 200 and (await r.json())["ok"], await r.text()
    assert two_phones.speakers.store.people["alex"].prints[0].via == "web:admin"
    r = await c.post(f"/voices/sam/enroll?clips={q}", data=b"".join(clips), headers=A)
    assert r.status == 422 and (await r.json())["reason"] == "sounds_like"
    r = await c.post("/voices/sam/enroll?clips=10", data=b"".join(clips), headers=A)
    assert r.status == 422
    r = await c.post(f"/voices/Bad%20Name/enroll?clips={q}", data=b"".join(clips), headers=A)
    assert r.status == 422
    assert (await c.delete("/voices/alex", headers=A)).status == 200
    assert (await c.delete("/voices/alex", headers=A)).status == 404
    assert (await c.get("/voices")).status == 401


async def test_web_voices_are_for_the_page_or_the_whole_api(web_client):
    from test_homespeak import S, T, signin
    assert (await web_client.get("/api/settings/voices", headers=S)).status == 403      # a scoped token: never
    assert (await web_client.delete("/api/settings/voices/alex", headers=S)).status == 403
    assert (await web_client.get("/api/settings/voices", headers=T)).status != 403      # the whole API (D137)
    assert (await web_client.get("/api/settings/voices")).status == 401
    h = await signin(web_client)
    r = await web_client.post("/api/settings/voices/alex/enroll?clips=3", data=b"abc", headers=h)
    assert r.status == 400                                                      # odd bytes: not PCM16


# ------------------------------------------------------------------ the page's Talk tab
@pytest.fixture
def make_chat(cfg, two_phones, toolset):
    from homespeak.voice.speech.fake import FakeSTT
    from homespeak.voice.webchat import WebChat

    def make(responses, stt_text=""):
        llm = ScriptedLLM(responses)
        brain = ChainBrain("b", "S", llm, FakeSTT(stt_text), FakeTTS())
        chat = WebChat(Hub(cfg, two_phones, toolset, lambda n: brain, TurnLog(None)))
        chat.llm = llm
        return chat
    return make


class Sink(list):
    async def __call__(self, ev):
        self.append(ev)


async def test_push_to_talk_says_who_spoke_and_my_phone_uses_it(make_chat, two_phones):
    enroll(two_phones.speakers, "alex")
    enroll(two_phones.speakers, "sam")
    chat = make_chat([[tool("send_to_phone", {})], [text("Sent."), DONE]], stt_text="send that to my phone")
    from homespeak.voice.tools import phone
    dc = chat._conv("admin|c1|default")
    phone.remember(dc.conv, phone.Share("answer", "Weather", "Rain later."))
    await chat.run(Sink(), user="admin", agent=None, conversation="c1", pcm=voice("alex"))
    assert [c.service for c in two_phones.ha.calls if c.domain == "notify"] == ["mobile_app_alex"]
    assert chat.hub.turnlog.recent(1)[0].speaker["person"] == "alex"


async def test_chat_learn_my_voice_points_to_the_page_and_who_am_i(make_chat, two_phones):
    chat = make_chat([], stt_text="who am I")
    out = Sink()
    await chat.run(out, user="admin", agent=None, conversation="c1", text="learn my voice")
    assert "Settings, Voices" in out[-1]["text"] and chat.llm.requests == []
    enroll(two_phones.speakers, "sam")
    out = Sink()
    await chat.run(out, user="admin", agent=None, conversation="c1", text="who am I?")
    assert "tap the mic" in out[-1]["text"]
    out = Sink()
    await chat.run(out, user="admin", agent=None, conversation="c1", pcm=voice("sam"))
    assert out[-1]["text"] == "You sound like Sam." and chat.llm.requests == []
    rec = chat.hub.turnlog.recent(1)[0]
    assert rec.reply == "You sound like Sam." and rec.tool_calls[0]["name"] == "who_am_i"


async def test_matched_voiceprint_overrides_human_name_in_prompt_and_context(cfg, two_phones, toolset, tmp_path):
    """When speaker recognition matches a voiceprint on a turn, that person's spoken name overrides human_name /
    {human} in the turn's system prompt and is included in the turn's Now: context. Unmatched turns fall back
    cleanly to the agent's configured human_name, and the Speaker: line says nobody is recognised."""
    from homespeak.voice.agents import Agent, Agents
    persona = tmp_path / "rocky.md"
    persona.write_text("Your human is {human}.\n{rules}\nCall your human {human}.")
    cfg.prompt_path = tmp_path / "base.md"
    cfg.prompt_path.write_text("Base rules.")
    cfg.agents = Agents("rocky", {"rocky": Agent(name="rocky", persona_path=persona, human_name="Jordan",
                                                 persona_text=persona.read_text())})
    enroll(two_phones.speakers, "alex")
    enroll(two_phones.speakers, "sam")

    # 1. Matched voice ("sam" -> say: "Sam") overrides {human} ("Jordan" -> "Sam"), and the context says how
    llm = ScriptedLLM([[text("Hi Sam."), DONE]])
    brain = ChainBrain("test", cfg.prompt_for("rocky"), llm, SeqSTT(["good morning"]), FakeTTS())
    hub = Hub(cfg, two_phones, toolset, lambda n: brain, TurnLog(None))
    sat, _ = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await speak(hub, sat, "sam")
    await ended(hub)
    assert len(llm.requests) == 1
    req = llm.requests[0]
    assert "Your human is Sam." in req["system"] and "Call your human Sam." in req["system"]
    assert "Jordan" not in req["system"]
    assert "Speaker: Sam (recognised by voice, match " in req["messages"][-1]["text"]

    # 2. Unmatched voice ("stranger") falls back cleanly to configured human_name ("Jordan"), said to be a default
    llm2 = ScriptedLLM([[text("Hi Jordan."), DONE]])
    brain2 = ChainBrain("test", cfg.prompt_for("rocky"), llm2, SeqSTT(["good morning"]), FakeTTS())
    hub2 = Hub(cfg, two_phones, toolset, lambda n: brain2, TurnLog(None))
    sat2, _ = await connect(hub2)
    await hub2.start_turn(sat2, tap=True)
    hub2.turn_done.clear()
    await speak(hub2, sat2, "stranger")
    await ended(hub2)
    assert len(llm2.requests) == 1
    req2 = llm2.requests[0]
    assert "Your human is Jordan." in req2["system"] and "Call your human Jordan." in req2["system"]
    assert "Speaker: not identified (a weak voice match, " in req2["messages"][-1]["text"]
    assert "Jordan is only the default name" in req2["messages"][-1]["text"]


async def test_push_to_talk_matched_voiceprint_overrides_human_name(cfg, two_phones, toolset, tmp_path):
    """Push-to-talk on the Talk tab also overrides {human} and context when a voiceprint matches, while typed
    messages fall back to human_name."""
    from homespeak.voice.agents import Agent, Agents
    from homespeak.voice.speech.fake import FakeSTT
    from homespeak.voice.webchat import WebChat

    persona = tmp_path / "rocky.md"
    persona.write_text("Your human is {human}.\n{rules}")
    cfg.prompt_path = tmp_path / "base.md"
    cfg.prompt_path.write_text("Base rules.")
    cfg.agents = Agents("rocky", {"rocky": Agent(name="rocky", persona_path=persona, human_name="Jordan",
                                                 persona_text=persona.read_text())})
    enroll(two_phones.speakers, "alex")
    llm = ScriptedLLM([[text("Hi Alex."), DONE], [text("Hi Jordan."), DONE]])
    brain = ChainBrain("test", cfg.prompt_for("rocky"), llm, FakeSTT("hello"), FakeTTS())
    chat = WebChat(Hub(cfg, two_phones, toolset, lambda n: brain, TurnLog(None)))

    await chat.run(Sink(), user="admin", agent="rocky", conversation="c1", pcm=voice("alex"))
    assert "Your human is Alex." in llm.requests[0]["system"]
    assert "Speaker: Alex (recognised by voice, match " in llm.requests[0]["messages"][-1]["text"]

    await chat.run(Sink(), user="admin", agent="rocky", conversation="c2", text="hello")
    assert "Your human is Jordan." in llm.requests[1]["system"]
    assert ("Speaker: not identified (typed, and this sign-in isn't one of the household's people). Jordan is "
            "only the default name") in llm.requests[1]["messages"][-1]["text"]


def test_speaker_say_capitalizes_unlisted_person_key():
    from homespeak.voice.speakers.commands import speaker_say
    f = Features(phones=parse_phones({"people": {"jordan": {"notify": "mobile_app_r", "say": "Jordan"}}}))
    assert speaker_say("jordan", f) == "Jordan"
    assert speaker_say("jordan", f) == "Jordan"
    assert speaker_say("mary_jane", f) == "Mary Jane"



# ------------------------------------------------------------------ the page's sign-in is who "me" is (D56 to D58)
def test_a_sign_in_maps_to_a_person_only_by_logins():
    """D61: only an explicit logins: list maps a sign-in to a person; D62: the local admin login is nobody."""
    from homespeak.voice.speakers.identity import login_person
    f = Features(phones=parse_phones({"people": {
        "jordan": {"notify": "mobile_app_r", "logins": ["Jordan@Example.com", "jordan"]},
        "sam": {"notify": "mobile_app_s"}}}))
    assert login_person(f, "jordan@example.com") == "jordan" and login_person(f, "Jordan") == "jordan"
    assert login_person(f, "sam") is None           # no logins: Sam's key is not a sign-in (D61)
    for nobody in ("", None, "api:agent", "oidc:api:x", "stranger", "admin"):
        assert login_person(f, nobody) is None, nobody
    plain = Features(phones=parse_phones({"people": {"admin": {"notify": "mobile_app_a"}, "sam": "mobile_app_s"}}))
    assert login_person(plain, "admin") is None     # the local login is nobody (D62), even as a person's key
    assert login_person(Features(), "sam") is None
    with pytest.raises(ConfigError, match="both"):
        parse_phones({"people": {"a": {"notify": "x", "logins": "same"}, "b": {"notify": "y", "logins": ["same"]}}})
    with pytest.raises(ConfigError, match="API token"):
        parse_phones({"people": {"a": {"notify": "x", "logins": ["api:agent"]}}})
    with pytest.raises(ConfigError, match="logins"):
        parse_phones({"people": {"a": {"notify": "x", "logins": {"u": 1}}}})


def test_the_voice_checks_the_sign_in_but_doesnt_decide_it():
    from homespeak.voice.speakers.identity import web_identity
    assert web_identity("alex", None) == ("alex", "sign-in")
    assert web_identity("alex", Match(None, "alex", 0.52, reason="low_score")) == ("alex", "sign-in")
    assert web_identity("alex", Match(None, "sam", 0.5, reason="low_score")) == ("alex", "sign-in")
    assert web_identity("alex", Match(None, reason="too_short")) == ("alex", "sign-in")
    assert web_identity("alex", Match("alex", "alex", 0.7, reason="match")) == ("alex", "sign-in+voice")
    assert web_identity("alex", Match("sam", "sam", 0.7, reason="match")) == (None, "conflict")
    assert web_identity(None, Match("sam", "sam", 0.7, reason="match")) == ("sam", "voice")
    assert web_identity(None, Match(None, "sam", 0.4, reason="low_score")) == (None, "")


async def test_speaker_of_is_the_sign_in_unless_the_voice_is_clearly_someone_else():
    """The one answer every "my ..." tool and D44's gate read: in a signed-in browser, the sign-in person."""
    def dev(m=None):
        return DeviceContext("web", "", signed_in="alex", speaker="alex",
                             speaker_task=asyncio.create_task(asyncio.sleep(0, m)) if m is not None else None)
    assert await speaker_of(dev()) == "alex"
    assert await speaker_of(dev(Match(None, "alex", 0.5, reason="low_score"))) == "alex"
    assert await speaker_of(dev(Match("sam", "sam", 0.8, reason="match"))) is None


@pytest.fixture
def signed_in_chat(cfg, two_phones, toolset, tmp_path):
    """The Talk tab with rocky ({human}: "Jordan" by default) and alex signing in as "alex@example.com"."""
    from homespeak.voice.agents import Agent, Agents
    from homespeak.voice.speech.fake import FakeSTT
    from homespeak.voice.webchat import WebChat
    two_phones.features = Features(phones=parse_phones({"people": {
        "alex": {"notify": "mobile_app_alex", "logins": ["alex@example.com"]},
        "sam": {"notify": "mobile_app_sam", "platform": "android", "say": "Sam"}}}))
    persona = tmp_path / "rocky.md"
    persona.write_text("Your human is {human}.\n{rules}")
    cfg.prompt_path = tmp_path / "base.md"
    cfg.prompt_path.write_text("Base rules.")
    cfg.agents = Agents("rocky", {"rocky": Agent(name="rocky", persona_path=persona, human_name="Jordan",
                                                 persona_text=persona.read_text())})

    def make(responses, stt_text=""):
        llm = ScriptedLLM(responses)
        brain = ChainBrain("test", cfg.prompt_for("rocky"), llm, FakeSTT(stt_text), FakeTTS())
        chat = WebChat(Hub(cfg, two_phones, toolset, lambda n: brain, TurnLog(None)))
        chat.llm = llm
        return chat
    return make


def _share(chat, user, conv="c1"):
    from homespeak.voice.tools import phone
    phone.remember(chat._conv(f"{user}|{conv}|rocky").conv, phone.Share("answer", "Weather", "Rain later."))


async def test_typed_turns_are_the_signed_in_person(signed_in_chat, two_phones):
    enroll(two_phones.speakers, "alex")
    enroll(two_phones.speakers, "sam")
    chat = signed_in_chat([[tool("send_to_phone", {})], [text("Sent."), DONE]])
    _share(chat, "alex@example.com")
    out = Sink()
    await chat.run(out, user="alex@example.com", agent="rocky", conversation="c1", text="send that to my phone")
    req = chat.llm.requests[0]
    assert "Your human is Alex." in req["system"] and req["messages"][-1]["text"].count(
        "Speaker: Alex (signed in on this web page; typed).") == 1
    assert [c.service for c in two_phones.ha.calls if c.domain == "notify"] == ["mobile_app_alex"]
    rec = chat.hub.turnlog.recent(1)[0]
    assert rec.speaker == {"signed_in": "alex", "as": "alex", "via": "sign-in"}
    who = [e for e in out if e["t"] == "who"][0]
    assert who == {"t": "who", "as": "Alex", "via": "sign-in", "signed_in": "Alex", "voice": None}
    assert out[-1]["t"] == "done" and out[-1]["who"] == who


async def test_spoken_turns_check_the_voice_and_keep_the_sign_in(signed_in_chat, two_phones):
    enroll(two_phones.speakers, "alex")
    enroll(two_phones.speakers, "sam")
    chat = signed_in_chat([[text("Hi."), DONE], [text("Hi."), DONE]], stt_text="hello there")
    out = Sink()
    await chat.run(out, user="alex@example.com", agent="rocky", conversation="c1", pcm=voice("alex"))
    rec = chat.hub.turnlog.recent(1)[0]
    assert rec.speaker["via"] == "sign-in+voice" and rec.speaker["person"] == "alex" and rec.speaker["as"] == "alex"
    assert [e for e in out if e["t"] == "who"][0]["voice"]["reason"] == "match"
    # an unclear voice (a stranger, or a mic that sounds different): still the signed-in person, and said so
    out = Sink()
    await chat.run(out, user="alex@example.com", agent="rocky", conversation="c1", pcm=voice("stranger"))
    rec = chat.hub.turnlog.recent(1)[0]
    assert rec.speaker["via"] == "sign-in" and rec.speaker["as"] == "alex" and rec.speaker["reason"] == "low_score"
    assert "Your human is Alex." in chat.llm.requests[1]["system"]
    assert chat.llm.requests[1]["messages"][-1]["text"].count(
        "Speaker: Alex (signed in on this web page; the voice alone wasn't enough to tell") == 1
    assert "Speaker: Alex (signed in on this web page; the voice matches too, " in \
        chat.llm.requests[0]["messages"][-1]["text"]


async def test_someone_elses_clear_voice_in_a_signed_in_browser_is_nobodys(signed_in_chat, two_phones):
    """Signed in as Alex, Sam talking: Sam isn't taken as Alex for Alex's personal things, and Sam's voice doesn't
    get Sam's either in Alex's browser. "My phone" asks whose."""
    enroll(two_phones.speakers, "alex")
    enroll(two_phones.speakers, "sam")
    chat = signed_in_chat([[tool("send_to_phone", {})], [text("Whose phone?"), DONE]], stt_text="send that to my phone")
    _share(chat, "alex@example.com")
    out = Sink()
    await chat.run(out, user="alex@example.com", agent="rocky", conversation="c1", pcm=voice("sam"))
    rec = chat.hub.turnlog.recent(1)[0]
    assert rec.speaker["via"] == "conflict" and rec.speaker["as"] is None and rec.speaker["person"] == "sam"
    assert rec.tool_calls[0]["result"].get("needs_person") and not two_phones.ha.calls
    assert ("Speaker: not identified (signed in as Alex, but the voice clearly sounds like Sam)"
            in chat.llm.requests[0]["messages"][-1]["text"])
    assert "Alex" not in chat.llm.requests[0]["system"]


async def test_who_am_i_on_the_page_says_the_sign_in(signed_in_chat, two_phones):
    enroll(two_phones.speakers, "alex")
    enroll(two_phones.speakers, "sam")
    chat = signed_in_chat([], stt_text="who am I")
    out = Sink()
    await chat.run(out, user="alex@example.com", agent="rocky", conversation="c1", text="who am I?")
    assert out[-1]["text"] == "You're signed in as Alex." and chat.llm.requests == []
    out = Sink()
    await chat.run(out, user="alex@example.com", agent="rocky", conversation="c1", pcm=voice("alex"))
    assert out[-1]["text"] == "You're signed in as Alex, and your voice matches."
    out = Sink()
    await chat.run(out, user="alex@example.com", agent="rocky", conversation="c1", pcm=voice("sam"))
    assert "you sound like Sam" in out[-1]["text"]
    out = Sink()
    await chat.run(out, user="alex@example.com", agent="rocky", conversation="c1", pcm=voice("alex", 0.5))
    assert "too short" in out[-1]["text"]


async def test_control_api_chat_me(aiohttp_client, two_phones):
    from homespeak.voice.control import control_app
    from homespeak.voice.webchat import WebChat
    two_phones.features = Features(phones=parse_phones({"people": {
        "alex": {"notify": "mobile_app_alex", "logins": ["alex@example.com"]}}}))
    srv = SimpleNamespace(services=two_phones, webchat=WebChat(SimpleNamespace(services=two_phones)))
    c = await aiohttp_client(control_app(srv, lambda: None, "tok"))
    A = {"Authorization": "Bearer tok"}
    assert await (await c.get("/chat/me?user=alex@example.com", headers=A)).json() == {
        "ok": True, "user": "alex@example.com", "person": "alex", "say": "Alex"}
    assert (await (await c.get("/chat/me?user=admin", headers=A)).json())["person"] is None
    assert (await c.get("/chat/me?user=admin")).status == 401


async def test_a_fallback_retry_keeps_the_voice_that_clashed(cfg, signed_in_chat, two_phones, toolset):
    """The first brain fails after hearing Sam in Alex's browser; the fallback answers the words as text, and they
    are still nobody's: Sam doesn't become Alex because the retry has no audio."""
    from homespeak.voice.speech.fake import FakeSTT
    enroll(two_phones.speakers, "alex")
    enroll(two_phones.speakers, "sam")
    chat = signed_in_chat([], stt_text="send that to my phone")       # the first brain's model raises
    first = chat.hub.brain_factory("x")
    fb_llm = ScriptedLLM([[tool("send_to_phone", {})], [text("Whose phone?"), DONE]])
    fallback = ChainBrain("fb", first.system_prompt if hasattr(first, "system_prompt") else "S", fb_llm,
                          FakeSTT(""), FakeTTS())
    cfg.fallback_brain = "fb"
    chat.hub.brain_factory = lambda n: fallback if n == "fb" else first
    _share(chat, "alex@example.com")
    out = Sink()
    await chat.run(out, user="alex@example.com", agent="rocky", conversation="c1", pcm=voice("sam"))
    assert out[-1]["t"] == "done" and fb_llm.requests, out[-1]
    rec = chat.hub.turnlog.recent(1)[0]
    assert rec.speaker["via"] == "conflict" and rec.tool_calls[0]["result"].get("needs_person")
    assert not two_phones.ha.calls and "Speaker: not identified (signed in as Alex" in fb_llm.requests[0]["messages"][-1]["text"]


def test_speaker_line_says_who_and_how_or_that_nobody_is():
    """D65: every turn's context tells the model who is talking and how the server knows, or honestly that nobody is."""
    from homespeak.voice.speakers.identity import speaker_line
    say = lambda k: k.title()  # noqa: E731
    clear, weak = Match("alex", "alex", 0.712, reason="match"), Match(None, "alex", 0.52, reason="low_score")
    assert speaker_line(say, "alex", None, False, "Jordan") == "Speaker: Alex (signed in on this web page; typed)."
    assert speaker_line(say, "alex", clear, True) == "Speaker: Alex (signed in on this web page; the voice matches too, 0.71)."
    assert "the voice alone wasn't enough" in speaker_line(say, "alex", weak, True)
    assert speaker_line(say, None, clear, True, "Jordan") == "Speaker: Alex (recognised by voice, match 0.71)."
    assert speaker_line(say, None, weak, True, "Jordan") == (
        "Speaker: not identified (a weak voice match, 0.52, not enough to tell). Jordan is only the default name, "
        "not someone the server recognised.")
    assert speaker_line(say, None, weak, True) == "Speaker: not identified (a weak voice match, 0.52, not enough to tell)."
    assert "too short to tell" in speaker_line(say, None, Match(None, reason="too_short"), True)
    assert "too close to tell apart" in speaker_line(say, None, Match(None, "alex", 0.6, 0.55, reason="close_call"), True)
    assert "voice recognition is off" in speaker_line(say, None, None, True, "", "voice recognition is off")
    assert "typed, and this sign-in isn't one" in speaker_line(say, None, None, False)
    conflict = speaker_line(say, "alex", Match("sam", "sam", 0.8, reason="match"), True, "Jordan")
    assert conflict.startswith("Speaker: not identified (signed in as Alex, but the voice clearly sounds like Sam)")


async def test_a_device_turn_without_recognition_still_says_nobody_is_identified(cfg, two_phones, toolset, tmp_path):
    """No voices enrolled: the model is told nobody is identified (and Rocky's {human} is only the default)."""
    from homespeak.voice.agents import Agent, Agents
    persona = tmp_path / "rocky.md"
    persona.write_text("Your human is {human}.\n{rules}")
    cfg.prompt_path = tmp_path / "base.md"
    cfg.prompt_path.write_text("Base rules.")
    cfg.agents = Agents("rocky", {"rocky": Agent(name="rocky", persona_path=persona, human_name="Jordan",
                                                 persona_text=persona.read_text())})
    llm = ScriptedLLM([[text("Hi."), DONE]])
    brain = ChainBrain("test", cfg.prompt_for("rocky"), llm, SeqSTT(["good morning"]), FakeTTS())
    hub = Hub(cfg, two_phones, toolset, lambda n: brain, TurnLog(None))
    sat, _ = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await speak(hub, sat, "alex")
    await ended(hub)
    msg_text = llm.requests[0]["messages"][-1]["text"]
    assert "Speaker: not identified (" in msg_text and "Jordan is only the default name" in msg_text
