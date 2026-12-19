# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""send_to_phone: the latest answer, route, recipe or list to a phone through Home Assistant's notify service (faked:
FakeHA records the call), whose phone it is, the config, and what the hub keeps between conversations."""
import datetime as dt
import time
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import pytest

from homespeak.voice.config import ConfigError, Features, parse_phones, parse_travel
from homespeak.voice.ha.base import HAUnavailable
from homespeak.voice.tools import phone
from homespeak.voice.tools.base import Conversation
from homespeak.voice.travel.base import Point
from homespeak.voice.travel.fake import FAKE_HOME, FakeTravel

TZ = "America/Los_Angeles"
ONE = {"people": {"alex": {"notify": "mobile_app_alex_phone", "platform": "ios"}}}
TWO = {"people": {"alex": {"notify": "notify.mobile_app_alex_phone", "aliases": ["dad"]},
                  "sam": {"notify": "mobile_app_sam_phone", "platform": "android", "say": "Sam"}},
       "devices": {"voice-mac": "alex"}}
PLACES = [{"name": "Maple Middle School", "address": "100 Maple Ave, Faketown", "north_km": 2, "east_km": 1}]


def notes(services):
    return [c for c in services.ha.calls if c.domain == "notify"]


def said(ctx, text, tools=()):
    """An exchange as the hub records it: the user's words, then the reply (remember_reply)."""
    ctx.conversation.turn_index += 1
    ctx.conversation.user_text = text
    return ctx.conversation.turn_index


def reply(ctx, text, tools=()):
    phone.remember_reply(ctx.conversation, [
        {"role": "user", "text": ctx.conversation.user_text},
        {"role": "assistant", "text": text, "tool_calls": [{"id": "1", "name": t, "args": {}} for t in tools]}])


async def send(toolset, ctx, **args):
    return (await toolset.call("send_to_phone", args, ctx)).result


@pytest.fixture
def pctx(ctx, services):
    services.features = Features(phones=parse_phones(ONE))
    return ctx


async def test_sends_the_last_answer(toolset, pctx, services):
    said(pctx, "what's the capital of australia")
    reply(pctx, "Canberra.")
    said(pctx, "send that to my phone")
    r = await send(toolset, pctx)
    assert r["ok"] and r["to"] == "the user's own phone" and "say" in r
    (n,) = notes(services)
    assert n.service == "mobile_app_alex_phone"
    assert n.data["message"] == "Canberra." and n.data["title"] == "What's the capital of australia"
    assert "url" not in n.data["data"]


async def test_the_send_itself_is_not_what_is_sent_next(toolset, pctx, services):
    said(pctx, "what's the capital of australia")
    reply(pctx, "Canberra.")
    said(pctx, "send that to my phone")
    await send(toolset, pctx)
    reply(pctx, "Sent it to your phone.", tools=["send_to_phone"])
    said(pctx, "send it again")
    await send(toolset, pctx)
    assert [n.data["message"] for n in notes(services)] == ["Canberra.", "Canberra."]


async def test_nothing_to_send_says_so(toolset, pctx, services):
    r = await send(toolset, pctx)
    assert r["nothing_to_send"] and "nothing" not in r.get("error", "")
    assert not notes(services)
    said(pctx, "what's 6 plus 9")
    reply(pctx, "15.")
    r = await send(toolset, pctx, what="recipe")                  # asked for a recipe there isn't
    assert r["nothing_to_send"] and "recipe" in r["say"] and not notes(services)


async def test_not_set_up(toolset, ctx, services):
    said(ctx, "hi")
    reply(ctx, "Hello.")
    r = await send(toolset, ctx)
    assert r["not_set_up"] and not notes(services)


async def test_unclear_person_asks_whose_phone(toolset, ctx, services):
    services.features = Features(phones=parse_phones(TWO))
    said(ctx, "what's the capital of australia")
    reply(ctx, "Canberra.")
    r = await send(toolset, ctx, person="my")
    assert r["needs_person"] and r["people"] == ["alex", "Sam"] and "whose" in r["say"].lower()
    assert not notes(services)
    r = await send(toolset, ctx, person="Sam's phone")
    assert r["ok"] and r["to"] == "Sam's phone"
    assert notes(services)[0].service == "mobile_app_sam_phone"
    r = await send(toolset, ctx, person="Bob")
    assert "no phone set up for 'Bob'" in r["error"]


def test_whose_order_named_speaker_device_only():
    two = parse_phones(TWO)
    assert phone.whose(two, "voice-left", None, "Dad's phone") == ("alex", "named")
    assert phone.whose(two, "voice-left", None, "sam’s") == ("sam", "named")
    assert phone.whose(two, "voice-left", "sam", "my phone") == ("sam", "speaker")       # speaker ID (#14)
    assert phone.whose(two, "voice-mac", None, "") == ("alex", "device")
    assert phone.whose(two, "voice-left", None, "me") == (None, "ask")
    assert phone.whose(parse_phones(ONE), "voice-left", None, "") == ("alex", "only")
    assert phone.whose(two, "voice-left", None, "grandma") == (None, "unknown")


async def test_sends_a_route_that_opens_in_maps(toolset, ctx, services, clock):
    clock.t = dt.datetime(2026, 12, 16, 8, 19, tzinfo=ZoneInfo(TZ)).timestamp()
    services.timezone = TZ
    services.ha.exact_home = (FAKE_HOME.lat, FAKE_HOME.lon)
    services.travel = FakeTravel(PLACES, now=clock)
    services.features = Features(phones=parse_phones(TWO), travel=parse_travel({}))
    said(ctx, "how long to maple middle school")
    r = (await toolset.call("get_travel_time", {"destination": "Maple Middle School"}, ctx)).result
    assert "minutes_with_traffic" in r
    reply(ctx, "About 8 minutes.", tools=["get_travel_time"])     # the reply doesn't replace the route
    said(ctx, "send that to my phone")
    r = await send(toolset, ctx, person="alex")
    assert r["ok"] and r["opens_in"] == "Maps"
    r = await send(toolset, ctx, person="sam", what="answer")      # "that" is the route, whatever the model calls it
    ios, android = notes(services)
    assert ios.data["title"] == "Route to Maple Middle School"
    assert "min" in ios.data["message"] and "100 Maple Ave" in ios.data["message"]
    url = ios.data["data"]["url"]
    assert url.startswith("https://maps.apple.com/?") and "dirflg=d" in url
    assert unquote(url.split("daddr=")[1].split("&")[0]) == "100 Maple Ave, Faketown"
    assert android.data["data"]["clickAction"].startswith("https://www.google.com/maps/dir/?api=1&destination=100")
    # the home's location is never in a notification: from home the phone's own location is the start
    for n in (ios, android):
        assert "saddr" not in n.data["data"]["url"] and "origin=" not in n.data["data"]["url"]
        assert f"{FAKE_HOME.lat:.3f}" not in str(n.data)


def test_a_route_home_never_holds_the_location():
    apple, google = phone.maps_links("Home", "", None)
    assert "daddr=Home" in apple and "destination=Home" in google
    apple, _ = phone.maps_links("", "", Point(1.5, 2.5))
    assert "1.50000%2C2.50000" in apple


async def test_sends_the_recipe_split_when_long(toolset, ctx, services):
    services.features = Features(phones=parse_phones(ONE))
    ctx.device.screen = None                         # no screen: the recipe is still kept to send
    said(ctx, "how do I make stew")
    steps = [f"Step number {i}: " + "stir the pot slowly and keep tasting it " * 4 for i in range(1, 16)]
    await toolset.call("show_recipe", {"title": "Stew", "ingredients": ["beef", "carrots"], "steps": steps}, ctx)
    reply(ctx, "Here's a stew.", tools=["show_recipe"])
    said(ctx, "something else")
    reply(ctx, "Okay.")                              # a later answer: "send me the recipe" still finds it
    r = await send(toolset, ctx, what="recipe")
    assert r["ok"] and r["notifications"] == len(notes(services)) > 1
    ns = notes(services)
    assert ns[0].data["title"] == f"Stew (1/{len(ns)})" and "Ingredients\n• beef" in ns[0].data["message"]
    assert all(len(n.data["message"]) <= phone.MAX_BODY for n in ns) and len(ns) <= phone.MAX_PARTS
    assert ns[-1].data["message"].endswith("…")       # too long for three: cut


async def test_sends_the_shopping_list(toolset, ctx, services):
    services.features = Features(phones=parse_phones(ONE), shopping_list="todo.shopping")
    services.ha.set_state("todo.shopping", {"state": "2"})
    services.ha.todos["todo.shopping"] = [{"summary": "eggs", "uid": "1", "status": "needs_action"},
                                         {"summary": "milk", "uid": "2", "status": "needs_action"}]
    said(ctx, "what's on the list")
    await toolset.call("read_shopping_list", {}, ctx)
    r = await send(toolset, ctx, what="list")
    (n,) = notes(services)
    assert r["ok"] and n.data["title"] == "Shopping list" and n.data["message"] == "• eggs\n• milk"


async def test_home_assistant_down(toolset, pctx, services):
    said(pctx, "q")
    reply(pctx, "A.")
    services.ha.available = False
    r = await send(toolset, pctx)
    assert "isn't answering" in r["error"]


async def test_notify_error_is_said_not_raised(toolset, pctx, services):
    said(pctx, "q")
    reply(pctx, "A.")

    async def boom(*a, **k):
        raise RuntimeError("service not found")
    services.ha.call_service = boom
    r = await send(toolset, pctx)
    assert "couldn't be sent" in r["error"]


def test_split_body():
    assert phone.split_body("short") == ["short"]
    parts = phone.split_body("\n".join(f"line {i} " + "x" * 50 for i in range(40)), limit=200, parts=3)
    assert len(parts) == 3 and all(len(p) <= 200 for p in parts) and parts[-1].endswith("…")
    one_long = phone.split_body("word " * 100, limit=120, parts=10)
    assert all(len(p) <= 120 for p in one_long) and " ".join(one_long).split() == ["word"] * 100


def test_carry_over_keeps_recent_only():
    old, new = Conversation(), Conversation()
    phone.remember(old, phone.Share("answer", "Q", "A"))
    phone.remember(old, phone.Share("list", "Shopping list", "• eggs"))
    old.recent["list"].at = time.monotonic() - phone.KEEP_S - 1
    phone.carry_over(old, new)
    assert list(new.recent) == ["answer"]


def test_config():
    p = parse_phones(TWO)
    assert p["people"]["alex"] == {"notify": "mobile_app_alex_phone", "platform": "ios", "say": "alex",
                                   "role": "adult", "aliases": ["dad"]}
    assert parse_phones(None) == {} and parse_phones({"people": {"x": "mobile_app_x"}})["people"]["x"]["notify"]
    for bad in ({"people": {"a": {"notify": "bad service!"}}}, {"people": {"a": {"notify": "m", "platform": "nokia"}}},
                {"people": {"a": "m"}, "devices": {"d": "b"}}, {"phone": {}}, {"people": {"a": {"service": "m"}}}):
        with pytest.raises(ConfigError):
            parse_phones(bad)
    f = Features.parse({"phones": ONE})
    assert f.phones["people"]["alex"]["notify"] == "mobile_app_alex_phone"
    assert f.merged({}).phones == f.phones and Features().merged({"phones": TWO}).phones["devices"] == {"voice-mac": "alex"}


async def test_hub_keeps_what_to_send_across_conversations(cfg, services, toolset):
    from homespeak.voice.devices.hub import DeviceConversation, Hub
    hub = Hub.__new__(Hub)
    hub.convs = {}
    dc = hub._conversation("voice-left")
    phone.remember(dc.conv, phone.Share("answer", "Q", "A"))
    dc.last = time.monotonic() - 1000                     # the conversation went quiet: a new one starts
    dc2 = hub._conversation("voice-left")
    assert dc2 is not dc and isinstance(dc2, DeviceConversation) and dc2.conv.recent["answer"].text == "A"
