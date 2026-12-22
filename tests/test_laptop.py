# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
import asyncio
import hashlib
import json

import numpy as np
import pytest

from homespeak.voice import protocol
from homespeak.voice.laptop.client import Satellite, SoundStore, read_capped, resample_f32
from homespeak.voice.laptop.mixer import Mixer, Ramp, seamless, volume_gain
from homespeak.voice.sounds import nsnd
from homespeak.voice.sounds.catalog import Catalog

RATE = 16000


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_volume_gain():
    assert volume_gain(0) == 0
    assert volume_gain(8) == pytest.approx(1.0)
    assert volume_gain(7) == pytest.approx(10 ** (-4 / 20))
    assert volume_gain(99) == volume_gain(8)


def test_ramp_reaches_target_and_is_monotonic():
    r = Ramp(0.0)
    r.go(1.0, 0.01)
    a = r.block(400, RATE)               # 0.01 s = 160 samples
    assert a[-1] == 1.0 and np.all(np.diff(a) >= 0) and a[0] < 0.05


def test_seamless_loop_has_no_jump():
    rng = np.random.default_rng(0)
    x = np.cumsum(rng.normal(size=RATE * 4)).astype(np.float32)
    x /= np.abs(x).max()
    y = seamless(x, RATE)
    assert abs(y[0] - y[-1]) < 0.05


def test_mixer_speech_sound_duck_and_stop():
    clk = Clock()
    m = Mixer(RATE, now=clk)
    loop = np.full(RATE, 0.5, dtype=np.float32)
    m.play("ocean", loop, volume=8)
    first = m.render(RATE * 3)           # fade in over 2 s
    assert first[0] < 0.01 and first[-1] == pytest.approx(0.5, abs=1e-3)
    assert m.playing
    m.set_duck(True)
    m.render(RATE)
    assert m.render(100)[-1] == pytest.approx(0.5 * 10 ** (-18 / 20), rel=1e-2)
    m.set_duck(False)
    m.add_speech(np.full(160, 0.25, dtype=np.float32))
    out = m.render(RATE)
    assert m.speech_pending() == 0
    m.stop()
    assert not m.playing
    m.render(RATE * 4)
    assert m.sound_id is None and not np.any(m.render(100))


def test_mixer_sleep_timer_fades_out():
    clk = Clock()
    m = Mixer(RATE, now=clk)
    m.play("rain", np.full(RATE, 0.5, dtype=np.float32), volume=8, minutes=1)
    m.render(RATE * 3)
    clk.t += 31                          # inside the last 30 s
    m.render(100)
    assert m.fade.target == 0
    clk.t += 30
    m.render(RATE * 31)
    assert m.sound_id is None


def test_mixer_ring():
    clk = Clock()
    m = Mixer(RATE, now=clk)
    m.ring(5)
    assert m.ringing and np.abs(m.render(RATE)).max() > 0.2
    m.stop_ring()
    assert not np.any(m.render(RATE))


def test_resample():
    x = np.sin(2 * np.pi * 440 * np.arange(RATE) / RATE).astype(np.float32)
    y = resample_f32(x, RATE, 48000)
    assert len(y) == 48000


# ------------------------------------------------------------------------- Satellite against a fake server
class Wire:
    def __init__(self):
        self.text = []
        self.audio = []

    async def send_text(self, s):
        self.text.append(json.loads(s))

    async def send_bytes(self, b):
        self.audio.append(protocol.unpack_audio(b))

    def types(self):
        return [m["t"] for m in self.text]


def make_nsnd(tmp_path, sid="ocean"):
    x = (np.sin(2 * np.pi * 200 * np.arange(24000) / 24000) * 8000).astype(np.int16)
    blob = nsnd.write(tmp_path / f"{sid}.src.nsnd", sid, x, 24000)
    return blob


@pytest.fixture
def sat(tmp_path):
    catalog = Catalog.load("sounds.yaml")
    w = Wire()
    blobs = {}

    async def fetch(url):
        return blobs[url]

    clk = Clock()
    s = Satellite(Mixer(48000, now=clk), SoundStore(tmp_path / "cache", catalog, 48000), w.send_text, w.send_bytes,
                  fetch, now=clk)
    s.wire, s.blobs, s.clock = w, blobs, clk
    return s


async def test_hello_lists_held_and_generated(sat, tmp_path):
    await sat.hello()
    h = sat.wire.text[0]
    assert h["t"] == "hello" and h["caps"]["sounds"] == []
    assert {"surf", "fan", "brown", "pink"} <= set(h["caps"]["generated"])


async def test_turn_flow_streams_mic_only_during_turn(sat):
    pcm = b"\1\0" * 320
    await sat.mic(pcm)
    assert sat.wire.audio == []
    await sat.wake()
    assert sat.wire.text[-1]["t"] == "wake"
    await sat.on_text({"t": "turn_start", "turn": 7})
    await sat.mic(pcm * 2)
    assert [(f.kind, f.turn, f.seq) for f in sat.wire.audio] == [(protocol.KIND_MIC, 7, 1), (protocol.KIND_MIC, 7, 2)]
    assert sat.mixer.duck.target < 1
    spk = protocol.pack_audio(protocol.KIND_SPEAKER, 7, 1, b"\0\x10" * 320)
    sat.on_audio(spk)
    sat.on_audio(protocol.pack_audio(protocol.KIND_SPEAKER, 9, 1, b"\0\x10" * 320))   # stale turn: dropped
    assert sat.mixer.speech_pending() == pytest.approx(0.02, abs=1e-3)
    await sat.on_text({"t": "stop_playback", "turn": 7})
    assert sat.mixer.speech_pending() == 0
    await sat.on_text({"t": "turn_end", "turn": 7, "reason": "done"})
    assert sat.turn is None and sat.mixer.duck.target == 1
    await sat.mic(pcm)
    assert len(sat.wire.audio) == 2


async def test_fetch_checks_hash_then_plays(sat, tmp_path):
    blob = make_nsnd(tmp_path)
    sat.blobs["http://s/sounds/ocean.nsnd"] = blob
    h = hashlib.sha256(blob).hexdigest()[:16]
    await sat._fetch({"t": "sound.fetch", "id": "ocean", "url": "http://s/sounds/ocean.nsnd", "hash": "bad",
                      "then_play": {"sound": "ocean"}})
    assert sat.wire.text[-1] == {"t": "sound.fetched", "id": "ocean", "ok": False}
    await sat._fetch({"t": "sound.fetch", "id": "ocean", "url": "http://s/sounds/ocean.nsnd", "hash": h,
                      "then_play": {"sound": "ocean", "volume": 4}})
    fetched = [m for m in sat.wire.text if m["t"] == "sound.fetched"]
    assert fetched[-1]["ok"]
    st = sat.wire.text[-1]
    assert st["t"] == "sound.state" and st["playing"] and st["sound"] == "ocean" and st["volume"] == 4
    assert sat.sounds.held() == [{"id": "ocean", "hash": h}]


async def test_fetch_checks_the_full_sha256(sat, tmp_path):
    """1.8 (#26): `sha256` (all 64 hex) is checked when sent, and wins over a matching short `hash`; a fetch with no
    hash at all is refused."""
    blob = make_nsnd(tmp_path)
    sat.blobs["http://s/sounds/ocean.nsnd"] = blob
    full = hashlib.sha256(blob).hexdigest()
    bad = full[:63] + ("0" if full[63] != "0" else "1")   # right prefix, wrong file
    for m in ({"hash": full[:16], "sha256": bad}, {}):
        await sat._fetch({"t": "sound.fetch", "id": "ocean", "url": "http://s/sounds/ocean.nsnd", **m})
        assert sat.wire.text[-1] == {"t": "sound.fetched", "id": "ocean", "ok": False}
    assert sat.sounds.held() == []
    await sat._fetch({"t": "sound.fetch", "id": "ocean", "url": "http://s/sounds/ocean.nsnd", "hash": "junk",
                      "sha256": full.upper()})
    assert sat.wire.text[-1] == {"t": "sound.fetched", "id": "ocean", "ok": True}
    assert sat.sounds.held() == [{"id": "ocean", "hash": full[:16]}]


async def test_generated_sound_and_stop(sat):
    await sat.on_text({"t": "sound.play", "sound": "fan", "minutes": 30})
    st = sat.wire.text[-1]
    assert st["playing"] and st["sound"] == "fan" and st["ends_at"] == pytest.approx(sat.clock.t + 1800)
    await sat.on_text({"t": "sound.volume", "level": 6})
    assert sat.wire.text[-1]["volume"] == 6
    await sat.on_text({"t": "sound.stop"})
    assert not sat.wire.text[-1]["playing"]


async def test_unknown_sound_reports_not_playing(sat):
    await sat.on_text({"t": "sound.play", "sound": "rain"})       # not fetched
    assert sat.wire.text[-1]["t"] == "sound.state" and not sat.wire.text[-1]["playing"]


async def test_timer_rings_once_and_enter_silences(sat):
    await sat.on_text({"t": "welcome", "server_time": sat.clock.t + 100, "config": {"follow_up_s": 5},
                       "timers": [{"id": "t1", "label": "tea", "duration_s": 60, "ends_at": sat.clock.t + 160}]})
    await sat.tick()
    assert "timer.rang" not in sat.wire.types()
    sat.clock.t += 61
    await sat.tick()
    await sat.tick()
    assert sat.wire.types().count("timer.rang") == 1 and sat.mixer.ringing
    await sat.wake()                     # Enter while ringing silences it instead of starting a turn
    assert not sat.mixer.ringing and "wake" not in sat.wire.types()


# ------------------------------------------------------------------------- Satellite wired to the real Hub
async def test_laptop_satellite_against_hub(cfg, services, toolset, tmp_path):
    from homespeak.voice.brains.chain import ChainBrain
    from homespeak.voice.brains.llm import LLMEvent, ScriptedLLM
    from homespeak.voice.devices.hub import Hub
    from homespeak.voice.speech.fake import FakeSTT, FakeTTS
    from homespeak.voice.turnlog.store import TurnLog

    services.ha.set_state("light.lamp_left", "on")
    llm = ScriptedLLM([[LLMEvent("tool_call", tool_call={"id": "c1", "name": "ha_control",
                                 "args": {"target": "my lamp", "action": "turn_off"}}), LLMEvent("done")],
                       [LLMEvent("text", text="Done."), LLMEvent("done")]])
    brain = ChainBrain("test", "S", llm, FakeSTT("turn off my lamp"), FakeTTS())
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))

    holder = {}

    class Link:
        closed = False

        async def send_str(self, s):
            await holder["sat"].on_text(protocol.parse(s))

        async def send_bytes(self, b):
            holder["sat"].on_audio(b)

        async def close(self):
            pass

    hsat = await hub.satellite_connected("voice-left", Link())

    async def to_hub_text(s):
        await hub.satellite_message(hsat, protocol.parse(s))

    async def to_hub_bytes(b):
        fr = protocol.unpack_audio(b)
        hub.satellite_audio(hsat, fr.turn, fr.pcm)

    async def fetch(url):
        raise AssertionError("no fetch expected")

    lap = Satellite(Mixer(48000), SoundStore(tmp_path / "c", None, 48000), to_hub_text, to_hub_bytes, fetch)
    holder["sat"] = lap
    got_speech = []
    real_add = lap.mixer.add_speech
    lap.mixer.add_speech = lambda x: (got_speech.append(len(x)), real_add(x))
    await lap.hello()
    hub.turn_done.clear()
    await lap.wake()
    await asyncio.sleep(0.05)
    assert lap.turn == 1
    assert lap.mixer.chime_audible()       # the wake sound (the hub's default) plays; the mic isn't silenced for it
    tone = (np.sin(2 * np.pi * 220 * np.arange(320) / 16000) * 8000).astype("<i2").tobytes()
    for _ in range(12):
        await lap.mic(tone)
    for _ in range(3):
        await lap.mic(b"\0" * 640)
    hsat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert services.ha.state("light.lamp_left")["state"] == "off"
    assert lap.turn is None and lap.phase == "idle"
    assert sum(got_speech) > 0           # the reply audio arrived for playback


def test_sound_store_rejects_bad_ids_and_files(tmp_path):
    from homespeak.voice.laptop.client import MAX_SOUND_BYTES, same_origin
    st = SoundStore(tmp_path / "c", None, 48000)
    blob = make_nsnd(tmp_path)
    for bad in ("../evil", "a/b", "", "X" * 40):
        with pytest.raises(ValueError):
            st.save(bad, blob, None)
    with pytest.raises(ValueError):
        st.save("ocean", b"\0" * (MAX_SOUND_BYTES + 1), None)
    with pytest.raises(Exception):
        st.save("ocean", b"NOPE" + b"\0" * 100, None)
    assert st.loop("../x") is None
    assert same_origin("http://h:8765/sounds/a.nsnd", "http://h:8765")
    assert not same_origin("http://evil:8765/sounds/a.nsnd", "http://h:8765")
    assert not same_origin("file:///etc/passwd", "http://h:8765")


async def test_bad_message_does_not_crash(sat):
    await sat.on_text({"t": "sound.volume", "level": "loud"})
    await sat.on_text({"t": "turn_start"})
    await sat.on_text({"t": "ping"})
    assert sat.wire.text[-1]["t"] == "pong"


async def test_read_capped_reads_every_chunk():
    class Trickle:
        def __init__(self):
            self.chunks = [b"ab", b"cd", b"e"]

        async def read(self, n):
            return self.chunks.pop(0) if self.chunks else b""

    assert await read_capped(Trickle(), 5) == b"abcde"
    with pytest.raises(ValueError):
        await read_capped(Trickle(), 4)


async def test_mic_is_silent_while_a_reply_plays(sat):
    pcm = b"\1\0" * 320
    await sat.on_text({"t": "turn_start", "turn": 3})
    sat.on_audio(protocol.pack_audio(protocol.KIND_SPEAKER, 3, 1, b"\0\x10" * 320))
    await sat.mic(pcm)
    sat.mixer.clear_speech()              # played out: still deaf for the tail
    sat.clock.t += 0.2
    await sat.mic(pcm)
    sat.clock.t += 0.5
    await sat.mic(pcm)
    assert [f.pcm for f in sat.wire.audio] == [bytes(640), bytes(640), pcm]


# ------------------------------------------------------------------------- wake word
class EchoEngine:
    """Stands in for openWakeWord: scores 1.0 for the 1.3 s after a loud chunk, like its feature window."""

    def __init__(self):
        self.chunks = 0
        self.hot = 0

    def predict(self, x):
        self.chunks += 1
        if np.abs(x).max() > 10000:
            self.hot = 16
        self.hot = max(0, self.hot - 1)
        return {"hey_jarvis": 1.0 if self.hot else 0.0}


async def test_wake_word_does_not_fire_again_when_a_turn_ends(sat):
    from homespeak.voice.laptop.client import WakeWord, route_pcm
    wake = WakeWord("hey_jarvis", engine=EchoEngine(), patience=1)
    loud, quiet = b"\0\x70" * 1280, b"\0\0" * 1280               # one 80 ms chunk each
    assert route_pcm(sat, wake, loud) is not None                # "hey jarvis" with no turn open: wake
    wake.cool_until = 0
    await sat.on_text({"t": "turn_start", "turn": 3})
    for _ in range(50):                                          # 4 s of turn: the detector still hears it all
        assert route_pcm(sat, wake, quiet) is None
    assert wake.model.chunks == 51
    await sat.on_text({"t": "turn_end", "turn": 3, "reason": "done"})
    assert route_pcm(sat, wake, quiet) is None                   # nothing left of the old wake word
    wake.cool_until = 0
    assert route_pcm(sat, wake, loud) is not None                # and it still hears a new one
    await asyncio.sleep(0)


async def test_wake_hits_during_a_turn_are_ignored(sat):
    from homespeak.voice.laptop.client import WakeWord, route_pcm
    wake = WakeWord("hey_jarvis", engine=EchoEngine(), patience=1)
    await sat.on_text({"t": "turn_start", "turn": 4})
    assert route_pcm(sat, wake, b"\0\x70" * 1280) is None
    await asyncio.sleep(0)


class ScriptEngine:
    """Stands in for openWakeWord: returns the next score from a list for each 80 ms chunk."""

    def __init__(self, scores):
        self.scores = list(scores)

    def predict(self, x):
        return {"hey_jarvis": self.scores.pop(0) if self.scores else 0.0}


def scores_hits(scores, **kw):
    from homespeak.voice.laptop.client import WakeWord
    wake = WakeWord("hey_jarvis", engine=ScriptEngine(scores), **kw)
    hits = []
    for _ in scores:
        hit = wake.feed(b"\0\0" * 1280)                    # one 80 ms chunk
        if hit:
            hits.append(hit)
    return hits


def test_wake_needs_three_chunks_in_a_row_by_default():
    # a video's near miss: single-chunk spikes, even above the threshold, never wake it
    assert scores_hits([0.1, 0.9, 0.2, 0.7, 0.1, 0.95, 0.96, 0.3, 0.1]) == []
    # a real "hey jarvis": above 0.5 for 6 to 8 chunks; it wakes once, on the third, with the best score so far
    assert scores_hits([0.2, 0.92, 0.98, 0.97, 1.0, 0.99, 0.99, 0.2]) == [("hey_jarvis", 0.98)]


def test_wake_threshold_and_patience_are_settable():
    assert scores_hits([0.45, 0.48, 0.49, 0.4]) == []                         # below 0.5 never counts
    assert scores_hits([0.45, 0.48, 0.49, 0.4], threshold=0.4) == [("hey_jarvis", 0.49)]
    assert scores_hits([0.1, 0.9, 0.1], patience=1) == [("hey_jarvis", 0.9)]
    assert scores_hits([0.9, 0.9, 0.1, 0.9, 0.9, 0.9, 0.9, 0.9], patience=4) == [("hey_jarvis", 0.9)]


def test_wake_fires_once_per_run_and_a_gap_restarts_the_count():
    run = [0.9] * 10
    assert len(scores_hits(run)) == 1
    assert scores_hits([0.9, 0.9, 0.3, 0.9, 0.9, 0.3]) == []


def test_wake_patience_flag(monkeypatch):
    from homespeak.voice.laptop.client import parse_args
    a = parse_args(["--wake-model", "hey_jarvis"])
    assert a.wake_threshold == 0.5 and a.wake_patience == 3
    a = parse_args(["--wake-model", "hey_jarvis", "--wake-threshold", "0.6", "--wake-patience", "4"])
    assert a.wake_threshold == 0.6 and a.wake_patience == 4


def real_wake_word(**kw):
    """The real wake word (onnxruntime and the downloaded models), or a skip where they can't be had. CI's laptop
    install job sets HOMESPEAK_REQUIRE_WAKE_MODEL=1, which turns the skip into a failure."""
    import os
    from homespeak.voice.laptop.client import WakeWord
    try:
        return WakeWord("hey_jarvis", **kw)
    except Exception as e:  # noqa: BLE001
        if os.environ.get("HOMESPEAK_REQUIRE_WAKE_MODEL") == "1":
            raise
        pytest.skip(f"wake word not available (onnxruntime or the model download): {e}")


def test_real_wake_word_forgets_the_wake_word_after_a_turn():
    """openWakeWord's models and buffers, with "hey jarvis" synthesized by Piper (tests/data/hey_jarvis.wav)."""
    import wave
    from pathlib import Path

    wake = real_wake_word(patience=1)
    with wave.open(str(Path(__file__).parent / "data" / "hey_jarvis.wav")) as w:
        said = w.readframes(w.getnframes())
    rng = np.random.default_rng(0)

    def room(seconds):
        return rng.normal(0, 30, int(16000 * seconds)).astype("<i2").tobytes()

    def feed(pcm):
        hits = []
        for i in range(0, len(pcm), 640):                        # 20 ms frames, as the mic delivers them
            hit = wake.feed(pcm[i:i + 640])
            if hit:
                hits.append(hit)
            wake.cool_until = 0                                  # count every hit, not one per 2 s
        return hits

    feed(room(2))
    assert feed(said + room(0.3)), "the synthesized wake word should wake it"
    feed(room(5))                                                # the turn: fed, its hits ignored by route_pcm
    assert feed(room(1)) == []                                   # the turn ended: no hit on the old audio


def test_real_wake_word_wakes_once_with_the_default_patience():
    import wave
    from pathlib import Path
    wake = real_wake_word()
    with wave.open(str(Path(__file__).parent / "data" / "hey_jarvis.wav")) as w:
        said = w.readframes(w.getnframes())
    quiet = np.random.default_rng(1).normal(0, 30, 16000 * 2).astype("<i2").tobytes()
    pcm = quiet + said + quiet
    hits = [h for i in range(0, len(pcm), 640) if (h := wake.feed(pcm[i:i + 640]))]
    assert len(hits) == 1 and hits[0][0] == "hey_jarvis" and hits[0][1] > 0.9
    talk = np.random.default_rng(2).normal(0, 3000, 16000 * 5).astype("<i2").tobytes()   # loud noise: nothing
    assert [h for i in range(0, len(talk), 640) if (h := wake.feed(talk[i:i + 640]))] == []


def test_wake_models_are_checked_against_their_hashes(tmp_path, monkeypatch):
    from homespeak.voice.laptop import wakeword
    served = {}

    class Resp:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self.body

    def urlopen(url, timeout=None):
        served[url] = True
        return Resp(b"not the model")

    monkeypatch.setattr(wakeword.urllib.request, "urlopen", urlopen)
    with pytest.raises(RuntimeError, match="expected"):
        wakeword.fetch("melspectrogram.onnx", wakeword.FEATURE_MODELS["melspectrogram.onnx"], tmp_path)
    assert not list(tmp_path.iterdir())                         # a bad download leaves nothing behind
    assert served == {wakeword.RELEASE + "melspectrogram.onnx": True}
    # a good file already in the cache is used as is, with no download
    import hashlib
    body = b"pretend model"
    monkeypatch.setitem(wakeword.FEATURE_MODELS, "melspectrogram.onnx", hashlib.sha256(body).hexdigest())
    (tmp_path / "melspectrogram.onnx").write_bytes(body)
    served.clear()
    assert wakeword.fetch("melspectrogram.onnx", wakeword.FEATURE_MODELS["melspectrogram.onnx"], tmp_path).exists()
    assert served == {}


def test_unknown_wake_model_is_a_clear_error(tmp_path, monkeypatch):
    from homespeak.voice.laptop import wakeword
    monkeypatch.setattr(wakeword, "fetch", lambda name, digest, d: d / name)
    with pytest.raises(SystemExit, match="not a built-in wake word"):
        wakeword.ensure_models("hey_nobody", tmp_path)
    own = tmp_path / "my_word.onnx"
    own.write_bytes(b"x")
    assert wakeword.ensure_models(str(own), tmp_path)[2:] == (own, "my_word")


@pytest.mark.parametrize("name", ["hey_jarvis", "alexa", "hey_mycroft"])
def test_built_in_wake_words_download_by_name(name, tmp_path, monkeypatch):
    """Each built-in name downloads its own file from the v0.5.1 release, checked against its pinned hash."""
    import hashlib

    from homespeak.voice.laptop import wakeword
    fname, digest = wakeword.WAKE_MODELS[name]
    assert fname == f"{name}_v0.1.onnx" and len(digest) == 64
    bodies = {f: f.encode() for f in [*wakeword.FEATURE_MODELS, fname]}
    for f, body in bodies.items():                          # stand-in files, pinned to their own hashes
        if f in wakeword.FEATURE_MODELS:
            monkeypatch.setitem(wakeword.FEATURE_MODELS, f, hashlib.sha256(body).hexdigest())
    monkeypatch.setitem(wakeword.WAKE_MODELS, name, (fname, hashlib.sha256(bodies[fname]).hexdigest()))
    served = []

    class Resp:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self.body

    def urlopen(url, timeout=None):
        served.append(url)
        return Resp(bodies[url.removeprefix(wakeword.RELEASE)])

    monkeypatch.setattr(wakeword.urllib.request, "urlopen", urlopen)
    _, _, wake, word = wakeword.ensure_models(name, tmp_path)
    assert word == name and wake == tmp_path / fname and wake.read_bytes() == bodies[fname]
    assert served == [wakeword.RELEASE + f for f in ("melspectrogram.onnx", "embedding_model.onnx", fname)]


def test_built_in_wake_words_are_the_three_release_models():
    from homespeak.voice.laptop import wakeword
    assert set(wakeword.WAKE_MODELS) == {"hey_jarvis", "alexa", "hey_mycroft"}     # the names microWakeWord shares
    assert len({d for _, d in wakeword.WAKE_MODELS.values()}) == 3      # each its own pinned file


@pytest.mark.parametrize("name", ["alexa", "hey_mycroft"])
def test_fetch_wake_model_by_name(name, monkeypatch, capsys):
    """voice-laptop --fetch-wake-model --wake-model NAME builds the engine for that name and exits."""
    from homespeak.voice.laptop import wakeword
    made = []

    class Engine:
        def __init__(self, model):
            made.append(model)
            self.name = model

    monkeypatch.setattr(wakeword, "OnnxWakeEngine", Engine)
    from homespeak.voice.laptop.client import main
    main(["--fetch-wake-model", "--wake-model", name])
    assert made == [name] and f"wake word {name}: models ready" in capsys.readouterr().out


def test_wake_sounds_do_not_wake_hey_jarvis():
    """Each wake sound, at every volume, over room noise, scores like the noise itself on the real hey_jarvis model:
    far from 0.5 for 3 chunks in a row. (The client also ignores its wake word while the chime plays.)"""
    pytest.importorskip("onnxruntime")
    from homespeak.voice.laptop.wakeword import FEATURE_MODELS, WAKE_MODELS, OnnxWakeEngine, model_dir
    need = [*FEATURE_MODELS, WAKE_MODELS["hey_jarvis"][0]]
    if not all((model_dir() / n).exists() for n in need):
        pytest.skip("wake-word models not downloaded (voice-laptop --fetch-wake-model)")
    from homespeak.voice.sounds import wake
    eng = OnnxWakeEngine("hey_jarvis")
    for sid in wake.SOUNDS:
        x = wake.render(sid)
        for vol in (8, 5, 2):
            rng = np.random.default_rng(vol)
            parts = []
            for _ in range(4):
                parts += [rng.normal(0, 200, 16000), x * 32767 * wake.volume_gain(vol) + rng.normal(0, 200, len(x))]
            a = np.concatenate(parts).clip(-32768, 32767).astype(np.int16)
            eng.reset()
            scores = [eng.predict(a[i:i + 1280])["hey_jarvis"] for i in range(0, len(a) - 1280, 1280)]
            assert max(scores) < 0.45, (sid, vol, max(scores))
            runs = max((len(r) for r in "".join("1" if s >= 0.5 else "0" for s in scores).split("0")), default=0)
            assert runs == 0, (sid, vol)


async def test_laptop_preroll_keeps_its_order_on_a_slow_socket(tmp_path):
    """The socket stalls during the pre-roll flush: live audio and a turn_start that come meanwhile wait their turn,
    and nothing is lost or reordered (the hub drops turn-0 frames once numbered ones came)."""
    sent, frames = [], []
    gate = asyncio.Event()
    clk = Clock()

    async def text(s):
        sent.append(protocol.parse(s))

    async def binary(b):
        await gate.wait()
        await asyncio.sleep(0)                               # every send yields, as a busy socket does
        frames.append(protocol.unpack_audio(b))

    async def fetch(url):
        raise AssertionError

    lap = Satellite(Mixer(48000), SoundStore(tmp_path / "c", None, 48000), text, binary, fetch, now=clk)
    lap.wake_sound = {"sound": "off", "volume": 0}
    for i in range(10):
        await lap.mic(bytes([i, 0]) * 320)
    w = asyncio.ensure_future(lap.wake("hey_jarvis", 0.9))
    await asyncio.sleep(0)
    live = [asyncio.ensure_future(lap.mic(bytes([100 + i, 0]) * 320)) for i in range(3)]
    await asyncio.sleep(0)
    await lap.on_text({"t": "turn_start", "turn": 5})
    live.append(asyncio.ensure_future(lap.mic(bytes([103, 0]) * 320)))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(w, *live)
    assert sent[-1]["t"] == "wake" and sent[-1]["pre_ms"] == 200
    assert [f.pcm[0] for f in frames] == list(range(10)) + [100, 101, 102, 103]
    # everything queued before turn_start stays turn 0 even though it went out after it (the hub cuts the wake
    # word from turn-0 frames and checks it on them); only what came after is numbered
    assert [f.turn for f in frames] == [0] * 13 + [5]


async def test_laptop_preroll_wake_word_and_after(tmp_path):
    """#82: idle mic audio is kept (1.5 s); a wake sends pre_ms and those frames as turn 0, then the live mic as
    turn 0 until turn_start; turn_reject stops it; push-to-talk sends nothing from before the press."""
    from homespeak.voice.laptop.client import PRE_ROLL_S, WAKING_S
    sent, frames = [], []
    clk = Clock()

    async def text(s):
        sent.append(protocol.parse(s))

    async def binary(b):
        frames.append(protocol.unpack_audio(b))

    async def fetch(url):
        raise AssertionError

    lap = Satellite(Mixer(48000), SoundStore(tmp_path / "c", None, 48000), text, binary, fetch, now=clk)
    lap.wake_sound = {"sound": "off", "volume": 0}
    for i in range(100):                                     # 2 s of idle audio in 20 ms frames
        await lap.mic(bytes([i % 256, 0]) * 320)
    assert frames == []
    await lap.wake("hey_jarvis", 0.9)
    assert sent[-1]["t"] == "wake" and sent[-1]["pre_ms"] == int(PRE_ROLL_S * 1000)
    assert len(frames) == 75 and all(f.turn == 0 for f in frames) and frames[0].pcm[0] == 25   # the last 1.5 s
    await lap.mic(b"\x07\x00" * 320)
    assert len(frames) == 76 and frames[-1].turn == 0
    await lap.on_text({"t": "turn_start", "turn": 5})
    await lap.mic(b"\x07\x00" * 320)
    assert frames[-1].turn == 5
    await lap.on_text({"t": "turn_end", "turn": 5, "reason": "done"})
    frames.clear()
    await lap.mic(b"\x01\x00" * 320)
    assert frames == []                                      # idle again: into the ring
    await lap.wake("hey_jarvis", 0.9)
    assert sent[-1]["pre_ms"] == 20 and len(frames) == 1     # only what came after the turn
    await lap.on_text({"t": "turn_reject", "reason": "other_device"})
    frames.clear()
    await lap.mic(b"\x01\x00" * 320)
    assert frames == []
    await lap.wake("push_to_talk", 1.0)
    assert sent[-1]["pre_ms"] == 0 and frames == []
    clk.t += WAKING_S + 0.1                                  # nobody answered: it stops sending
    await lap.mic(b"\x01\x00" * 320)
    assert frames == []
