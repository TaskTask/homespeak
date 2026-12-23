# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Ending the conversation ("stop listening", "never mind", "stop") and how long the mic stays open after a reply.

The owner, Dec 14 2026 (laptop client): "I asked it to stop listening, but it keeps the mic on." Each "stop listening" got
a short spoken reply, and any reply opened a follow-up window; then room noise held the last one open for 15+ s."""
import asyncio

import pytest

from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.brains.llm import ScriptedLLM
from homespeak.voice.devices.endings import ending
from homespeak.voice.devices.hub import Hub
from homespeak.voice.speech.fake import FakeTTS
from homespeak.voice.turnlog.store import TurnLog
from homespeak.voice.tools.music import local_stop_target

from test_chain_and_hub import DONE, SILENCE, connect, feed, speech_frame, text, tool


# ------------------------------------------------------------------ the words
@pytest.mark.parametrize("said", [
    "stop listening", "Stop listening.", "you can stop listening", "okay, stop listening please", "never mind",
    "Nevermind.", "no, never mind", "that's all", "thats all thanks", "that's it", "that'll be all", "goodbye",
    "bye", "OK bye", "thank you", "thanks", "no thanks", "ok thanks, that's all", "cancel", "forget it", "nothing",
    "I'm done", "hey jarvis never mind", "umm never mind, sorry", "all done", "I'm good, thanks"])
def test_conversation_enders(said):
    assert ending(said) == "end"


@pytest.mark.parametrize("said", ["stop", "Stop.", "stop it", "please stop", "OK stop", "be quiet", "quiet",
                                  "shush", "shut up", "never mind, stop", "stop, thanks", "enough"])
def test_stop_words(said):
    assert ending(said) == "stop"


@pytest.mark.parametrize("said", [
    "stop the fan", "stop the music", "stop the rain in 30 minutes", "turn off the lamp", "okay", "ok", "no", "yes",
    "never mind the lamp, turn on the AC", "that's all the lights?", "cancel the timer", "cancel the 5 minute timer",
    "good night", "thanks, and turn off the lights", "stop listening for 5 minutes", "what's the weather", "",
    "is it done", "stop in 10 minutes"])
def test_not_an_ending(said):
    assert ending(said) is None


# ------------------------------------------------------------------ the hub
class SeqSTT:
    """Hears the next text of a list each exchange; streams it as a partial (like Scribe) unless partials=False."""

    def __init__(self, texts, partials=True):
        self.name = "seq-stt"
        self.texts = list(texts)
        self.partials = partials

    async def transcribe(self, audio, on_partial):
        from homespeak.voice.speech.base import Transcript
        t = self.texts.pop(0) if self.texts else ""
        if t:
            await on_partial(t)
        async for _ in audio:
            pass
        return Transcript(t)


@pytest.fixture
def make_hub(cfg, services, toolset):
    def make(responses, texts, partials=True):
        llm = ScriptedLLM(responses)
        brain = ChainBrain("test", "S", llm, SeqSTT(texts, partials), FakeTTS())
        hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
        hub.llm = llm
        return hub
    return make


async def say(hub, sat):
    """Speak (sustained speech frames), then end the audio as the STT would."""
    at = sat.turn
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.sleep(0.02)
    at.queue.put_nowait(None)


async def wait_follow_up(sat):
    for _ in range(200):
        if sat.turn and sat.turn.phase == "follow_up":
            return sat.turn
        await asyncio.sleep(0.01)
    raise AssertionError(f"no follow-up window (phase {sat.turn and sat.turn.phase})")


async def ended(hub, timeout=3.0):
    await asyncio.wait_for(hub.turn_done.wait(), timeout)


def last_turn_end(link):
    return [m for m in link.text if m["t"] == "turn_end"][-1]


async def test_stop_listening_in_the_follow_up_ends_at_once(make_hub):
    # what the owner hit: after an answer, "stop listening" must not get a reply or another follow-up window
    hub = make_hub([[text("It's 9:27."), DONE]], ["what time is it", "stop listening"])
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    await say(hub, sat)
    await ended(hub)
    assert len(hub.llm.requests) == 1                       # the model never heard "stop listening"
    assert link.types().count("reply_end") == 1             # no second follow-up window
    assert last_turn_end(link)["reason"] == "done" and sat.turn is None
    rec = hub.turnlog.recent(1)[0]
    assert rec.heard == "stop listening" and not rec.reply and rec.tool_calls[0]["name"] == "end_conversation"


@pytest.mark.parametrize("said", ["never mind", "that's all, thanks", "goodbye", "be quiet"])
async def test_enders_right_after_the_wake_word(make_hub, said):
    hub = make_hub([], [said])
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await ended(hub)
    assert hub.llm.requests == [] and "reply_end" not in link.types() and "speaking" not in link.types()
    assert not link.audio                                   # silent: no reply audio at all


async def test_bare_stop_with_nothing_playing_ends_the_conversation(make_hub, services):
    hub = make_hub([[text("Which lamp?"), DONE]], ["turn on the lamp", "stop"])
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    await say(hub, sat)
    await ended(hub)
    assert len(hub.llm.requests) == 1 and link.types().count("reply_end") == 1


async def test_bare_stop_stops_a_ringing_timer_and_ends(make_hub, services):
    hub = make_hub([[text("Which lamp?"), DONE]], ["turn on the lamp", "stop"])
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    t = await services.timers.add("voice-left", 60, "tea")
    services.timers.now.t += 60
    await hub.satellite_message(sat, {"t": "timer.rang", "id": t.id})
    assert services.timers.ringing("voice-left")
    await say(hub, sat)
    await ended(hub)
    assert services.timers.list() == []                     # stopped
    assert len(hub.llm.requests) == 1 and link.types().count("reply_end") == 1    # and no follow-up window
    assert hub.turnlog.recent(1)[0].tool_calls[0]["name"] == "stop_timer_alert"


@pytest.mark.parametrize("said", ["shut up", "be quiet"])
async def test_stop_words_outside_the_old_list_stop_a_ringing_timer(make_hub, services, said):
    hub = make_hub([], [said])
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    t = await services.timers.add("voice-left", 60)
    services.timers.now.t += 60
    await hub.satellite_message(sat, {"t": "timer.rang", "id": t.id})
    hub.turn_done.clear()
    await say(hub, sat)
    await ended(hub)
    assert services.timers.list() == [] and hub.llm.requests == []


async def test_bare_stop_stops_the_sleep_sound_and_ends(make_hub, services, device_send):
    hub = make_hub([[text("Which lamp?"), DONE]], ["turn on the lamp", "stop"])
    sat, link = await connect(hub)
    await services.sounds.device_state("voice-left", {"playing": True, "sound": "ocean", "volume": 3})
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    await say(hub, sat)
    await ended(hub)
    assert {"t": "sound.stop"} in [m for m in link.text if m["t"].startswith("sound")]
    assert len(hub.llm.requests) == 1 and link.types().count("reply_end") == 1
    assert hub.turnlog.recent(1)[0].tool_calls[0]["name"] == "stop_sound"


async def test_stop_listening_leaves_the_sleep_sound_on(make_hub, services, device_send):
    hub = make_hub([], ["stop listening"])
    sat, link = await connect(hub)
    await services.sounds.device_state("voice-left", {"playing": True, "sound": "ocean", "volume": 3})
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await ended(hub)
    assert services.sounds.dev("voice-left").playing and {"t": "sound.stop"} not in link.text


@pytest.fixture
def speakers(services):
    """The house's speakers (the eval-only HA devices), as in test_music."""
    from pathlib import Path
    import yaml
    from homespeak.voice.config import Features
    from homespeak.voice.evals.cli import add_extra_devices
    from homespeak.voice.ha.entities import EntityFile
    from homespeak.voice.ha.fake import FakeHA
    from homespeak.voice.ha.snapshot import Snapshot
    root = Path(__file__).parent.parent
    snap, ef = add_extra_devices(Snapshot.load(root / "evals/ha/snapshot.json"), EntityFile.load(root / "evals/house/entities.yaml"),
                                 str(root / "evals/ha/extra_devices.yaml"))
    services.set_exposure(ef.expose(snap))
    services.ha = FakeHA(snap, data=yaml.safe_load((root / "evals/ha/fixtures.yaml").read_text()))
    services.features = Features()
    return services


async def test_bare_stop_stops_music_and_ends(make_hub, speakers):
    # the model isn't told what plays on the speakers, so the hub stops it itself (music_control: this room's)
    speakers.ha.set_state("media_player.bedroom_display", "playing")
    hub = make_hub([[text("It's 9:27."), DONE]], ["what time is it", "stop"])
    sat, link = await connect(hub)
    assert local_stop_target(hub.services, sat.name, "bedroom") == "music"
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    await say(hub, sat)
    await ended(hub)
    calls = [(c.service, c.entity_ids) for c in speakers.ha.calls]
    assert ("media_stop", ["media_player.bedroom_display"]) in calls
    assert len(hub.llm.requests) == 1 and link.types().count("reply_end") == 1
    assert hub.turnlog.recent(1)[0].tool_calls[0]["name"] == "music_control"


async def test_stop_listening_leaves_the_music_on(make_hub, speakers):
    speakers.ha.set_state("media_player.bedroom_display", "playing")
    hub = make_hub([], ["stop listening"])
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await ended(hub)
    assert speakers.ha.calls == [] and hub.llm.requests == []


def test_a_bare_stop_reads_only_this_rooms_speakers(make_hub, speakers):
    # D120: a bare "stop" never reaches another room's music
    hub = make_hub([], [])
    assert local_stop_target(hub.services, "nightstand", "bedroom") == ""
    speakers.ha.set_state("media_player.bedroom_display", "paused")
    assert local_stop_target(hub.services, "nightstand", "bedroom") == ""
    speakers.ha.set_state("media_player.kitchen_display", "playing")
    assert local_stop_target(hub.services, "nightstand", "bedroom") == ""
    assert local_stop_target(hub.services, "nightstand", "kitchen") == "music"
    speakers.ha.set_state("media_player.bedroom_display", "playing")
    assert local_stop_target(hub.services, "nightstand", "bedroom") == "music"


async def test_stop_the_fan_is_a_request_not_an_ending(make_hub):
    hub = make_hub([[text("Which lamp?"), DONE], [text("Which fan?"), DONE]], ["turn on the lamp", "stop the fan"])
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    await say(hub, sat)
    await wait_follow_up(sat)                               # answered, so the conversation goes on
    assert len(hub.llm.requests) == 2 and link.types().count("reply_end") == 2
    await hub.cancel_turn(sat)


# ------------------------------------------------------------------ how long the mic stays open
async def room_noise(hub, sat, at):
    """Steady noise the hub's VAD calls speech, every 20 ms, until the turn ends."""
    while sat.turn is at:
        hub.satellite_audio(sat, at.number, speech_frame())
        await asyncio.sleep(0.02)


async def test_room_noise_with_no_words_closes_the_mic(make_hub, monkeypatch):
    import homespeak.voice.devices.hub as hub_mod
    monkeypatch.setattr(hub_mod, "NO_WORDS_S", 0.3)
    hub = make_hub([], [""])                                # Scribe hears no words in the noise
    sat, link = await connect(hub)
    at = await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    noise = asyncio.create_task(room_noise(hub, sat, at))
    t0 = asyncio.get_running_loop().time()
    await ended(hub)                                        # max_turn_seconds is 20; the quiet cap never fires
    noise.cancel()
    assert asyncio.get_running_loop().time() - t0 < 1.5
    assert hub.llm.requests == []


async def test_follow_up_mic_closes_by_follow_up_max_seconds_in_noise(make_hub, cfg, monkeypatch):
    # The owner: never open longer than 10 s after a reply, room noise included. The setting is scaled down here.
    import homespeak.voice.devices.hub as hub_mod
    monkeypatch.setattr(hub_mod, "NO_WORDS_S", 30.0)        # only the follow-up cap can end it
    cfg.turns.follow_up_seconds = 0.4
    cfg.turns.follow_up_max_seconds = 0.6
    hub = make_hub([[text("Done."), DONE]], ["turn on the lamp", ""])
    sat, link = await connect(hub)
    at = await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    t0 = asyncio.get_running_loop().time()
    noise = asyncio.create_task(room_noise(hub, sat, at))   # opens the window, then keeps the VAD busy
    await ended(hub)
    noise.cancel()
    assert asyncio.get_running_loop().time() - t0 < 0.6 + 0.4
    assert len(hub.llm.requests) == 1 and last_turn_end(link)["reason"] == "done"


async def test_follow_up_cap_does_not_cut_off_someone_talking(make_hub, cfg):
    cfg.turns.follow_up_seconds = 0.2
    cfg.turns.follow_up_max_seconds = 0.3
    hub = make_hub([[text("Which lamp?"), DONE], [text("Done."), DONE]], ["turn on the lamp", "the one on my side"])
    sat, link = await connect(hub)
    at = await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    t0 = asyncio.get_running_loop().time()
    for _ in range(40):                                     # 0.8 s of speech, words heard: past the cap
        hub.satellite_audio(sat, at.number, speech_frame())
        await asyncio.sleep(0.02)
    assert sat.turn is at and at.phase == "listening"       # still listening past follow_up_max_seconds
    assert asyncio.get_running_loop().time() - t0 > 0.3
    at.queue.put_nowait(None)
    await wait_follow_up(sat)
    assert len(hub.llm.requests) == 2
    await hub.cancel_turn(sat)


def test_follow_up_max_seconds_defaults_to_10(cfg):
    from homespeak.voice.config import TurnsConfig, load_config
    from pathlib import Path
    assert TurnsConfig().follow_up_max_seconds == 10.0
    live = load_config(Path(__file__).parents[1] / "evals/house/voice.yaml", env={})
    assert live.turns.follow_up_max_seconds == 10 and live.turns.follow_up_seconds <= 10
