# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Timers: several at once, naming, cancel by name or duration, ringing until stopped (voice, button, screen),
the alert turn that hears "stop", reconnects and restarts, and the laptop's ring (gaps, mic gating, ducking)."""
import asyncio

import numpy as np
import pytest

from homespeak.voice import protocol
from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.brains.llm import LLMEvent, ScriptedLLM
from homespeak.voice.devices.context import describe_now
from homespeak.voice.devices.hub import Hub
from homespeak.voice.laptop.client import Satellite as LaptopSatellite
from homespeak.voice.laptop.client import SoundStore
from homespeak.voice.laptop.mixer import RING_BURST_S, RING_PERIOD_S, Mixer
from homespeak.voice.speech.fake import FakeSTT, FakeTTS
from homespeak.voice.timers.alert import announcement, is_stop_phrase
from homespeak.voice.timers.store import RING_MAX_S, Timer, TimerStore, say_duration_adj
from homespeak.voice.turnlog.store import TurnLog

from test_chain_and_hub import FakeLink, connect, speech_frame


async def call(toolset, ctx, name, **args):
    return (await toolset.call(name, args, ctx)).result


# ------------------------------------------------------------------ naming and stop words
def test_names_and_announcements():
    assert say_duration_adj(300) == "5 minute"
    assert say_duration_adj(20) == "20 second"
    assert say_duration_adj(90) == "90 second"
    assert say_duration_adj(5400) == "1 hour 30 minute"
    assert Timer("a", "d", "", 720, 0).name == "12 minute timer"
    assert Timer("a", "d", "pasta", 600, 0).name == "pasta timer"
    assert Timer("a", "d", "egg timer", 600, 0).name == "egg timer"
    t1, t2 = Timer("a", "d", "", 20, 0), Timer("b", "d", "tea", 45, 0)
    assert announcement([t1]) == "The 20 second timer is done."
    assert announcement([t1, t2]) == "The 20 second timer and the tea timer are done."


@pytest.mark.parametrize("text", ["Stop.", "stop", "OK", "Okay.", "O.K.", "OK, thanks.", "Thank you", "Stop the timer",
                                  "Turn it off", "Got it", "Alright, alright", "Stop it please", "Okay, I'm up"])
def test_stop_phrases(text):
    assert is_stop_phrase(text)


@pytest.mark.parametrize("text", ["", "stop the rain", "OK, add five more minutes", "set another 5 minute timer",
                                  "what time is it", "ok 5 more", "turn off the bedroom lights"])
def test_not_stop_phrases(text):
    assert not is_stop_phrase(text)


# ------------------------------------------------------------------ store
async def test_store_rings_until_dismissed_and_drops_stale(clock):
    st = TimerStore(now=clock)
    rang = []
    st.on_ring = lambda t: rang.append(t.name)
    a = await st.add("d", 20)
    b = await st.add("d", 45, "tea")
    clock.t += 20
    assert [t.id for t in await st.fire_due()] == [a.id]
    assert rang == ["20 second timer"]
    assert [t.id for t in st.ringing("d")] == [a.id] and [t.id for t in st.running("d")] == [b.id]
    assert st.list("d")[0].public()["ringing"] is True
    assert await st.fire_due() == []                    # rings once, stays listed
    assert st.next_due() == pytest.approx(b.ends_at)
    assert [t.id for t in await st.dismiss("d")] == [a.id]
    clock.t += 25
    await st.fire_due()
    assert rang == ["20 second timer", "tea timer"]
    clock.t += RING_MAX_S                               # nobody stopped it: gone after ring_max
    await st.fire_due()
    assert st.list() == []


async def test_store_survives_restart(tmp_path, clock):
    p = tmp_path / "timers.sqlite"
    st = TimerStore(p, now=clock)
    await st.add("d", 60, "pasta")
    await st.add("d", 600)
    await st.add("d", 30)
    clock.t += 30
    await st.fire_due()
    del st
    st2 = TimerStore(p, now=clock)
    assert [(t.name, t.ringing) for t in st2.list("d")] == [("30 second timer", True), ("pasta timer", False),
                                                           ("10 minute timer", False)]
    clock.t += 35                                       # the server was down when pasta ended: it rings on start
    assert [t.name for t in await st2.fire_due()] == ["pasta timer"]


async def test_store_migrates_old_table(tmp_path, clock):
    import sqlite3
    p = tmp_path / "timers.sqlite"
    db = sqlite3.connect(p)
    db.execute("CREATE TABLE timers (id TEXT PRIMARY KEY, device TEXT, label TEXT, duration_s REAL, ends_at REAL)")
    db.execute("INSERT INTO timers VALUES ('old', 'd', 'tea', 60, ?)", (clock.t + 60,))
    db.commit()
    db.close()
    st = TimerStore(p, now=clock)
    assert [(t.id, t.ringing) for t in st.list()] == [("old", False)]


async def test_scheduler_rings_on_time(clock):
    import time as _time
    st = TimerStore(now=_time.time)
    rang = asyncio.Event()
    st.on_ring = lambda t: rang.set()
    st.start()
    try:
        await st.add("d", 0.1)
        await asyncio.wait_for(rang.wait(), 2)
    finally:
        st.stop()


# ------------------------------------------------------------------ tools
async def test_timer_tools_bring_the_timer_view_up(toolset, ctx, services):
    # #89: setting a timer shows it for a moment; asking about timers shows the view (focused when only one runs).
    # A side effect only: the results are what they were, so no eval re-keys.
    shown = []

    async def show(device, view, focus, reason):
        shown.append((device, view, focus, reason))
    services.show_view = show
    assert (await call(toolset, ctx, "list_timers")) == {"timers": [], "alarms": []}
    assert shown == []                                      # nothing to show
    r = await call(toolset, ctx, "set_timer", minutes=5)
    assert "view" not in str(r) and shown == [("voice-left", "timers", r["id"], "set")]
    await call(toolset, ctx, "list_timers")
    assert shown[-1] == ("voice-left", "timers", r["id"], "asked")
    await call(toolset, ctx, "set_timer", minutes=9)
    await call(toolset, ctx, "list_timers")
    assert shown[-1] == ("voice-left", "timers", "", "asked")   # two: no focus


async def test_a_failing_screen_never_fails_the_timer(toolset, ctx, services):
    async def show(*a):
        raise ConnectionError("gone")
    services.show_view = show
    assert (await call(toolset, ctx, "set_timer", minutes=5))["ok"]


async def test_several_timers_cancel_by_name_and_duration(toolset, ctx, services, clock):
    r1 = await call(toolset, ctx, "set_timer", minutes=5)
    r2 = await call(toolset, ctx, "set_timer", minutes=12)
    r3 = await call(toolset, ctx, "set_timer", minutes=10, label="pasta")
    assert (r1["name"], r2["name"], r3["name"]) == ("5 minute timer", "12 minute timer", "pasta timer")
    assert r3["timers_now"] == 3
    clock.t += 60
    left = (await call(toolset, ctx, "list_timers"))["timers"]
    assert [(t["name"], t["remaining"]) for t in left] == [("5 minute timer", "4 minutes"),
                                                            ("pasta timer", "9 minutes"),
                                                            ("12 minute timer", "11 minutes")]
    assert (await call(toolset, ctx, "cancel_timer", minutes=5))["cancelled"] == ["5 minute timer"]
    assert (await call(toolset, ctx, "cancel_timer", label="the pasta timer"))["cancelled"] == ["pasta timer"]
    assert "error" in await call(toolset, ctx, "cancel_timer", minutes=7)
    assert "error" in await call(toolset, ctx, "cancel_timer", label="eggs")
    await call(toolset, ctx, "set_timer", seconds=45)
    assert sorted((await call(toolset, ctx, "cancel_timer", all=True))["cancelled"]) == ["12 minute timer",
                                                                                         "45 second timer"]
    assert services.timers.list() == []


async def test_same_duration_is_ambiguous(toolset, ctx):
    await call(toolset, ctx, "set_timer", minutes=5)
    await call(toolset, ctx, "set_timer", minutes=5, label="tea")
    r = await call(toolset, ctx, "cancel_timer", minutes=5)
    assert r["error"] == "ambiguous" and len(r["timers"]) == 2
    assert (await call(toolset, ctx, "cancel_timer", minutes=5, label="tea"))["cancelled"] == ["tea timer"]


async def test_cancel_or_stop_while_ringing(toolset, ctx, services, clock):
    await call(toolset, ctx, "set_timer", seconds=20)
    await call(toolset, ctx, "set_timer", minutes=10)
    assert (await call(toolset, ctx, "stop_timer_alert"))["error"]
    clock.t += 20
    await services.timers.fire_due()
    assert (await call(toolset, ctx, "list_timers"))["timers"][0]["ringing"] is True
    assert "Ringing now: 20 second timer." in describe_now(services, "voice-left", "bedroom")
    # what a short request over the ring means, for the model: the timer, not the shopping list (#224)
    now = describe_now(services, "voice-left", "bedroom")
    assert "add a mint" in now and "extend_timer" in now and "shopping list" in now
    assert (await call(toolset, ctx, "cancel_timer"))["cancelled"] == ["20 second timer"]   # the ringing one
    await call(toolset, ctx, "set_timer", seconds=5)
    clock.t += 5
    await services.timers.fire_due()
    assert (await call(toolset, ctx, "stop_timer_alert"))["stopped"] == ["5 second timer"]
    assert [t.name for t in services.timers.list()] == ["10 minute timer"]


async def test_extend_timer_tool(toolset, ctx, services, clock):
    """#90: "add two minutes to the pasta timer" while nothing rings; by label or original duration."""
    assert (await call(toolset, ctx, "extend_timer", minutes=2))["error"] == "there are no timers running"
    await call(toolset, ctx, "set_timer", minutes=10, label="pasta")
    await call(toolset, ctx, "set_timer", minutes=5)
    clock.t += 60
    r = await call(toolset, ctx, "extend_timer", minutes=2, label="the pasta timer")
    assert r == {"ok": True, "extended": "pasta timer", "added": "2 minutes", "remaining": "11 minutes"}
    r = await call(toolset, ctx, "extend_timer", minutes=1, timer_minutes=5)
    assert r["extended"] == "5 minute timer" and r["remaining"] == "5 minutes"     # now named "6 minute timer"
    assert (await call(toolset, ctx, "extend_timer", minutes=1))["error"] == "ambiguous"
    assert "error" in await call(toolset, ctx, "extend_timer", minutes=1, label="eggs")
    assert "error" in await call(toolset, ctx, "extend_timer", label="pasta")          # no time to add
    assert "error" in await call(toolset, ctx, "extend_timer", hours=2, label="pasta")
    pasta = next(t for t in services.timers.list() if t.label == "pasta")
    assert pasta.remaining(clock.t) == 11 * 60 and len(services.timers.list()) == 2


async def test_extend_timer_tool_ringing_runs_again(toolset, ctx, services, clock):
    await call(toolset, ctx, "set_timer", seconds=20, label="tea")
    await call(toolset, ctx, "set_timer", minutes=10)
    clock.t += 20
    await services.timers.fire_due()
    r = await call(toolset, ctx, "extend_timer", minutes=3)          # the ringing one, with nothing named
    assert r["extended"] == "tea timer" and r["remaining"] == "3 minutes"
    assert services.timers.ringing(ctx.device.name) == []
    assert sorted(t.name for t in services.timers.list()) == ["10 minute timer", "tea timer"]


async def test_extend_timer_leaves_alarms_alone(toolset, ctx):
    await call(toolset, ctx, "set_alarm", time="7:00 AM")
    assert (await call(toolset, ctx, "extend_timer", minutes=5))["error"] == "there are no timers running"


# ------------------------------------------------------------------ the hub: alert turns
@pytest.fixture
def alert_hub(cfg, services, toolset):
    def make(stt_text="stop", responses=None):
        brain = ChainBrain("test", "S", ScriptedLLM(responses or []), FakeSTT(stt_text), FakeTTS())
        hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
        hub.brain = brain
        return hub
    return make


async def until(cond, timeout=2.0):
    end = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


async def say(hub, sat, n=12):
    """Speak into an alert turn: speech frames, then end the utterance (FakeSTT returns its text)."""
    await until(lambda: sat.turn.phase == "alert")
    for _ in range(n):
        hub.satellite_audio(sat, sat.turn.number, speech_frame())
    await until(lambda: sat.turn is None or sat.turn.phase == "listening")
    if sat.turn:
        sat.turn.queue.put_nowait(None)


async def test_alert_announces_and_voice_stop(alert_hub, services, clock):
    hub = alert_hub("Stop.")
    sat, link = await connect(hub)
    scr = FakeLink()
    await hub.screen_connected("nightstand-left", scr)
    await services.timers.add("voice-left", 20)
    await services.timers.add("voice-left", 45)
    clock.t += 20
    await services.timers.fire_due()
    start = [m for m in link.text if m["t"] == "turn_start"]
    assert start and start[-1]["alert"] is True
    await until(lambda: "alert" in link.types())
    assert hub.brain.tts.spoken == ["The 20 second timer is done."]
    assert any(m["t"] == "reply" and m["text"] == "The 20 second timer is done." for m in scr.text)
    ringing = [m for m in link.text if m["t"] == "timers"][-1]["list"]
    assert [t["ringing"] for t in ringing] == [True, False]
    hub.turn_done.clear()
    await say(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    assert [t.name for t in services.timers.list()] == ["45 second timer"]   # the other one still runs
    assert hub.brain.llm.requests == []                                       # "stop" never reached the model
    recs = hub.turnlog.recent(10)
    assert any(r.wake.get("announce") and r.reply == "The 20 second timer is done." for r in recs)
    stop = [r for r in recs if r.heard == "Stop."][0]
    assert stop.wake.get("alert") and stop.tool_calls[0]["name"] == "stop_timer_alert"
    assert stop.tool_calls[0]["result"]["stopped"] == ["20 second timer"]
    assert link.text[-1]["t"] == "turn_end"


@pytest.mark.parametrize("text,secs", [("add a minute", 60), ("one more minute", 60), ("another minute please", 60),
                                       ("give me two more minutes", 120), ("plus 5 minutes", 300), ("+1 min", 60),
                                       ("five more minutes", 300), ("add 10 minutes to the timer", 600),
                                       # as speech to text heard it over the ring (Dec 28 2026)
                                       ("Add a mint.", 60), ("add a min", 60), ("At a minute.", 60),
                                       ("add two mints", 120), ("Ad one minute please", 60)])
def test_extend_phrases(text, secs):
    from homespeak.voice.timers.alert import extend_phrase_s
    assert extend_phrase_s(text) == secs
    assert not is_stop_phrase(text)


@pytest.mark.parametrize("text", ["add milk", "add twenty minutes", "add 30 minutes", "what time is it", "stop",
                                  "add a minute and a half", "how many more minutes", "minute",
                                  "add 1.5 minutes", "add 0.5 minutes", "add 2,5 minutes", "add half a minute",
                                  "add 2 3 minutes", "add two or three minutes",
                                  "add a minute to the five minute timer", "add one minute to the 2 minute timer",
                                  "add mint to the shopping list", "add mints to the list", "at the minute",
                                  "add a mint and a minute"])
def test_not_extend_phrases(text):
    from homespeak.voice.timers.alert import extend_phrase_s
    assert extend_phrase_s(text) is None


async def test_add_a_minute_while_a_timer_rings_runs_it_again_without_the_model(alert_hub, services, clock):
    """#90: the alert turn takes "add a minute" as it takes "stop": the ring stops and the timer runs a minute more
    under its own name."""
    hub = alert_hub("Add a minute.")
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 20, "pasta")
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    hub.turn_done.clear()
    await say(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    [t] = services.timers.list("voice-left")
    assert t.name == "pasta timer" and not t.ringing and t.remaining(clock()) == 60
    assert hub.brain.llm.requests == []
    rec = [r for r in hub.turnlog.recent(10) if r.heard == "Add a minute."][0]
    assert rec.tool_calls[0]["name"] == "extend_timer" and rec.tool_calls[0]["result"]["added"] == "1 minute"


async def test_add_a_mint_while_a_timer_rings_extends_it_not_the_shopping_list(alert_hub, services, clock):
    """Dec 28 2026 (#224): over the ring "add a minute" was heard as "Add a mint." and the model put mint on the
    shopping list. The alert turn takes it as the minute it was."""
    hub = alert_hub("Add a mint.")
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 60)
    clock.t += 60
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    hub.turn_done.clear()
    await say(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    [t] = services.timers.list("voice-left")
    assert not t.ringing and t.remaining(clock()) == 60
    assert hub.brain.llm.requests == []


class KeytermSTT(FakeSTT):
    """A FakeSTT that takes a session's own keyterms, as Scribe's realtime one does; keeps each session's."""
    takes_keyterms = True

    def __init__(self, text=""):
        super().__init__(text)
        self.sessions: list[list[str] | None] = []

    async def transcribe(self, audio, on_partial, keyterms=None):
        self.sessions.append(keyterms)
        return await super().transcribe(audio, on_partial)


async def test_alert_turn_biases_speech_to_text_toward_timer_words(cfg, services, toolset, clock):
    """While a timer rings the alert turn's speech to text gets the timer words as keyterms; a turn without a ring
    gets none of them."""
    from homespeak.voice.timers.alert import ALERT_KEYTERMS
    stt = KeytermSTT("what time is it")
    brain = ChainBrain("test", "S", ScriptedLLM([[LLMEvent("text", text="Ten thirty."), LLMEvent("done")]] * 3),
                       stt, FakeTTS())
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 20)
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    await say(hub, sat)
    await until(lambda: len(stt.sessions) == 1)
    assert stt.sessions[0] == ALERT_KEYTERMS
    assert "add a minute" in stt.sessions[0] and "snooze" in stt.sessions[0]
    await until(lambda: any(r.heard == "what time is it" for r in hub.turnlog.recent(10)))
    alert_rec = [r for r in hub.turnlog.recent(10) if r.heard == "what time is it"][0]
    assert alert_rec.usage["stt"][0]["keyterms"] is True          # the premium is metered
    # the ring stopped: a turn of its own gets no timer words, and no premium
    hub.turn_done.clear()
    await hub.satellite_message(sat, {"t": "timer.stop", "ids": [services.timers.ringing()[0].id]})
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    await hub.start_turn(sat, tap=True)
    for _ in range(12):
        hub.satellite_audio(sat, sat.turn.number, speech_frame())
    sat.turn.queue.put_nowait(None)
    await until(lambda: len(stt.sessions) == 2)
    assert stt.sessions[1] is None
    await until(lambda: len([r for r in hub.turnlog.recent(10) if r.heard == "what time is it"]) == 2)
    rec = [r for r in hub.turnlog.recent(10) if r.heard == "what time is it" and r.id != alert_rec.id][0]
    assert rec.usage["stt"][0]["keyterms"] is False


async def test_an_alarm_alone_ringing_gets_no_timer_keyterms(cfg, services, toolset, clock):
    stt = KeytermSTT("Stop.")
    brain = ChainBrain("test", "S", ScriptedLLM([]), stt, FakeTTS())
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 20, kind="alarm")
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    hub.turn_done.clear()
    await say(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    assert stt.sessions == [None]


@pytest.mark.tail_guard
async def test_quiet_alert_listens_do_not_use_up_the_alert_turn(alert_hub, services, clock, monkeypatch):
    """#224: the ring's own notes pass the VAD now and then and open a listen that hears no word. Those don't count
    as utterances (a five-minute ring would run out of them), and the next listen has no tail guard: nothing was
    played, so speech right after one is heard from its start."""
    import homespeak.voice.devices.hub as hub_mod
    monkeypatch.setattr(hub_mod, "ALERT_MAX_EXCHANGES", 1)
    monkeypatch.setattr(hub_mod, "TAIL_GUARD_S", 0.3)
    hub = alert_hub("")
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 20)
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    await asyncio.sleep(0.35)                            # the announcement's tail guard is over
    for _ in range(3):                                   # three listens that heard nothing
        n = link.types().count("alert")
        await until(lambda: sat.turn.phase == "alert")
        for _ in range(12):
            hub.satellite_audio(sat, sat.turn.number, speech_frame())
        await until(lambda: sat.turn.phase == "listening")
        for _ in range(6):
            hub.satellite_audio(sat, sat.turn.number, b"\0" * 640)     # the notes ended (past the VAD's hangover)
        sat.turn.queue.put_nowait(None)
        await until(lambda: link.types().count("alert") > n)
        assert sat.turn is not None and sat.turn.alert and services.timers.ringing()
    hub.brain.stt.text = "Stop."
    hub.turn_done.clear()
    await say(hub, sat)                                  # frames at once, with no tail guard to drop them
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    assert services.timers.list() == []


async def test_a_tag_for_the_rings_notes_is_a_quiet_listen(alert_hub, services, clock, monkeypatch):
    """agy on #225: Scribe commits the ring's notes as "(beeping)": no word, so not one of the utterances."""
    import homespeak.voice.devices.hub as hub_mod
    monkeypatch.setattr(hub_mod, "ALERT_MAX_EXCHANGES", 1)
    hub = alert_hub("(beeping)")
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 20)
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    for _ in range(2):
        n = link.types().count("alert")
        await until(lambda: sat.turn.phase == "alert")
        for _ in range(12):
            hub.satellite_audio(sat, sat.turn.number, speech_frame())
        await until(lambda: sat.turn.phase == "listening")
        for _ in range(6):
            hub.satellite_audio(sat, sat.turn.number, b"\0" * 640)
        sat.turn.queue.put_nowait(None)
        await until(lambda: link.types().count("alert") > n)
    assert sat.turn is not None and sat.turn.alert and services.timers.ringing()


def marked_frame():
    """Speech the VAD hears, told apart from the frames before it."""
    return speech_frame()[:-2] + b"\x01\x7f"


class ClosingSTT(FakeSTT):
    """Keeps each session's frames; after its audio ends it takes a while to answer (Scribe's closing commit)."""

    def __init__(self, texts):
        super().__init__("")
        self.texts = list(texts)
        self.heard: list[list[bytes]] = []
        self.closing = asyncio.Event()

    async def transcribe(self, audio, on_partial):
        frames: list[bytes] = []
        self.heard.append(frames)
        async for f in audio:
            frames.append(f)
        self.closing.set()
        await asyncio.sleep(0.2)
        self.closing.clear()
        text = self.texts.pop(0) if self.texts else ""
        if text:
            await on_partial(text)
        from homespeak.voice.speech.base import Transcript
        return Transcript(text)


async def test_words_said_while_a_quiet_listen_closes_reach_the_next_one(cfg, services, toolset, clock):
    """agy on #225: what is said while the STT closes a listen that heard nothing (its final commit) still goes to
    the mic's queue; it is kept, and opens the next listen with it at the start."""
    stt = ClosingSTT(["", "Stop."])
    brain = ChainBrain("test", "S", ScriptedLLM([]), stt, FakeTTS())
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 20)
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    await until(lambda: sat.turn.phase == "alert")
    for _ in range(12):                                  # the ring's notes open a listen
        hub.satellite_audio(sat, sat.turn.number, speech_frame())
    await until(lambda: sat.turn.phase == "listening")
    sat.turn.queue.put_nowait(None)                      # ... that ends with no word
    await asyncio.wait_for(stt.closing.wait(), 2)
    for _ in range(12):                                  # "stop", begun while the STT closes
        hub.satellite_audio(sat, sat.turn.number, marked_frame())
    await until(lambda: len(stt.heard) == 2)
    hub.turn_done.clear()
    await until(lambda: sat.turn.phase == "listening")
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    assert services.timers.list() == []
    assert stt.heard[1][:12] == [marked_frame()] * 12


async def test_a_short_word_said_and_done_while_a_quiet_listen_closes_opens_the_next(cfg, services, toolset, clock):
    """agy on #225: "stop" said and finished while the STT closes a listen that heard nothing (silence after it,
    past the VAD's hangover) still opens the next listen, which starts with it."""
    stt = ClosingSTT(["", "Stop."])
    brain = ChainBrain("test", "S", ScriptedLLM([]), stt, FakeTTS())
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 20)
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    await until(lambda: sat.turn.phase == "alert")
    for _ in range(12):
        hub.satellite_audio(sat, sat.turn.number, speech_frame())
    await until(lambda: sat.turn.phase == "listening")
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(stt.closing.wait(), 2)
    for _ in range(12):
        hub.satellite_audio(sat, sat.turn.number, marked_frame())
    for _ in range(8):
        hub.satellite_audio(sat, sat.turn.number, b"\0" * 640)
    await until(lambda: len(stt.heard) == 2)
    hub.turn_done.clear()
    await until(lambda: sat.turn.phase == "listening")
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    assert services.timers.list() == [] and marked_frame() in stt.heard[1]


class FailingSTT(FakeSTT):
    def __init__(self):
        super().__init__("")
        self.sessions = 0

    async def transcribe(self, audio, on_partial):
        self.sessions += 1
        raise RuntimeError("scribe: 503")


async def test_a_failed_alert_listen_does_not_open_the_next_on_its_own(cfg, services, toolset, clock):
    """agy on #225: a listen whose STT fails at once keeps nothing for the next one; the alert turn waits for new
    speech instead of failing again and again until it ends."""
    stt = FailingSTT()
    brain = ChainBrain("test", "S", ScriptedLLM([]), stt, FakeTTS())
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 20)
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    await until(lambda: sat.turn.phase == "alert")
    for _ in range(12):
        hub.satellite_audio(sat, sat.turn.number, speech_frame())
    await until(lambda: stt.sessions >= 1)
    await asyncio.sleep(0.2)
    assert stt.sessions == 1 and sat.turn is not None and sat.turn.alert and sat.turn.phase == "alert"


async def test_words_heard_are_not_heard_again_by_the_next_alert_listen(alert_hub, services, clock):
    """agy on #225: a listen that heard words and played nothing (no reply) doesn't hand its own audio to the next
    one: only new speech opens it."""
    hub = alert_hub("la la la", [[LLMEvent("done")]])
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 20)
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    n = link.types().count("alert")
    await until(lambda: sat.turn.phase == "alert")
    for _ in range(12):                                  # still "speech" when the words are committed
        hub.satellite_audio(sat, sat.turn.number, speech_frame())
    await until(lambda: sat.turn.phase == "listening")
    sat.turn.queue.put_nowait(None)
    await until(lambda: link.types().count("alert") > n)
    await asyncio.sleep(0.1)
    assert sat.turn.phase == "alert" and len(hub.brain.llm.requests) == 1


class EarlyEmptySTT(FakeSTT):
    """Stops reading at once and hears nothing, its audio never ended (a socket that closed cleanly)."""
    def __init__(self):
        super().__init__("")
        self.sessions = 0

    async def transcribe(self, audio, on_partial):
        self.sessions += 1
        async for _ in audio:
            break
        from homespeak.voice.speech.base import Transcript
        return Transcript("")


async def test_a_listen_whose_stt_stopped_early_does_not_reopen_on_its_own(cfg, services, toolset, clock):
    """agy on #225: with the listen's audio never ended, nothing is known of speech since: the next listen waits for
    new speech (no stale flag reopening it in silence, again and again)."""
    stt = EarlyEmptySTT()
    brain = ChainBrain("test", "S", ScriptedLLM([]), stt, FakeTTS())
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 20)
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    await until(lambda: sat.turn.phase == "alert")
    for _ in range(12):
        hub.satellite_audio(sat, sat.turn.number, speech_frame())
    for _ in range(6):
        hub.satellite_audio(sat, sat.turn.number, b"\0" * 640)
    await until(lambda: stt.sessions >= 1)
    await asyncio.sleep(0.2)
    assert stt.sessions == 1 and sat.turn.phase == "alert"


async def test_alert_names_each_timer_when_several_ring(alert_hub, services, clock):
    hub = alert_hub("OK")
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 20, "pasta")
    await services.timers.add("voice-left", 20)
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    assert hub.brain.tts.spoken == ["The pasta timer and the 20 second timer are done."]
    await services.timers.add("voice-left", 10, "tea")
    clock.t += 10
    await services.timers.fire_due()                   # a third one rings while the alert is open
    await until(lambda: len(hub.brain.tts.spoken) == 2)
    assert hub.brain.tts.spoken[-1] == "The tea timer is done."
    hub.turn_done.clear()
    await say(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    assert services.timers.list() == []                # "OK" stops everything that rings


async def test_alert_passes_other_words_to_the_brain_and_keeps_ringing(alert_hub, services, clock):
    hub = alert_hub("set another timer for five minutes",
                    [[LLMEvent("tool_call", tool_call={"id": "c", "name": "set_timer", "args": {"minutes": 5}}),
                      LLMEvent("done")], [LLMEvent("text", text="Five minutes."), LLMEvent("done")]])
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 20)
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    n_alert = link.types().count("alert")
    await say(hub, sat)
    await until(lambda: link.types().count("alert") > n_alert)    # back to waiting for "stop"
    assert sat.turn is not None and sat.turn.alert
    assert [t.ringing for t in services.timers.list()] == [True, False]
    assert "Ringing now: 20 second timer" in hub.brain.llm.requests[0]["messages"][-1]["text"]
    hub.turn_done.clear()
    await hub.satellite_message(sat, {"t": "timer.stop", "ids": [services.timers.ringing()[0].id]})   # button
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    assert [t.name for t in services.timers.list()] == ["5 minute timer"]


async def test_screen_stops_alert(alert_hub, services, clock):
    hub = alert_hub()
    sat, link = await connect(hub)
    scr = FakeLink()
    s = await hub.screen_connected("nightstand-left", scr)
    await services.timers.add("voice-left", 20)
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    hub.turn_done.clear()
    await hub.screen_message(s, {"t": "timer.stop"})
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    assert services.timers.list() == [] and scr.text[-1]["t"] in ("timers", "state", "rings")


async def test_device_rang_marks_ringing_and_reconnect_resumes_alert(alert_hub, services, clock):
    hub = alert_hub()
    sat, link = await connect(hub)
    t = await services.timers.add("voice-left", 60, "tea")
    clock.t += 60
    await hub.satellite_message(sat, {"t": "timer.rang", "id": t.id})    # the device got there first
    assert services.timers.list()[0].ringing
    await until(lambda: "alert" in link.types())
    await hub.satellite_disconnected(sat)                                 # link drops mid-alert
    assert sat.turn is None and services.timers.list()[0].ringing        # still ringing on the server
    sat2, link2 = await connect(hub)
    welcome = [m for m in link2.text if m["t"] == "welcome"][0]
    assert welcome["timers"][0]["name"] == "tea timer" and welcome["timers"][0]["ringing"]
    await until(lambda: "alert" in link2.types())
    assert sat2.turn and sat2.turn.alert


async def test_timer_ringing_during_a_turn_opens_alert_after_it(alert_hub, services, clock):
    hub = alert_hub()
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 20)
    await hub.start_turn(sat, tap=True)
    clock.t += 20
    await services.timers.fire_due()
    assert not sat.turn.alert                     # the user's turn is not interrupted
    await hub.cancel_turn(sat)
    await until(lambda: sat.turn is not None and sat.turn.alert)


async def test_two_timers_when_the_device_cancels_the_alert_turn(alert_hub, services, clock, monkeypatch):
    """The 2026-12-13 spoken run (timer-two-at-once): a 20 s and a 45 s timer. The 20 s alert turn was in an
    exchange (noise) when the 45 s timer rang on the server, then the device cancelled the alert turn; nothing
    reopened it, so the 45 s timer rang for minutes and only the button could stop it."""
    import homespeak.voice.devices.hub as hub_mod
    monkeypatch.setattr(hub_mod, "ALERT_REOPEN_S", 0.01)
    hub = alert_hub("Stop.")
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 20)
    t45 = await services.timers.add("voice-left", 45)
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    assert hub.brain.tts.spoken == ["The 20 second timer is done."]
    first = sat.turn
    for _ in range(12):                                   # something the VAD calls speech: an exchange opens
        hub.satellite_audio(sat, first.number, speech_frame())
    await until(lambda: first.phase == "listening")
    clock.t += 25
    await services.timers.fire_due()                      # the 45 s timer rings mid-exchange
    await hub.satellite_message(sat, {"t": "turn_end", "turn": first.number, "reason": "cancelled"})
    await hub.satellite_message(sat, {"t": "timer.rang", "id": t45.id})      # the device rings it 9 ms later
    await until(lambda: sat.turn is not None and sat.turn.alert and sat.turn is not first)
    await until(lambda: len(hub.brain.tts.spoken) == 2)
    assert hub.brain.tts.spoken[-1] == "The 45 second timer is done."       # the 20 s one isn't named again
    hub.turn_done.clear()
    await say(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    assert services.timers.list() == []                   # voice stopped both


async def test_alert_turn_that_ends_itself_is_not_reopened_for_the_same_timers(alert_hub, services, clock,
                                                                                monkeypatch):
    """After ALERT_MAX_EXCHANGES (noise, a TV) the alert turn ends and stays closed for the timers it named."""
    import homespeak.voice.devices.hub as hub_mod
    monkeypatch.setattr(hub_mod, "ALERT_MAX_EXCHANGES", 1)
    monkeypatch.setattr(hub_mod, "ALERT_REOPEN_S", 0.01)
    hub = alert_hub("la la la", [[LLMEvent("text", text="Hm."), LLMEvent("done")]])
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 20)
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    hub.turn_done.clear()
    await say(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    await asyncio.sleep(0.05)
    assert sat.turn is None and services.timers.ringing()


async def test_no_alert_turn_while_muted(alert_hub, services, clock):
    hub = alert_hub()
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "mute", "state": True})
    await services.timers.add("voice-left", 20)
    clock.t += 20
    await services.timers.fire_due()
    assert sat.turn is None
    await hub.satellite_message(sat, {"t": "mute", "state": False})
    await until(lambda: sat.turn is not None and sat.turn.alert)


# ------------------------------------------------------------------ the laptop ring
class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_ring_has_quiet_gaps_and_ducks_the_sound():
    clk = Clock()
    rate = 16000
    m = Mixer(rate, now=clk)
    m.play("ocean", np.full(rate, 0.5, dtype=np.float32), volume=8)
    m.render(rate * 3)
    m.ring()
    assert m.ring_audible()
    out = m.render(int(RING_PERIOD_S * rate))
    burst, gap = out[:int(RING_BURST_S * rate)], out[int((RING_BURST_S + 0.1) * rate):]
    duck = 0.5 * 10 ** (-18 / 20)
    assert np.abs(burst).max() > 0.2                          # the alert is loud
    assert np.abs(gap).max() == pytest.approx(duck, rel=0.05)  # only the ducked sound in the gap
    m.render(int(1.5 * rate))                                 # into the next period's quiet part
    assert not m.ring_audible()
    m.hold_ring(True)
    m.render(int(2.5 * rate))                                 # held through the next burst: quiet
    assert not m.ring_audible() and np.abs(m.render(rate)).max() < 0.1
    m.stop_ring()
    m.render(rate)
    assert m.render(100)[-1] == pytest.approx(0.5, rel=0.05)  # un-ducked once the ring stops


@pytest.fixture
def lap(tmp_path):
    w = {"text": [], "audio": []}

    async def send_text(s):
        w["text"].append(protocol.parse(s))

    async def send_bytes(b):
        w["audio"].append(protocol.unpack_audio(b))

    async def fetch(url):
        raise AssertionError

    clk = Clock()
    s = LaptopSatellite(Mixer(16000, now=clk), SoundStore(tmp_path / "c", None, 16000), send_text, send_bytes,
                        fetch, now=clk)
    s.w, s.clock = w, clk
    return s


async def test_laptop_alert_turn_hears_stop_between_bursts(lap):
    t = {"id": "t1", "label": "", "name": "20 second timer", "duration_s": 20, "ends_at": 1010.0, "ringing": False}
    await lap.on_text({"t": "welcome", "server_time": 1000.0, "config": {}, "timers": [t]})
    lap.clock.t += 10
    await lap.tick()
    assert lap.mixer.ringing and {"t": "timer.rang", "id": "t1"} in lap.w["text"]
    await lap.on_text({"t": "turn_start", "turn": 4, "alert": True})
    assert lap.phase == "alert" and not lap.mixer.ring_held
    voice = b"\1\0" * 320
    await lap.mic(voice)                                   # a burst is sounding: the server gets silence
    lap.mixer.render(int(1.6 * 16000))                     # into the quiet part
    lap.clock.t += 0.6                                     # past the echo tail
    await lap.mic(voice)
    assert [f.pcm for f in lap.w["audio"]] == [bytes(640), voice]
    await lap.on_text({"t": "listening"})                  # the server heard speech: hold the ring
    assert lap.mixer.ring_held and lap.mixer.ringing
    await lap.on_text({"t": "timers", "list": []})         # "stop" worked on the server
    assert not lap.mixer.ringing
    await lap.on_text({"t": "turn_end", "turn": 4, "reason": "done"})
    assert lap.phase == "idle"


async def test_laptop_button_stops_and_tells_server_even_after_reconnect(lap):
    t = {"id": "t1", "label": "tea", "name": "tea timer", "duration_s": 20, "ends_at": 1000.0, "ringing": True}
    await lap.on_text({"t": "welcome", "server_time": 1000.0, "config": {}, "timers": [t]})
    await lap.tick()
    assert lap.mixer.ringing
    await lap.wake()
    assert not lap.mixer.ringing and lap.w["text"][-1] == {"t": "timer.stop", "ids": ["t1"]}
    assert "wake" not in [m["t"] for m in lap.w["text"]]
    await lap.on_text({"t": "welcome", "server_time": 1000.0, "config": {}, "timers": [t]})   # server missed it
    assert lap.w["text"][-1] == {"t": "timer.stop", "ids": ["t1"]}
    await lap.tick()
    assert not lap.mixer.ringing                           # doesn't ring again
    await lap.wake()
    assert lap.w["text"][-1]["t"] == "wake"                # nothing ringing: Enter talks again


async def test_laptop_does_not_ring_a_stale_timer(lap):
    t = {"id": "old", "label": "", "duration_s": 20, "ends_at": 1000.0 - RING_MAX_S - 1}
    await lap.on_text({"t": "welcome", "server_time": 1000.0, "config": {}, "timers": [t]})
    await lap.tick()
    assert not lap.mixer.ringing


# ------------------------------------------------------------------ admin API
async def test_api_lists_and_clears_timers(cfg, services, clock, monkeypatch):
    import base64
    from aiohttp import ClientSession
    from aiohttp.test_utils import TestServer
    from homespeak.voice.app import Server
    from homespeak.voice.auth import DeviceAuth
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    srv = Server(cfg, services, hub=None, turnlog=None, auth=DeviceAuth({}))
    await services.timers.add("voice-left", 20, "pasta")
    await services.timers.add("voice-right", 45)
    ts = TestServer(srv.app())
    await ts.start_server()
    base = f"http://{ts.host}:{ts.port}"
    try:
        auth = {"Authorization": "Basic " + base64.b64encode(b"admin:pw").decode()}
        async with ClientSession(headers=auth) as s:
            async with s.get(f"{base}/api/timers") as r:
                d = await r.json()
            assert d["timers"]["voice-left"][0]["name"] == "pasta timer"
            assert d["timers"]["voice-left"][0]["remaining_s"] == 20
            async with s.post(f"{base}/api/timers/clear?device=voice-left") as r:
                assert r.status == 403                                 # needs a same-origin POST
            async with s.post(f"{base}/api/timers/clear?device=voice-left", headers={"Origin": base}) as r:
                assert len((await r.json())["cancelled"]) == 1
        assert [t.device for t in services.timers.list()] == ["voice-right"]
    finally:
        await ts.close()


# ------------------------------------------------------------------ clock times, alarms, "timer until 8 AM"
import datetime as dt
from zoneinfo import ZoneInfo

from homespeak.voice.timers.clock import ClockTime, day_word, next_occurrence, parse_clock, say_clock

LA = "America/Los_Angeles"


def local(*a) -> float:
    return dt.datetime(*a, tzinfo=ZoneInfo(LA)).timestamp()


@pytest.mark.parametrize("text,want", [
    ("8:00 AM", (8, 0, False)), ("8am", (8, 0, False)), ("8 a.m.", (8, 0, False)), ("8 PM", (20, 0, False)),
    ("20:30", (20, 30, False)), ("08:00", (8, 0, False)), ("noon", (12, 0, False)), ("midnight", (0, 0, False)),
    ("12 am", (0, 0, False)), ("12 pm", (12, 0, False)), ("12:30 AM", (0, 30, False)), ("12:05 pm", (12, 5, False)),
    ("quarter past 7 pm", (19, 15, False)), ("quarter to 8 am", (7, 45, False)), ("half past six in the evening",
                                                                                 (18, 30, False)),
    ("ten past 6", (6, 10, True)), ("quarter to 1 pm", (12, 45, False)), ("quarter past midnight", (0, 15, False)),
    ("quarter to midnight", (23, 45, False)), ("quarter to noon", (11, 45, False)), ("half past noon", (12, 30, False)),
    ("eight thirty", (8, 30, True)), ("seven forty five am", (7, 45, False)), ("six oh five am", (6, 5, False)),
    ("7 o'clock", (7, 0, True)), ("7 in the morning", (7, 0, False)), ("10 at night", (22, 0, False)),
    ("3 at night", (3, 0, False)), ("tomorrow at 6:30 am", (6, 30, False)),
])
def test_parse_clock(text, want):
    assert parse_clock(text) == ClockTime(*want)


@pytest.mark.parametrize("text", ["", "soon", "25:00", "8:75", "13 am", "half to 8", "in ten minutes"])
def test_parse_clock_rejects(text):
    with pytest.raises(ValueError):
        parse_clock(text)


def test_say_clock():
    assert [say_clock(*hm) for hm in ((8, 0), (20, 30), (12, 0), (0, 0), (0, 15), (12, 45))] == \
        ["8 AM", "8:30 PM", "noon", "midnight", "12:15 AM", "12:45 PM"]


def test_next_occurrence_today_tomorrow_and_just_passed():
    now = local(2026, 12, 12, 21, 30)
    ts, h = next_occurrence(parse_clock("8 AM"), now, LA)
    assert ts == local(2026, 12, 13, 8, 0) and day_word(ts, now, LA) == "tomorrow"
    now = local(2026, 12, 12, 8, 0, 30)                            # 8 AM just passed: tomorrow
    assert next_occurrence(parse_clock("8:00 am"), now, LA)[0] == local(2026, 12, 13, 8, 0)
    now = local(2026, 12, 12, 7, 59)                               # a minute ahead: today
    ts, _ = next_occurrence(parse_clock("8:00 am"), now, LA)
    assert ts - now == 60 and day_word(ts, now, LA) == "today"
    now = local(2026, 12, 12, 23, 50)                              # across midnight
    assert next_occurrence(parse_clock("12:10 am"), now, LA)[0] - now == 20 * 60
    # no AM/PM: whichever comes first
    assert next_occurrence(parse_clock("7"), local(2026, 12, 12, 22, 30), LA)[1] == 7
    assert next_occurrence(parse_clock("7"), local(2026, 12, 12, 14, 0), LA)[1] == 19
    assert next_occurrence(parse_clock("12:30"), local(2026, 12, 12, 23, 0), LA)[1] == 0


def test_next_occurrence_across_dst():
    # fall back (2026-11-01): 10 PM Saturday to 8 AM Sunday is 11 hours
    now = local(2026, 10, 31, 22, 0)
    assert next_occurrence(parse_clock("8 am"), now, LA)[0] - now == 11 * 3600
    # spring forward (2027-03-14): 10 PM Saturday to 8 AM Sunday is 9 hours
    now = local(2027, 3, 13, 22, 0)
    assert next_occurrence(parse_clock("8 am"), now, LA)[0] - now == 9 * 3600
    # 2:30 AM doesn't exist that night: it rings at 3:30 AM PDT
    ts, _ = next_occurrence(parse_clock("2:30 am"), now, LA)
    assert dt.datetime.fromtimestamp(ts, ZoneInfo(LA)).strftime("%H:%M %Z") == "03:30 PDT"


async def test_alarms_set_list_cancel(toolset, ctx, services, clock):
    clock.t = local(2026, 12, 12, 21, 30)
    r = await call(toolset, ctx, "set_alarm", time="8:00 AM")
    assert r["ok"] and r["name"] == "8 AM alarm" and r["rings_at"] == "8 AM tomorrow" and r["in"] == "10 hours 30 minutes"
    assert (await call(toolset, ctx, "set_alarm", time="8 am"))["already_set"]
    await call(toolset, ctx, "set_alarm", time="quarter past 11 pm", label="meds")
    await call(toolset, ctx, "set_timer", minutes=5)
    lst = await call(toolset, ctx, "list_timers")
    assert [t["name"] for t in lst["timers"]] == ["5 minute timer"]
    assert [(a["name"], a["rings_at"]) for a in lst["alarms"]] == [("meds alarm", "11:15 PM today"),
                                                                    ("8 AM alarm", "8 AM tomorrow")]
    assert "Alarms: 2" in describe_now(services, "voice-left", "bedroom")
    assert (await call(toolset, ctx, "cancel_timer", all=True))["cancelled"] == ["5 minute timer"]
    assert len(services.timers.of_kind("voice-left", "alarm")) == 2          # "cancel all timers" keeps alarms
    assert "error" in await call(toolset, ctx, "cancel_alarm", time="9 am")
    assert (await call(toolset, ctx, "cancel_alarm", time="8 AM"))["cancelled"] == ["8 AM alarm"]
    await call(toolset, ctx, "set_alarm", time="6:30")
    assert (await call(toolset, ctx, "cancel_alarm", all=True))["cancelled"] == ["meds alarm", "6:30 AM alarm"]
    assert "error" in await call(toolset, ctx, "set_alarm", time="sometime")


async def test_timer_until_a_clock_time(toolset, ctx, services, clock):
    clock.t = local(2026, 12, 13, 0, 18)
    r = await call(toolset, ctx, "set_timer", until="8:00 am")
    assert r["duration"] == "7 hours 42 minutes" and r["until"] == "8 AM" and r["name"] == "8 AM timer"
    assert "7 hours 42 minutes" in r["say"]
    clock.t = local(2026, 12, 13, 21, 0)
    r = await call(toolset, ctx, "set_timer", until="quarter past 9 pm")
    assert r["duration"] == "15 minutes"
    r = await call(toolset, ctx, "set_timer", until="8:59 pm")              # just passed: 23 hours 59 minutes
    assert r["duration"] == "23 hours 59 minutes" and r["until"] == "8:59 PM tomorrow"
    assert "error" in await call(toolset, ctx, "set_timer", until="8 am", minutes=5)
    left = (await call(toolset, ctx, "list_timers"))["timers"]
    assert sorted(t["name"] for t in left) == ["8 AM timer", "8:59 PM timer", "9:15 PM timer"]
    assert all(t.kind == "timer" for t in services.timers.list())


async def test_alarm_rings_announces_and_snoozes(alert_hub, services, clock):
    hub = alert_hub("snooze")
    sat, link = await connect(hub)
    clock.t = local(2026, 12, 12, 7, 59)
    await services.timers.add("voice-left", 60, kind="alarm", clock="8 AM")
    await services.timers.add("voice-left", 60, "tea")
    clock.t += 60
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    assert hub.brain.tts.spoken == ["It's 8 AM, your alarm. The tea timer is done."]
    pushed = [m for m in link.text if m["t"] == "timers"][-1]["list"]
    assert {(t["kind"], t["ringing"]) for t in pushed} == {("alarm", True), ("timer", True)}
    hub.turn_done.clear()
    await say(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    left = services.timers.list()
    assert [(t.name, t.kind, t.ringing) for t in left] == [("8 AM alarm", "alarm", False)]     # snoozed
    assert left[0].ends_at == pytest.approx(clock.t + 9 * 60)


async def test_snooze_tool_and_phrases(toolset, ctx, services, clock):
    from homespeak.voice.timers.alert import is_snooze_phrase
    assert is_snooze_phrase("Snooze") and is_snooze_phrase("snooze for five more minutes")
    assert not is_snooze_phrase("stop") and not is_snooze_phrase("snooze the pasta timer and play rain")
    assert "error" in await call(toolset, ctx, "snooze_alarm")
    await services.timers.add("voice-left", 1, kind="alarm", clock="6 AM")
    clock.t += 1
    await services.timers.fire_due()
    assert (await call(toolset, ctx, "snooze_alarm", minutes=5))["snoozed"] == ["6 AM alarm"]
    assert services.timers.list()[0].remaining(clock.t) == 300
    await services.timers.add("voice-left", 1, "tea")
    clock.t += 1
    await services.timers.fire_due()
    r = await call(toolset, ctx, "snooze_alarm")                 # only a timer rings: snooze stops it
    assert r["ok"] and r["stopped"] == ["tea timer"] and not services.timers.ringing("voice-left")
    assert [t.name for t in services.timers.list()] == ["6 AM alarm"]


async def test_snooze_said_while_only_a_timer_rings_stops_it(alert_hub, services, clock):
    hub = alert_hub("snooze")
    sat, link = await connect(hub)
    await services.timers.add("voice-left", 60, "tea")
    clock.t += 60
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    hub.turn_done.clear()
    await say(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    assert services.timers.list() == []


async def test_laptop_alarm_has_its_own_sound(lap):
    a = {"id": "a1", "kind": "alarm", "label": "", "name": "8 AM alarm", "duration_s": 60, "ends_at": 1000.0}
    await lap.on_text({"t": "welcome", "server_time": 1000.0, "config": {}, "timers": [a]})
    await lap.tick()
    assert lap.mixer.ringing and lap.mixer.ring_sound == "alarm"
    timer = lap.mixer.__class__(16000, now=lap.clock)
    timer.ring()
    assert timer.ring_sound == "timer"
    assert not np.allclose(lap.mixer.render(16000), timer.render(16000))


async def test_snooze_button_message(alert_hub, services, clock):
    # the Mac app's Snooze button: timer.snooze snoozes ringing alarms and stops ringing timers, like the word
    hub = alert_hub()
    sat, link = await connect(hub)
    clock.t = local(2026, 12, 12, 7, 59)
    await services.timers.add("voice-left", 60, kind="alarm", clock="8 AM")
    await services.timers.add("voice-left", 60, "tea")
    clock.t += 60
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    hub.turn_done.clear()
    await hub.satellite_message(sat, {"t": "timer.snooze"})
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    left = services.timers.list()
    assert [(t.name, t.ringing) for t in left] == [("8 AM alarm", False)]
    assert left[0].ends_at == pytest.approx(clock.t + 9 * 60)


# ------------------------------------------------------------------ screens: set order, rings on their own device, +1 min
async def test_screen_timers_keep_the_order_they_were_set(alert_hub, services, clock):
    hub = alert_hub()
    await services.timers.add("voice-left", 600, "pasta")
    await services.timers.add("voice-left", 120, "tea")
    assert [t["label"] for t in hub.timers_payload("voice-left")] == ["pasta", "tea"]
    assert [t.label for t in services.timers.list("voice-left")] == ["tea", "pasta"]  # spoken soonest first


async def test_a_ring_shows_only_on_its_own_devices_screen(alert_hub, services, clock):
    hub = alert_hub()
    sat, link = await connect(hub)
    own, other = FakeLink(), FakeLink()
    s_own = await hub.screen_connected("nightstand-left", own)
    await hub.screen_connected("kitchen", other)  # a screen with no voice of its own
    assert other.text[-1] == {"t": "rings", "list": []}
    t = await services.timers.add("voice-left", 20, "pasta")
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    rings = [m for m in own.text if m["t"] == "rings"][-1]["list"]
    assert [(r["id"], r["name"], r["device"]) for r in rings] == [(t.id, "pasta timer", "voice-left")]
    assert [m["list"] for m in other.text if m["t"] == "rings"] == [[]]   # never shown (nor rung) elsewhere
    other2 = FakeLink()
    await hub.screen_connected("kitchen", other2)                           # nor on connect
    assert [m["list"] for m in other2.text if m["t"] == "rings"] == [[]]
    hub.turn_done.clear()
    await hub.screen_message(s_own, {"t": "timer.stop", "ids": [t.id]})
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    assert services.timers.list() == []
    assert [m for m in own.text if m["t"] == "rings"][-1]["list"] == []
    assert [m for m in link.text if m["t"] == "timers"][-1]["list"] == []  # the ringing device stops too


async def test_stop_the_timer_on_another_device_stops_a_ring_elsewhere(toolset, ctx, services, clock):
    await services.timers.add("voice-other", 5, "tea")
    clock.t += 5
    await services.timers.fire_due()
    assert (await call(toolset, ctx, "stop_timer_alert"))["stopped"] == ["tea timer"]
    assert services.timers.list() == []


async def test_plus_one_minute_from_the_screen(alert_hub, services, clock):
    hub = alert_hub()
    sat, link = await connect(hub)
    scr = FakeLink()
    s = await hub.screen_connected("nightstand-left", scr)
    run = await services.timers.add("voice-left", 600, "pasta")
    await hub.screen_message(s, {"t": "timer.extend", "id": run.id, "s": 60})
    got = services.timers.get(run.id)
    assert got.ends_at == pytest.approx(clock.t + 660) and got.duration_s == 660
    ring = await services.timers.add("voice-left", 20, "tea")
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    hub.turn_done.clear()
    await hub.screen_message(s, {"t": "timer.extend", "id": ring.id})
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    tea = [t for t in services.timers.list() if t.label == "tea"]
    assert len(tea) == 1 and tea[0].id != ring.id and not tea[0].ringing
    assert tea[0].ends_at == pytest.approx(clock.t + 60)


async def test_plus_one_minute_on_a_timer_that_is_up_but_not_yet_marked_ringing(services, clock):
    tea = await services.timers.add("voice-left", 20, "tea")
    clock.t += 21  # the device rings it before its timer.rang or the scheduler reaches the server
    new = await services.timers.extend(tea.id, 60)
    assert new.id != tea.id and services.timers.get(tea.id) is None
    assert new.ends_at == pytest.approx(clock.t + 60) and not new.ringing


async def test_snooze_from_the_screen(alert_hub, services, clock):
    hub = alert_hub()
    sat, link = await connect(hub)
    scr = FakeLink()
    s = await hub.screen_connected("nightstand-left", scr)
    await services.timers.add("voice-left", 60, kind="alarm", clock="8 AM")
    clock.t += 60
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    hub.turn_done.clear()
    await hub.screen_message(s, {"t": "timer.snooze"})
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    left = services.timers.list()
    assert [(t.name, t.ringing) for t in left] == [("8 AM alarm", False)]
    assert left[0].ends_at == pytest.approx(clock.t + 9 * 60)


async def test_extend_refuses_an_alarm_and_silly_amounts(services, clock):
    alarm = await services.timers.add("voice-left", 60, kind="alarm", clock="8 AM")
    tea = await services.timers.add("voice-left", 60, "tea")
    assert await services.timers.extend(alarm.id, 60) is None
    assert await services.timers.extend(tea.id, 0) is None
    assert await services.timers.extend(tea.id, 7200) is None
    assert await services.timers.extend("nope", 60) is None


def test_stop_phrases_that_name_a_ring():
    from homespeak.voice.timers.alert import stops_a_ring_elsewhere
    for t in ("stop the timer", "turn off the alarm", "OK stop the timers", "stop that timer please",
              "stop the alarm", "turn off the kitchen timer", "stop the pasta timer", "silence the alarm"):
        assert stops_a_ring_elsewhere(t), t
    for t in ("stop", "stop it", "turn it off", "silence", "OK", "thanks", "done", "stop the rain",
              "stop the kitchen music", "set a timer", "cancel the timer", "cancel the pasta timer",
              "stop the big red kitchen timer", "stop the timer and play music",
              "stop the timer and set another timer", "stop the timer set another timer"):
        assert not stops_a_ring_elsewhere(t), t


async def test_a_bare_stop_here_never_stops_rings_on_other_devices(alert_hub, services, clock):
    hub = alert_hub("Stop.")
    sat, link = await connect(hub)
    a = await services.timers.add("voice-other", 5, "pasta")
    clock.t += 5
    await services.timers.start_ringing([a])
    hub.turn_done.clear()
    await hub.start_turn(sat, tap=True)
    for _ in range(12):
        hub.satellite_audio(sat, sat.turn.number, speech_frame())
    await until(lambda: sat.turn is None or sat.turn.phase == "listening")
    if sat.turn:
        sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    assert [t.ringing for t in services.timers.list()] == [True]     # still ringing on its own device
    rec = [r for r in hub.turnlog.recent(5) if r.heard == "Stop."][0]
    assert not any(c["name"] == "stop_timer_alert" for c in rec.tool_calls)


async def test_turn_off_the_kitchen_timer_here_stops_every_ring_on_other_devices(alert_hub, services, clock):
    hub = alert_hub("Turn off the kitchen timer.")
    sat, link = await connect(hub)
    a = await services.timers.add("voice-other", 5, "pasta")
    b = await services.timers.add("voice-right", 5, "tea")
    clock.t += 5
    await services.timers.start_ringing([a, b])
    hub.turn_done.clear()
    await hub.start_turn(sat, tap=True)
    for _ in range(12):
        hub.satellite_audio(sat, sat.turn.number, speech_frame())
    await until(lambda: sat.turn is None or sat.turn.phase == "listening")
    if sat.turn:
        sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    assert services.timers.list() == []                 # an explicit request with several elsewhere: all of them
    rec = [r for r in hub.turnlog.recent(5) if r.heard == "Turn off the kitchen timer."][0]
    assert sorted(rec.tool_calls[0]["result"]["stopped"]) == ["pasta timer", "tea timer"]


async def test_stop_the_timer_said_here_stops_a_ring_on_another_device(alert_hub, services, clock):
    hub = alert_hub("Stop the timer.")
    sat, link = await connect(hub)
    other = await services.timers.add("voice-other", 5, "pasta")
    clock.t += 5
    await services.timers.start_ringing([other])
    hub.turn_done.clear()
    await hub.start_turn(sat, tap=True)
    for _ in range(12):
        hub.satellite_audio(sat, sat.turn.number, speech_frame())
    await until(lambda: sat.turn is None or sat.turn.phase == "listening")
    if sat.turn:
        sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    assert services.timers.list() == []
    assert hub.brain.llm.requests == []      # the server's, not the model's
    rec = [r for r in hub.turnlog.recent(5) if r.heard == "Stop the timer."][0]
    assert rec.tool_calls[0]["name"] == "stop_timer_alert" and rec.tool_calls[0]["result"]["stopped"] == ["pasta timer"]


def test_extend_timer_eval_cases_with_a_scripted_model(monkeypatch, tmp_path):
    """#90's eval cases against the real tool and the runner's timers, with the model's part scripted."""
    from scripted_cases import run_cases, turn
    answers = {
        "add two minutes to the pasta timer": turn("Pasta timer, 12 minutes left.",
                                                   ("extend_timer", {"minutes": 2, "label": "pasta"})),
        "add five more minutes to my timer": turn("15 minutes left.", ("extend_timer", {"minutes": 5})),
        "add a minute to the timer": turn("The pasta timer or the tea timer?"),
    }
    ids = ["timer-add-two-minutes-to-pasta", "timer-add-five-minutes-only-one", "timer-add-time-which-one"]
    for rid, r in run_cases(monkeypatch, tmp_path, answers, ids).items():
        assert r.passed, (rid, r.fails)
    # cancelling and setting it again instead fails the case
    answers["add two minutes to the pasta timer"] = turn("Done.", ("cancel_timer", {"label": "pasta"}),
                                                         ("set_timer", {"minutes": 12, "label": "pasta"}))
    r = run_cases(monkeypatch, tmp_path, answers, ["timer-add-two-minutes-to-pasta"])["timer-add-two-minutes-to-pasta"]
    assert not r.passed


@pytest.mark.parametrize("heard", ["Hey Jarvis, add a minute.", "Hey, Jarvis. One more minute please."])
async def test_wake_word_then_add_a_minute_in_the_alert_turn(alert_hub, services, clock, heard):
    """#90, B7 (bench run Dec 28): on the Satellite1 the wake word said over a ring now holds the ring and lets the
    alert turn hear what follows (it no longer stops it), so the wake word itself comes through the STT. It is
    taken off before the phrase is matched: the timer runs a minute more, without the model."""
    hub = alert_hub(heard)
    sat, link = await connect(hub)
    sat.wake_words = ["hey_jarvis"]
    await services.timers.add("voice-left", 20, "kettle")
    clock.t += 20
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    hub.turn_done.clear()
    await say(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    [t] = services.timers.list("voice-left")
    assert not t.ringing and t.remaining(clock()) == 60
    assert hub.brain.llm.requests == []


async def test_wake_word_then_snooze_in_the_alert_turn(alert_hub, services, clock):
    """B15 (bench run Dec 28): "Hey Jarvis, snooze" over a ringing alarm snoozes it."""
    hub = alert_hub("Hey Jarvis, snooze.")
    sat, link = await connect(hub)
    sat.wake_words = ["hey_jarvis"]
    clock.t = local(2026, 12, 28, 16, 7)
    await services.timers.add("voice-left", 60, kind="alarm", clock="4:08 PM")
    clock.t += 60
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    hub.turn_done.clear()
    await say(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 2)
    [a] = services.timers.list("voice-left")
    assert not a.ringing and a.ends_at == pytest.approx(clock.t + 9 * 60)
    assert hub.brain.llm.requests == []
