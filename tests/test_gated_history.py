# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""D44's "content left in the conversation when someone else speaks next": an exchange that read a gated calendar
(level owner or known) keeps its answer out of the follow-up history, and what it left to send ("send that to my
phone") goes only to the person it was read for, when they ask (tools/base.py keep_for_history, tools/phone.py)."""
import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from homespeak.voice.cal import CalendarReader, FakeCalendarSource
from homespeak.voice.config import Features, parse_calendars, parse_phones
from homespeak.voice.tools import phone
from homespeak.voice.tools.base import keep_for_history

FIXTURES = yaml.safe_load((Path(__file__).parent.parent / "evals/ha/fixtures.yaml").read_text())
TZ = "America/Los_Angeles"
PEOPLE = {"people": {"alex": {"notify": "mobile_app_alex_phone", "say": "Alex"},
                     "sam": {"notify": "mobile_app_sam_phone", "say": "Sam"}}}


@pytest.fixture
def gctx(ctx, services, clock):
    clock.t = dt.datetime(2026, 12, 10, 22, 30, tzinfo=ZoneInfo(TZ)).timestamp()
    services.calendar = CalendarReader(FakeCalendarSource(FIXTURES["calendars"], ZoneInfo(TZ)), ZoneInfo(TZ),
                                       now=clock)
    cals, access = parse_calendars([{"name": "Family"}, {"name": "Work", "say": "Alex's work", "owner": "alex"}])
    services.features = Features(calendars=cals, calendar_access=access, phones=parse_phones(PEOPLE))
    services.timezone = TZ
    return ctx


def exchange(ctx, text):
    ctx.conversation.turn_index += 1
    ctx.conversation.user_text = text


def answered(ctx, text, tool="get_calendar_events"):
    """What a brain returns for an exchange that called `tool` and then spoke `text`; kept as the hub keeps it."""
    added = [{"role": "user", "text": ctx.conversation.user_text},
             {"role": "assistant", "text": "", "tool_calls": [{"id": "1", "name": tool, "args": {}}]},
             {"role": "tool", "id": "1", "name": tool, "result": {"untrusted_events": ["x"]}},
             {"role": "assistant", "text": text}]
    phone.remember_reply(ctx.conversation, added)
    return keep_for_history(added, ctx.conversation)


async def cal(toolset, ctx, **args):
    return (await toolset.call("get_calendar_events", {"when": "tomorrow", **args}, ctx)).result


async def send(toolset, ctx, **args):
    return (await toolset.call("send_to_phone", args, ctx)).result


def notes(services):
    return [c for c in services.ha.calls if c.domain == "notify"]


async def test_an_owner_calendar_answer_is_withheld_from_the_history(toolset, gctx):
    gctx.device.speaker = "alex"
    exchange(gctx, "what's on my work calendar tomorrow")
    assert (await cal(toolset, gctx, calendar="work"))["read_for"] == "alex"
    kept = answered(gctx, "Standup at 9 and the budget review at 2.")
    assert kept[0] == {"role": "user", "text": "what's on my work calendar tomorrow"}     # the question stays
    assert len(kept) == 2 and kept[1]["role"] == "assistant" and not kept[1].get("tool_calls")
    assert "Standup" not in kept[1]["text"] and "Withheld" in kept[1]["text"] and "alex" in kept[1]["text"]


async def test_a_share_made_in_the_gated_exchange_is_private_at_once(toolset, gctx, services):
    """Same exchange: a route or answer kept before or after the calendar read is the person's before any history."""
    gctx.device.speaker = "alex"
    exchange(gctx, "what's on my work calendar, and send it to sam's phone")
    phone.remember(gctx.conversation, phone.Share("answer", "Before", "made before the read"))
    await cal(toolset, gctx, calendar="work")
    assert gctx.conversation.recent["answer"].private_to == "alex"
    phone.remember(gctx.conversation, phone.Share("list", "After", "made after the read"))
    assert gctx.conversation.recent["list"].private_to == "alex"
    r = await send(toolset, gctx, person="sam", what="list")
    assert r["error"] == "private" and not notes(services)


async def test_an_anyone_calendar_answer_stays_in_the_history(toolset, gctx):
    exchange(gctx, "what's on the family calendar tomorrow")              # nobody recognised: Family only
    r = await cal(toolset, gctx, calendar="family")
    assert r["count"] and "read_for" not in r
    kept = answered(gctx, "Grandma is visiting.")
    assert kept[-1]["text"] == "Grandma is visiting."
    exchange(gctx, "what's the capital of australia")                     # a later exchange isn't marked either
    assert answered(gctx, "Canberra.", tool="web_search")[-1]["text"] == "Canberra."


async def test_only_the_gated_exchange_is_withheld(toolset, gctx):
    gctx.device.speaker = "alex"
    exchange(gctx, "what's on my work calendar tomorrow")
    await cal(toolset, gctx, calendar="work")
    assert "Withheld" in answered(gctx, "Standup at 9.")[-1]["text"]
    exchange(gctx, "and how warm will it be")
    assert answered(gctx, "A high of 12.", tool="get_weather")[-1]["text"] == "A high of 12."


async def test_the_briefing_marks_its_exchange_when_it_read_a_gated_calendar(toolset, gctx, services):
    gctx.device.speaker = "alex"
    exchange(gctx, "give me my briefing")
    await toolset.call("get_briefing", {}, gctx)
    assert gctx.conversation.gated_in == gctx.conversation.turn_index and gctx.conversation.gated_for == "alex"
    gctx.device.speaker = None
    exchange(gctx, "give me my briefing")
    await toolset.call("get_briefing", {}, gctx)                           # nobody: Family only, not marked
    assert gctx.conversation.gated_in == gctx.conversation.turn_index - 1


async def test_a_private_answer_goes_only_to_its_owner_when_they_ask(toolset, gctx, services):
    gctx.device.speaker = "alex"
    exchange(gctx, "what's on my work calendar tomorrow")
    await cal(toolset, gctx, calendar="work")
    answered(gctx, "Standup at 9.")
    assert gctx.conversation.recent["answer"].private_to == "alex"

    exchange(gctx, "send that to my phone")
    gctx.device.speaker = None                                             # an unrecognised voice
    r = await send(toolset, gctx, person="alex")
    assert r["error"] == "private" and "Alex's private calendar" in r["say"] and not notes(services)
    gctx.device.speaker = "sam"                                            # someone else, to their own phone
    r = await send(toolset, gctx)
    assert r["error"] == "private" and not notes(services)
    gctx.device.speaker = "alex"                                           # the owner, to someone else's phone
    r = await send(toolset, gctx, person="sam")
    assert r["error"] == "private" and not notes(services)
    r = await send(toolset, gctx)                                          # the owner, to their own phone
    assert r["ok"] and [n.service for n in notes(services)] == ["mobile_app_alex_phone"]


async def test_an_ordinary_answer_still_goes_to_anyones_phone(toolset, gctx, services):
    exchange(gctx, "what's the capital of australia")
    answered(gctx, "Canberra.", tool="web_search")
    assert gctx.conversation.recent["answer"].private_to is None
    exchange(gctx, "send that to sam's phone")
    assert (await send(toolset, gctx, person="sam"))["ok"]
