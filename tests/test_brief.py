# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Morning brief (#4)."""
import asyncio
import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from homespeak.voice.brief import is_morning_alarm, morning_brief
from homespeak.voice.cal import CalendarReader, FakeCalendarSource
from homespeak.voice.config import Features
from homespeak.voice.ha.fake import FakeHA

FIXTURES = yaml.safe_load((Path(__file__).parent.parent / "evals/ha/fixtures.yaml").read_text())
TZ = "America/Los_Angeles"
CALS = {"Family": "family", "Work": "Jordan's work"}


@pytest.fixture
def morning(services, clock, snapshot):
    clock.t = dt.datetime(2026, 12, 11, 6, 30, tzinfo=ZoneInfo(TZ)).timestamp()
    services.ha = FakeHA(snapshot, data=FIXTURES)
    services.calendar = CalendarReader(FakeCalendarSource(FIXTURES["calendars"], ZoneInfo(TZ)), ZoneInfo(TZ),
                                       now=clock)
    services.features = Features(weather_entity="weather.forecast_home", calendars=dict(CALS), morning_brief=True)
    services.timezone = TZ
    return services


async def test_brief_text(morning):
    assert await morning_brief(morning, "voice-left") == ("Good morning. Today: rain until 4 PM, high of 46, low of "
                                                         "38. First up: Kids' dentist at 8:15 AM.")


async def test_brief_without_sources(morning, clock):
    clock.t += 3 * 86400                     # Monday: dry and cloudy-ish, the concert in the evening
    assert await morning_brief(morning, "voice-left") == ("Good morning. Today: cloudy, a chance of rain, high of 48, "
                                                         "low of 40. First up: School concert at 6:30 PM.")
    morning.features = Features()
    assert await morning_brief(morning, "voice-left") == "Good morning."
    morning.features = Features(weather_entity="weather.forecast_home", calendars=dict(CALS))
    morning.ha.available = False                 # no weather, but the calendar doesn't need HA
    assert await morning_brief(morning, "voice-left") == "Good morning. First up: School concert at 6:30 PM."
    morning.calendar.clear()
    morning.calendar.source.available = False
    assert await morning_brief(morning, "voice-left") == "Good morning."


async def test_morning_alarm_only(morning):
    t = await morning.timers.add("voice-left", 60, kind="alarm", clock="6:31 AM")
    timer = await morning.timers.add("voice-left", 60)
    assert is_morning_alarm([t], TZ) and not is_morning_alarm([timer], TZ)
    evening = await morning.timers.add("voice-left", 13 * 3600, kind="alarm", clock="7:30 PM")
    assert not is_morning_alarm([evening], TZ)


async def test_stop_tells_the_hub_but_snooze_does_not(morning):
    seen = []
    morning.timers.on_stopped = lambda dev, ts: seen.append([t.name for t in ts])
    a = await morning.timers.add("voice-left", 0, kind="alarm", clock="6:30 AM")
    await morning.timers.start_ringing([a])
    from homespeak.voice.tools.timer_tools import snooze
    await snooze(morning.timers, "voice-left")
    assert seen == []
    b = morning.timers.of_kind("voice-left", "alarm")[0]
    await morning.timers.start_ringing([b])
    await morning.timers.dismiss("voice-left")
    assert seen == [["6:30 AM alarm"]]
    c = await morning.timers.add("voice-left", 0, kind="alarm", clock="6:30 AM")
    await morning.timers.start_ringing([c])
    await morning.timers.cancel(c.id)                     # "cancel my alarm" while it rings counts as a stop
    assert len(seen) == 2


async def test_hub_speaks_the_brief_after_the_alert(morning, cfg, toolset):
    from test_chain_and_hub import FakeLink, connect
    from homespeak.voice.brains.chain import ChainBrain
    from homespeak.voice.brains.llm import ScriptedLLM
    from homespeak.voice.devices.hub import Hub
    from homespeak.voice.speech.fake import FakeSTT, FakeTTS
    from homespeak.voice.turnlog.store import TurnLog
    brains = {"test": ChainBrain("test", "S", ScriptedLLM([]), FakeSTT(""), FakeTTS())}
    hub = Hub(cfg, morning, toolset, lambda n: brains[n], TurnLog(None))
    sat, link = await connect(hub)
    scr = FakeLink()
    await hub.screen_connected("nightstand-left", scr)
    a = await morning.timers.add("voice-left", 0, kind="alarm", clock="6:30 AM")
    await morning.timers.start_ringing([a])
    await asyncio.sleep(0.05)
    assert sat.turn is not None and sat.turn.alert
    await hub.satellite_message(sat, {"t": "timer.stop"})          # the talk button
    for _ in range(60):
        if any(m.get("t") == "reply" and str(m.get("text", "")).startswith("Good morning") for m in scr.text):
            break
        await asyncio.sleep(0.05)
    brief = [m for m in scr.text if m.get("t") == "reply" and str(m.get("text", "")).startswith("Good morning")]
    assert brief and "Kids' dentist" in brief[0]["text"]
    assert any(f.turn == 0 for f in link.audio)
    # off: nothing
    morning.features.morning_brief = False
    n = len(scr.text)
    b = await morning.timers.add("voice-left", 0, kind="alarm", clock="6:30 AM")
    await morning.timers.start_ringing([b])
    await asyncio.sleep(0.05)
    await hub.satellite_message(sat, {"t": "timer.stop"})
    await asyncio.sleep(0.3)
    assert not any(str(m.get("text", "")).startswith("Good morning") for m in scr.text[n:])


def test_brief_eval_cases_with_a_scripted_model(monkeypatch, tmp_path):
    from scripted_cases import run_cases, turn
    brief = "Good morning. Today: rain until 4 PM, high of 46, low of 38. First up: Kids' dentist at 8:15 AM."
    answers = {"stop": turn("", ("stop_timer_alert", {})), "snooze": turn("", ("snooze_alarm", {})),
               "ok I'm up": turn("", ("stop_timer_alert", {})),
               "good morning": turn(brief, ("get_briefing", {})),
               "what's my day look like": turn(brief, ("get_briefing", {})),
               "give me my briefing": turn(brief, ("get_briefing", {}))}
    ids = ["brief-not-after-morning-alarm", "brief-good-morning", "brief-whats-my-day", "brief-give-me-my-briefing",
           "brief-after-morning-alarm-when-on", "brief-not-on-snooze", "brief-after-snooze-then-stop",
           "brief-not-for-a-timer", "brief-not-for-an-evening-alarm"]
    for rid, r in run_cases(monkeypatch, tmp_path, answers, ids).items():
        assert r.passed, (rid, r.fails)



async def test_get_briefing_on_request(morning, toolset, ctx):
    r = (await toolset.call("get_briefing", {}, ctx)).result
    assert r["untrusted_briefing"].startswith("Good morning. Today: rain until 4 PM") and "dentist" in r["untrusted_briefing"]
    assert ctx.conversation.web_used_in == ctx.conversation.turn_index        # event titles: no house changes now
    morning.features = Features()
    r = (await toolset.call("get_briefing", {}, ctx)).result
    assert r["untrusted_briefing"] == "" and "couldn't" in r["say"]


def test_house_config_never_briefs_on_its_own():
    from homespeak.voice.config import load_config
    c = load_config(Path(__file__).parent.parent / "evals/house/voice.yaml", env={})
    assert c.features.morning_brief is False


async def test_brief_reads_only_calendars_the_person_present_may_hear(morning, toolset):
    """D48: the first event comes only from calendars the speaker may hear; after an alarm that is nobody."""
    from homespeak.voice.config import parse_calendars
    from homespeak.voice.tools.base import Conversation, DeviceContext, ToolContext
    cals, access = parse_calendars([{"name": "Family", "owner": "jordan"}, "Work"])
    morning.features = Features(weather_entity="weather.forecast_home", calendars=cals, calendar_access=access)
    assert await morning_brief(morning, "voice-left") == ("Good morning. Today: rain until 4 PM, high of 46, low of "
                                                         "38. First up: Team standup at 9 AM.")
    dev = DeviceContext("web", "", signed_in="jordan", speaker="jordan")
    r = (await toolset.call("get_briefing", {}, ToolContext(morning, dev, Conversation()))).result
    assert "Kids' dentist at 8:15 AM" in r["untrusted_briefing"]
