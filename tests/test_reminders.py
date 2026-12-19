# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Reminders (#1): the store, the tools, and speaking them at their time."""
import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from homespeak.voice.reminders.chime import chime_pcm, reminder_text
from homespeak.voice.reminders.store import LATE_MAX_S, ReminderStore
from homespeak.voice.timers.clock import on_day, parse_clock, say_when

TZ = "America/Los_Angeles"
THU_2230 = dt.datetime(2026, 12, 10, 22, 30, tzinfo=ZoneInfo(TZ)).timestamp()


def local(ts):
    return dt.datetime.fromtimestamp(ts, ZoneInfo(TZ)).strftime("%a %H:%M")


@pytest.fixture
def rctx(ctx, services, clock):
    clock.t = THU_2230 - 4 * 3600           # Thursday 18:30
    services.timezone = TZ
    services.reminders = ReminderStore(now=clock)
    return ctx


async def call(toolset, ctx, name, **args):
    return (await toolset.call(name, args, ctx)).result


def test_on_day_and_say_when():
    now = THU_2230 - 4 * 3600
    assert local(on_day(parse_clock("9"), "tomorrow", now, TZ)[0]) == "Fri 09:00"       # no AM/PM: daytime
    assert local(on_day(parse_clock("3"), "saturday", now, TZ)[0]) == "Sat 15:00"
    assert local(on_day(parse_clock("8"), "today", now, TZ)[0]) == "Thu 20:00"           # today: still ahead
    assert local(on_day(parse_clock("7 PM"), "thursday", now, TZ)[0]) == "Thu 19:00"       # later today
    # a weekday whose time has passed today is next week's; a past time today is an error
    assert dt.datetime.fromtimestamp(on_day(parse_clock("5 PM"), "thursday", now, TZ)[0], ZoneInfo(TZ)).day == 17
    with pytest.raises(ValueError):
        on_day(parse_clock("5 PM"), "today", now, TZ)
    assert say_when(now + 3600, now, TZ) == "7:30 PM today"
    assert say_when(on_day(parse_clock("9 AM"), "tomorrow", now, TZ)[0], now, TZ) == "9 AM tomorrow"
    assert say_when(on_day(parse_clock("9 AM"), "2026-12-24", now, TZ)[0], now, TZ) == "9 AM on December 24"


async def test_set_list_and_move_that(toolset, rctx, services):
    r = await call(toolset, rctx, "set_reminder", text="take out the bins", time="7:00 PM")
    assert r["ok"] and r["when"] == "7 PM today"
    r = await call(toolset, rctx, "set_reminder", text="call the dentist", time="9", day="tomorrow")
    assert r["when"] == "9 AM tomorrow"
    lst = (await call(toolset, rctx, "list_reminders"))["reminders"]
    assert lst == [{"text": "take out the bins", "when": "7 PM today"},
                   {"text": "call the dentist", "when": "9 AM tomorrow"}]
    # "move that to 10": the last one set (the dentist), on its own day, the nearer of 10 AM / 10 PM
    r = await call(toolset, rctx, "edit_reminder", time="10")
    assert r["was"]["text"] == "call the dentist" and r["now"]["when"] == "10 AM tomorrow"
    # "move the bins one to 8": 8 PM today, not 8 AM tomorrow
    r = await call(toolset, rctx, "edit_reminder", which="the bins", time="8")
    assert r["now"] == {"text": "take out the bins", "when": "8 PM today"}
    # now the bins reminder is the last one changed
    r = await call(toolset, rctx, "edit_reminder", later_minutes=30)
    assert r["now"]["when"] == "8:30 PM today"
    r = await call(toolset, rctx, "edit_reminder", which="bins", day="tomorrow")
    assert r["now"]["when"] == "8:30 PM tomorrow"
    r = await call(toolset, rctx, "edit_reminder", which="dentist", text="call the dentist about Friday")
    assert r["now"] == {"text": "call the dentist about Friday", "when": "10 AM tomorrow"}


async def test_in_minutes_and_errors(toolset, rctx):
    r = await call(toolset, rctx, "set_reminder", text="check the oven", minutes=20)
    assert r["when"] == "6:50 PM today"
    assert "when" in (await call(toolset, rctx, "set_reminder", text="x"))["error"]
    assert "error" in await call(toolset, rctx, "set_reminder", text="", time="7 PM")
    assert "passed" in (await call(toolset, rctx, "set_reminder", text="x", time="5 PM", day="today"))["error"]
    assert "error" in await call(toolset, rctx, "set_reminder", text="x", time="banana")
    assert "error" in await call(toolset, rctx, "edit_reminder", which="dentist", time="8")
    assert "nothing to change" in (await call(toolset, rctx, "edit_reminder"))["error"]


async def test_delete(toolset, rctx, services):
    await call(toolset, rctx, "set_reminder", text="take out the bins", time="7 PM")
    await call(toolset, rctx, "set_reminder", text="water the plants", time="8 PM")
    await call(toolset, rctx, "set_reminder", text="water the garden", time="9 PM")
    r = await call(toolset, rctx, "delete_reminder", which="water")
    assert r["error"] == "ambiguous" and len(r["reminders"]) == 2
    r = await call(toolset, rctx, "delete_reminder", which="my bins reminder")
    assert r["deleted"] == ["take out the bins"]
    r = await call(toolset, rctx, "delete_reminder")             # "cancel that": the last one set
    assert r["deleted"] == ["water the garden"]
    assert "no reminder like" in (await call(toolset, rctx, "delete_reminder", which="dentist"))["error"]
    r = await call(toolset, rctx, "delete_reminder", all=True)
    assert r["deleted"] == ["water the plants"] and services.reminders.list() == []
    assert "no reminders" in (await call(toolset, rctx, "delete_reminder", all=True))["error"]


async def test_web_search_blocks_changes(toolset, rctx):
    rctx.conversation.web_used_in = rctx.conversation.turn_index
    assert "web search" in (await call(toolset, rctx, "set_reminder", text="x", minutes=5))["error"]


async def test_store_persists_and_fires(tmp_path, clock):
    clock.t = 1000.0
    s = ReminderStore(tmp_path / "r.sqlite", now=clock)
    await s.add("dev", "bins", 1100.0, "7 PM")
    await s.add("dev", "dentist", 1200.0, "8 PM")
    s = ReminderStore(tmp_path / "r.sqlite", now=clock)           # a restart keeps them
    assert [r.text for r in s.list("dev")] == ["bins", "dentist"]
    got = []
    busy = {"v": True}
    s.on_due = lambda dev, rs: (got.append((dev, [r.text for r in rs])), not busy["v"])[1]
    clock.t = 1150.0
    assert await s.fire_due() == [] and got == [("dev", ["bins"])]       # device busy: kept, tried again
    busy["v"] = False
    clock.t = 1250.0
    spoken = await s.fire_due()
    assert [r.text for r in spoken] == ["bins", "dentist"] and s.list() == []
    await s.add("dev", "late", 1300.0, "9 PM")
    clock.t = 1300.0 + LATE_MAX_S
    busy["v"] = True
    assert await s.fire_due() == [] and s.list() == []                    # too late: dropped


def test_chime_and_text():
    pcm = chime_pcm()
    assert len(pcm) % 2 == 0 and 0.9 < len(pcm) / 2 / 16000 < 1.3
    assert reminder_text(["take out the bins"]) == "Reminder: take out the bins."
    assert reminder_text(["bins", "call mum."]) == "Reminders: bins, and call mum."


async def test_hub_speaks_a_due_reminder_with_the_chime(cfg, services, toolset, clock):
    from test_chain_and_hub import FakeLink, connect
    from homespeak.voice.brains.chain import ChainBrain
    from homespeak.voice.brains.llm import ScriptedLLM
    from homespeak.voice.devices.hub import Hub
    from homespeak.voice.speech.fake import FakeSTT, FakeTTS
    from homespeak.voice.turnlog.store import TurnLog
    services.reminders = ReminderStore(now=clock)
    brains = {"test": ChainBrain("test", "S", ScriptedLLM([]), FakeSTT(""), FakeTTS())}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    await services.reminders.add("voice-left", "take out the bins", clock.t - 1, "7 PM")
    assert await services.reminders.fire_due() == []          # the device isn't connected yet: kept
    sat, link = await connect(hub)
    scr = FakeLink()
    await hub.screen_connected("nightstand-left", scr)
    spoken = await services.reminders.fire_due()
    assert [r.text for r in spoken] == ["take out the bins"] and services.reminders.list() == []
    assert link.audio and all(f.turn == 0 for f in link.audio)              # outside any turn
    assert len(link.audio) * 320 >= len(chime_pcm()) // 2                    # the chime, then the speech
    assert {"t": "reply", "text": "Reminder: take out the bins.", "final": True} in scr.text
    # not while a turn is open
    await services.reminders.add("voice-left", "feed the cat", clock.t - 1, "7 PM")
    await hub.start_turn(sat, tap=True)
    assert await services.reminders.fire_due() == []
    await hub.cancel_turn(sat)


def test_reminder_eval_cases_with_a_scripted_model(monkeypatch, tmp_path):
    from scripted_cases import run_cases, turn
    answers = {
        "remind me to take out the bins at 7 pm": turn("OK, 7 PM tomorrow.", ("set_reminder", {
            "text": "take out the bins", "time": "7:00 PM"})),
        "remind me in 20 minutes to check the oven": turn("OK.", ("set_reminder", {"text": "check the oven",
                                                                                  "minutes": 20})),
        "remind me tomorrow at 9 to call the dentist": turn("OK.", ("set_reminder", {
            "text": "call the dentist", "time": "9", "day": "tomorrow"})),
        "remind me at 6:30 tomorrow morning to pack the lunches": turn("OK.", ("set_reminder", {
            "text": "pack the lunches", "time": "6:30 AM", "day": "tomorrow"})),
        "move that to 8": turn("Moved to 8 PM.", ("edit_reminder", {"time": "8"})),
        "remind me to call mum at 11 tomorrow morning": turn("OK.", ("set_reminder", {
            "text": "call mum", "time": "11:00 AM", "day": "tomorrow"})),
        "push it back half an hour": turn("11:30 then.", ("edit_reminder", {"later_minutes": 30})),
        "delete my bins reminder": turn("Deleted.", ("delete_reminder", {"which": "bins"})),
        "what reminders do I have": turn("Bins at 7 PM tomorrow and the dentist Saturday at 9.",
                                         ("list_reminders", {})),
        "change the dentist reminder to call the vet instead": turn("Done.", ("edit_reminder", {
            "which": "dentist", "text": "call the vet"})),
        "delete the watering reminder": turn("The plants or the garden?", ("delete_reminder", {"which": "watering"})),
        "remind me to call mum": turn("When should I remind you?"),
        "remind me in 10 minutes to turn off the oven": turn("OK.", ("set_reminder", {
            "text": "turn off the oven", "minutes": 10})),
        "thanks": turn(""),
        "cancel all my reminders": turn("All cleared.", ("delete_reminder", {"all": True})),
    }
    ids = ["reminder-bins-7pm", "reminder-in-20-minutes", "reminder-tomorrow-morning", "reminder-early-not-alarm",
           "reminder-move-that", "reminder-push-back", "reminder-delete-bins", "reminder-list", "reminder-edit-text",
           "reminder-ambiguous-delete", "reminder-needs-a-time", "reminder-spoken-at-its-time",
           "reminder-cancel-all"]
    for rid, r in run_cases(monkeypatch, tmp_path, answers, ids).items():
        assert r.passed, (rid, r.fails)
