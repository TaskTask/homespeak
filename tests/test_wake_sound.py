# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The wake sound: the chimes, the per-device setting, night, the config the server sends, the laptop client
playing it (and gating its own mic and wake word around it), and the Devices page saving it."""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import wave
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest
import yaml

from homespeak.voice import protocol
from homespeak.voice.config import ConfigError, load_config
from homespeak.voice.devices.hub import Hub
from homespeak.voice.laptop.client import CHIME_TAIL_S, Satellite, SoundStore, WakeWord, route_pcm
from homespeak.voice.laptop.mixer import Mixer
from homespeak.voice.sounds import wake
from homespeak.voice.turnlog.store import TurnLog

ROOT = Path(__file__).parent.parent
DATA = Path(__file__).parent / "data"
UI_WAKE = ROOT / "src" / "homespeak" / "core" / "ui" / "wake"
TZ = "America/Los_Angeles"


def at(h: int, m: int = 0, day: int = 17) -> float:
    return dt.datetime(2026, 12, day, h, m, tzinfo=ZoneInfo(TZ)).timestamp()


# ------------------------------------------------------------------------------------------- the chimes
@pytest.mark.parametrize("sid", list(wake.SOUNDS))
def test_chimes_are_short_clean_and_above_speech(sid):
    x = wake.render(sid)
    assert len(x) / wake.RATE < 0.25
    assert abs(x[0]) < 1e-3 and abs(x[-1]) < 1e-3          # no click at either end
    assert np.abs(x).max() == pytest.approx(wake.PEAK, rel=1e-3)
    spec = np.abs(np.fft.rfft(x)) ** 2
    hz = np.fft.rfftfreq(len(x), 1 / wake.RATE)
    assert spec[hz < 500].sum() / spec.sum() < 0.01        # nothing down where voices carry most energy


@pytest.mark.parametrize("sid", list(wake.SOUNDS))
def test_committed_wavs_match_the_recipes(sid):
    """src/homespeak/core/ui/wake/<id>.wav is what `voice-sounds wake` writes (16 kHz mono 16-bit)."""
    with wave.open(io.BytesIO((UI_WAKE / f"{sid}.wav").read_bytes())) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16000)
        got = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(int)
    want = np.frombuffer(wake.pcm16(sid), "<i2").astype(int)
    assert len(got) == len(want) and np.abs(got - want).max() <= 1, "run `voice-sounds wake` and commit the files"


def test_no_stray_wavs():
    assert sorted(p.stem for p in UI_WAKE.glob("*.wav")) == sorted(wake.SOUNDS)


# ------------------------------------------------------------------------------------------- the setting
def test_parse_defaults_off_and_errors():
    assert wake.parse(None) == wake.WakeSound("soft", 5, 2)
    assert wake.parse(False).sound == "off" and wake.parse("off").sound == "off"
    assert wake.parse({"sound": "bell", "volume": 7, "night_volume": 0}) == wake.WakeSound("bell", 7, 0)
    assert wake.parse({"volume": "3"}).volume == 3
    for bad in ({"sound": "klaxon"}, {"volume": 9}, {"volume": -1}, {"volume": 2.5}, {"volume": True},
                {"loud": 1}, "yes", 3):
        with pytest.raises(wake.WakeSoundError):
            wake.parse(bad)


def test_to_yaml_keeps_only_changes():
    assert wake.to_yaml(wake.WakeSound()) is None
    assert wake.to_yaml(wake.WakeSound("off", 5, 2)) == {"sound": "off"}
    assert wake.to_yaml(wake.WakeSound("bell", 5, 0)) == {"sound": "bell", "night_volume": 0}


def test_what_the_device_is_told():
    ws = wake.WakeSound("soft", 6, 2)
    assert ws.at(False) == {"sound": "soft", "volume": 6}
    assert ws.at(True) == {"sound": "soft", "volume": 2}
    assert wake.WakeSound("soft", 6, 0).at(True) == {"sound": "off", "volume": 0}      # off at night
    assert wake.WakeSound("off", 6, 2).at(False) == {"sound": "off", "volume": 0}


# ------------------------------------------------------------------------------------------- night
def test_night_window_over_midnight_and_in_the_day():
    s, e = 21 * 60, 7 * 60
    assert wake.is_night(at(22), s, e, TZ) and wake.is_night(at(3), s, e, TZ)
    assert not wake.is_night(at(7), s, e, TZ) and not wake.is_night(at(12), s, e, TZ)
    assert wake.is_night(at(21), s, e, TZ) and not wake.is_night(at(20, 59), s, e, TZ)
    assert wake.is_night(at(13), 12 * 60, 14 * 60, TZ) and not wake.is_night(at(15), 12 * 60, 14 * 60, TZ)
    assert not wake.is_night(at(13), 600, 600, TZ)
    assert wake.next_change(at(12), s, e, TZ) == at(21)
    assert wake.next_change(at(22), s, e, TZ) == at(7, day=18)
    assert wake.next_change(at(21), s, e, TZ) == at(7, day=18)


def test_clock_minutes_takes_yaml_sexagesimal():
    assert wake.clock_minutes("21:30", "x") == 21 * 60 + 30
    assert wake.clock_minutes(yaml.safe_load("t: 21:00")["t"], "x") == 21 * 60     # unquoted 21:00 is 1260
    for bad in ("25:00", "9pm", "", 99999, None):
        with pytest.raises(wake.WakeSoundError):
            wake.clock_minutes(bad, "x")


# ------------------------------------------------------------------------------------------- config
def _cfg(tmp_path, devices: str, extra: str = "") -> Path:
    text = (DATA / "voice.yaml").read_text()
    text = text.replace("devices:\n  voice-left: { room: bedroom, screen: nightstand-left }\n"
                        "  voice-right: { room: bedroom, screen: nightstand-right }\n", devices) + extra
    for f in DATA.iterdir():
        if f.name != "voice.yaml" and f.is_file():
            (tmp_path / f.name).write_bytes(f.read_bytes())
    p = tmp_path / "voice.yaml"
    p.write_text(text.replace("prompt: ../../prompts/base.md", f"prompt: {ROOT / 'prompts' / 'base.md'}"))
    return p


def test_config_reads_each_devices_wake_sound_and_night(tmp_path):
    p = _cfg(tmp_path, "devices:\n  a: { room: bedroom, wake_sound: { sound: bell, volume: 6 } }\n"
                       "  b: { room: bedroom, wake_sound: off }\n  c: { room: bedroom }\n",
             'night: { start: "22:30", end: 06:15 }\n')
    cfg = load_config(p, env={})
    assert cfg.devices["a"].wake_sound == wake.WakeSound("bell", 6, 2)
    assert cfg.devices["b"].wake_sound.sound == "off"
    assert cfg.devices["c"].wake_sound == wake.WakeSound()
    assert (cfg.night.start_min, cfg.night.end_min) == (22 * 60 + 30, 6 * 60 + 15)


@pytest.mark.parametrize("devices,extra", [
    ("devices:\n  a: { room: bedroom, wake_sound: { sound: klaxon } }\n", ""),
    ("devices:\n  a: { room: bedroom, wake_sound: { volume: 11 } }\n", ""),
    ("devices:\n  a: { room: bedroom }\n", "night: { start: late, end: '07:00' }\n"),
])
def test_config_refuses_bad_values(tmp_path, devices, extra):
    with pytest.raises(ConfigError):
        load_config(_cfg(tmp_path, devices, extra), env={})


# ------------------------------------------------------------------------------------------- the server
class FakeLink:
    def __init__(self):
        self.text: list[dict] = []

    async def send_str(self, s):
        import json
        self.text.append(json.loads(s))

    async def send_bytes(self, b):
        pass

    async def close(self, *, code=1000, message=b""):
        pass


async def _hello(hub, name="voice-left"):
    link = FakeLink()
    sat = await hub.satellite_connected(name, link)
    await hub.satellite_message(sat, {"t": "hello", "proto": protocol.PROTO, "fw": "t", "caps": {}, "mute": False})
    return sat, link


async def test_welcome_carries_the_wake_sound_and_floor(cfg, services, toolset, clock):
    clock.t = at(12)
    cfg.devices["voice-left"].wake_sound = wake.WakeSound("bell", 6, 1)
    hub = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))
    sat, link = await _hello(hub)
    c = link.text[0]["config"]
    assert link.text[0]["t"] == "welcome" and link.text[0]["proto"] == protocol.PROTO
    assert c["wake_sound"] == {"sound": "bell", "volume": 6} and c["min_wake_score"] == 0.5
    _, link2 = await _hello(hub, "voice-right")
    assert link2.text[0]["config"]["wake_sound"] == {"sound": "soft", "volume": 5}     # the default: on


async def test_config_is_pushed_at_night_and_on_a_change_only(cfg, services, toolset, clock):
    clock.t = at(20, 59)
    hub = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))
    sat, link = await _hello(hub)
    assert await hub.push_config() == []                        # nothing changed: nothing sent
    clock.t = at(21, 0)
    assert await hub.push_config() == ["voice-left"]
    assert link.text[-1] == {"t": "config", "config": {**link.text[0]["config"], "wake_sound": {"sound": "soft",
                                                                                                "volume": 2}}}
    cfg.devices["voice-left"].wake_sound = wake.WakeSound("soft", 5, 0)        # a save: off at night
    await hub.push_config()
    assert link.text[-1]["config"]["wake_sound"] == {"sound": "off", "volume": 0}
    clock.t = at(7, day=18)
    await hub.push_config()
    assert link.text[-1]["config"]["wake_sound"] == {"sound": "soft", "volume": 5}


async def test_night_watch_wakes_at_the_boundary(cfg, services, toolset, clock, monkeypatch):
    clock.t = at(20, 0)
    hub = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))
    sat, link = await _hello(hub)
    slept = []
    real_sleep = asyncio.sleep

    async def fake_sleep(s):
        slept.append(s)
        clock.t += s
        if len(slept) > 1:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr("homespeak.voice.devices.hub.asyncio.sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        await hub.night_watch()
    assert slept[0] == pytest.approx(3600.0)                     # 21:00 (sleeps at most an hour, then looks again)
    assert slept[1] == pytest.approx(3600.0)                     # the next change is 07:00: an hour at a time
    assert link.text[-1]["t"] == "config" and link.text[-1]["config"]["wake_sound"]["volume"] == 2


# ------------------------------------------------------------------------------------------- the laptop client
class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class Wire:
    def __init__(self):
        self.text, self.audio = [], []

    async def send_text(self, s):
        self.text.append(protocol.parse(s))

    async def send_bytes(self, b):
        self.audio.append(protocol.unpack_audio(b))

    def types(self):
        return [m["t"] for m in self.text]


@pytest.fixture
def lap(tmp_path):
    clk = Clock()
    w = Wire()

    async def fetch(url):
        raise AssertionError

    s = Satellite(Mixer(48000, now=clk), SoundStore(tmp_path / "c", None, 48000), w.send_text, w.send_bytes, fetch,
                  now=clk)
    s.wire, s.clock = w, clk
    return s


async def _welcome(lap, ws=None, floor=0.5):
    cfg = {"follow_up_s": 5, "min_wake_score": floor}
    if ws is not None:
        cfg["wake_sound"] = ws
    await lap.on_text({"t": "welcome", "server_time": lap.clock.t, "config": cfg, "timers": []})


async def test_chime_plays_at_once_on_an_accepted_wake(lap):
    await _welcome(lap, {"sound": "soft", "volume": 5})
    await lap.wake("hey_jarvis", 0.8)
    assert lap.mixer.chime_audible() and lap.wire.types()[-1] == "wake"     # before the server has answered
    out = lap.mixer.render(48000)
    n = int(len(wake.render("soft")) * 3)
    assert np.abs(out[:n]).max() == pytest.approx(wake.PEAK * wake.volume_gain(5), rel=0.05)
    assert not np.any(out[n + 10:]) and not lap.mixer.chime_audible()        # once, then quiet


@pytest.mark.parametrize("ws,score,muted", [
    (None, 0.9, False),                                   # an older server: says nothing, so nothing plays
    ({"sound": "off", "volume": 0}, 0.9, False),
    ({"sound": "soft", "volume": 0}, 0.9, False),
    ({"sound": "soft", "volume": 5}, 0.4, False),         # under the server's floor: the server would ignore it
    ({"sound": "soft", "volume": 5}, 0.9, True),          # muted: no wake at all
])
async def test_no_chime(lap, ws, score, muted):
    await _welcome(lap, ws)
    lap.mute = muted
    await lap.wake("hey_jarvis", score)
    assert not lap.mixer.chime_audible()


async def test_no_chime_while_a_turn_is_open_or_a_timer_rings(lap):
    await _welcome(lap, {"sound": "soft", "volume": 5})
    await lap.on_text({"t": "turn_start", "turn": 3})
    await lap.wake("hey_jarvis", 0.9)
    assert not lap.mixer.chime_audible()
    await lap.on_text({"t": "turn_end", "turn": 3, "reason": "done"})
    lap.mixer.ring(5.0)
    await lap.wake()                                       # the talk button stops the ring instead
    assert not lap.mixer.chime_audible() and not lap.mixer.ringing


async def test_one_chime_per_wake_and_nothing_more_on_a_reject(lap):
    await _welcome(lap, {"sound": "soft", "volume": 5})
    await lap.wake("hey_jarvis", 0.9)
    lap.mixer.render(48000)
    lap.clock.t += 0.5
    await lap.wake("hey_jarvis", 0.9)                      # a second wake before the turn opened
    assert not lap.mixer.chime_audible()
    await lap.on_text({"t": "turn_reject", "reason": "other_device"})
    assert not lap.mixer.chime_audible() and not np.any(lap.mixer.render(4800))   # no second, "error" sound
    lap.clock.t += 2
    await lap.wake("hey_jarvis", 0.9)
    assert lap.mixer.chime_audible()


async def test_config_message_changes_it_live(lap):
    await _welcome(lap, {"sound": "soft", "volume": 5})
    await lap.on_text({"t": "config", "config": {"min_wake_score": 0.5, "wake_sound": {"sound": "off", "volume": 0}}})
    await lap.wake("hey_jarvis", 0.9)
    assert not lap.mixer.chime_audible()
    lap.clock.t += 2
    await lap.on_text({"t": "config", "config": {"min_wake_score": 0.5, "wake_sound": {"sound": "bell", "volume": 2}}})
    await lap.wake("hey_jarvis", 0.9)
    assert lap.mixer.chime_audible()


async def test_mic_goes_through_during_the_chime_by_default(lap):
    """Silencing the mic for the chime cost the first word of a request said in one breath (Dec 17): by default the
    words go up as they are; only the wake word is ignored while the chime plays."""
    await _welcome(lap, {"sound": "soft", "volume": 8})
    await lap.wake("hey_jarvis", 0.9)
    await lap.on_text({"t": "turn_start", "turn": 4})
    loud = (np.full(320, 9000, dtype="<i2")).tobytes()
    await lap.mic(loud)
    assert lap.mixer.chime_audible() and lap.chime_guard() and lap.wire.audio[-1].pcm == loud


async def test_mic_is_silent_while_the_chime_plays_with_the_gate(lap):
    lap.gate_chime = True
    await _welcome(lap, {"sound": "soft", "volume": 8})
    await lap.wake("hey_jarvis", 0.9)
    await lap.on_text({"t": "turn_start", "turn": 4})
    loud = (np.full(320, 9000, dtype="<i2")).tobytes()
    await lap.mic(loud)
    assert lap.wire.audio[-1].pcm == bytes(640)            # the chime's in the mic: silence goes up
    length = len(wake.render("soft")) / wake.RATE
    lap.mixer.render(48000)                                # the chime has played out
    lap.clock.t += length + CHIME_TAIL_S - 0.05
    await lap.mic(loud)
    assert lap.wire.audio[-1].pcm == bytes(640)            # still in the tail (latency, echo)
    lap.clock.t += 0.1
    await lap.mic(loud)
    assert lap.wire.audio[-1].pcm == loud                  # then the person's words go through untouched


class OneShotEngine:
    """A wake engine that scores every chunk 0.9: a hit after `patience` chunks."""
    name = "hey_jarvis"

    def predict(self, chunk):
        return {"hey_jarvis": 0.9}


async def test_wake_word_is_not_heard_while_the_chime_plays(lap):
    await _welcome(lap, {"sound": "soft", "volume": 5})
    ww = WakeWord("x", engine=OneShotEngine(), patience=3)
    await lap.wake("hey_jarvis", 0.9)                       # chime playing
    ww.cool_until = 0.0
    hits = [route_pcm(lap, ww, bytes(2560)) for _ in range(3)]
    assert hits == [None, None, None]                      # the third chunk would have woken it
    lap.mixer.render(48000)
    lap.clock.t += 1.0
    ww.cool_until = 0.0
    ww.runs.clear()
    hits = [route_pcm(lap, ww, bytes(2560)) for _ in range(3)]
    assert hits[-1] == ("hey_jarvis", 0.9)                 # afterwards it hears wakes again
    await asyncio.sleep(0)


async def test_laptop_and_hub_together(cfg, services, toolset, clock, tmp_path):
    """The laptop gets the wake sound from the real hub's welcome and plays it on its own wake."""
    clock.t = at(12)
    hub = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))
    holder = {}

    class Link:
        async def send_str(self, s):
            await holder["lap"].on_text(protocol.parse(s))

        async def send_bytes(self, b):
            pass

        async def close(self):
            pass

    hsat = await hub.satellite_connected("voice-left", Link())

    async def up(s):
        await hub.satellite_message(hsat, protocol.parse(s))

    async def nothing(b):
        pass

    lap = Satellite(Mixer(48000), SoundStore(tmp_path / "c", None, 48000), up, nothing, None)
    holder["lap"] = lap
    await lap.hello()
    assert lap.wake_sound == {"sound": "soft", "volume": 5} and lap.min_wake_score == 0.5
    lap.chime(0.9)
    assert lap.mixer.chime_audible()
