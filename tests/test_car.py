# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""send_to_car: the latest route's destination, or a named place, to a car's navigation through the maker's own API
(faked: FakeGarage records the send), which car, each car's dry run, the config, and failures. The Rivian client
itself is tested on recorded fixtures in test_rivian.py."""
import datetime as dt
import logging
from zoneinfo import ZoneInfo

import pytest

from homespeak.voice.cars.fake import FakeGarage
from homespeak.voice.config import ConfigError, Features, parse_cars, parse_phones, parse_travel
from homespeak.voice.tools import phone
from homespeak.voice.travel.fake import FAKE_HOME, FakeTravel

TZ = "America/Los_Angeles"
ONE = {"vehicles": {"rivian": {"provider": "rivian", "say": "the Rivian", "aliases": ["the truck"],
                               "drivers": ["alex"], "dry_run": False}}}
TWO = {"vehicles": {
    "rivian": {"provider": "rivian", "say": "the Rivian", "drivers": ["alex"], "dry_run": False},
    "r2": {"provider": "rivian", "vehicle": "fedcba9876543210", "say": "the R2", "drivers": ["sam"],
           "dry_run": False}}}
PLACES = [{"name": "Maple Middle School", "address": "100 Maple Ave, Faketown", "north_km": 2, "east_km": 1},
          {"name": "Riverside Park", "address": "200 River Rd, Faketown", "north_km": 6, "east_km": -4}]


def car_calls(services):
    return services.cars.calls


def setup(services, clock, cars=ONE, **features):
    clock.t = dt.datetime(2026, 12, 16, 8, 19, tzinfo=ZoneInfo(TZ)).timestamp()
    services.timezone = TZ
    services.ha.exact_home = (FAKE_HOME.lat, FAKE_HOME.lon)
    services.travel = FakeTravel(PLACES, now=clock)
    services.features = Features(cars=parse_cars(cars), travel=parse_travel({"places": {"work": "200 River Rd"}}),
                                 **features)
    services.cars = FakeGarage()


async def route(toolset, ctx, where="Maple Middle School"):
    ctx.conversation.turn_index += 1
    r = (await toolset.call("get_travel_time", {"destination": where}, ctx)).result
    assert "minutes_with_traffic" in r
    ctx.conversation.turn_index += 1


async def send(toolset, ctx, **args):
    return (await toolset.call("send_to_car", args, ctx)).result


async def test_route_then_send_that_to_the_rivian(toolset, ctx, services, clock):
    setup(services, clock)
    await route(toolset, ctx)
    r = await send(toolset, ctx, car="the Rivian")
    assert r["ok"] and r["place"] == "Maple Middle School" and r["car"] == "the Rivian" and "dry_run" not in r
    assert r["address"] == "100 Maple Ave, Faketown"
    (c,) = car_calls(services)
    assert c.service == "rivian.send_location" and c.car == "rivian"
    loc = c.data["location"]
    assert abs(loc["latitude"] - (FAKE_HOME.lat + 2 / 111)) < 1e-4 and loc["longitude"] > FAKE_HOME.lon
    # the coordinates are for the maker only: not in what the model sees
    assert not services.ha.calls                                 # never through Home Assistant (D42)
    assert f"{loc['latitude']:.3f}" not in str(r)


async def test_my_car_is_the_only_car(toolset, ctx, services, clock):
    setup(services, clock)
    await route(toolset, ctx)
    for said in ("", "my car", "the car", "the truck", "rivian", "Alex's car"):
        r = await send(toolset, ctx, car=said)
        assert r["ok"], said
    assert len(car_calls(services)) == 6


async def test_a_named_place_and_a_calendar_location(toolset, ctx, services, clock):
    setup(services, clock)
    r = await send(toolset, ctx, destination="Riverside Park")
    assert r["ok"] and r["place"] == "Riverside Park"
    r = await send(toolset, ctx, destination="work")             # a named place (travel: places:)
    assert r["ok"] and r["place"] == "work" and r["address"] == "200 River Rd, Faketown"
    a, b = car_calls(services)
    assert a.data["location"] == b.data["location"]
    r = await send(toolset, ctx, destination="Nowhere Special")
    assert "error" in r and "Couldn't find" in r["error"] and len(car_calls(services)) == 2


async def test_no_recent_place_asks_where(toolset, ctx, services, clock):
    setup(services, clock)
    r = await send(toolset, ctx)
    assert r["nothing_to_send"] and "Ask where" in r["say"] and not car_calls(services)
    # an answer or a recipe isn't a place
    ctx.conversation.turn_index += 1
    ctx.conversation.user_text = "what's the capital of australia"
    phone.remember_reply(ctx.conversation, [{"role": "assistant", "text": "Canberra."}])
    assert (await send(toolset, ctx))["nothing_to_send"]


async def test_a_stale_route_is_not_sent(toolset, ctx, services, clock, monkeypatch):
    setup(services, clock)
    await route(toolset, ctx)
    ctx.conversation.recent["route"].at -= phone.KEEP_S + 1
    assert (await send(toolset, ctx))["nothing_to_send"] and not car_calls(services)


async def test_which_car_is_asked_with_two(toolset, ctx, services, clock):
    setup(services, clock, cars=TWO)
    await route(toolset, ctx)
    r = await send(toolset, ctx)
    assert r["needs_car"] and r["cars"] == ["the Rivian", "the R2"] and not car_calls(services)
    r = await send(toolset, ctx, car="the Tesla")
    assert "no car set up" in r["error"] and not car_calls(services)
    r = await send(toolset, ctx, car="the R2")
    assert r["ok"] and car_calls(services)[-1].data["vehicle"] == "fedcba9876543210"
    r = await send(toolset, ctx, car="Sam's car")
    assert r["ok"] and r["car"] == "the R2"
    ctx.device.speaker = "alex"                                  # speaker recognition (#14), when it exists
    r = await send(toolset, ctx, car="my car")
    assert r["ok"] and r["car"] == "the Rivian"


async def test_the_devices_car(toolset, ctx, services, clock):
    setup(services, clock, cars={**TWO, "devices": {"voice-left": "r2"}})
    await route(toolset, ctx)
    r = await send(toolset, ctx)
    assert r["ok"] and r["car"] == "the R2"


async def test_dry_run_logs_and_calls_nothing(toolset, ctx, services, clock, caplog):
    setup(services, clock, cars={**ONE, "dry_run": True})          # cars: dry_run: true keeps every car on it
    await route(toolset, ctx)
    with caplog.at_level(logging.INFO, logger="homespeak.voice.tools.car"):
        r = await send(toolset, ctx)
    assert r["ok"] and r["dry_run"] and r["would_call"] == "rivian.send_location" and "test mode" in r["say"]
    assert r["place"] == "Maple Middle School"
    assert not car_calls(services) and not services.ha.calls
    line = caplog.text
    assert "DRY RUN" in line and "'Maple Middle School'" in line and "100 Maple Ave" in line
    assert f"{FAKE_HOME.lat + 2 / 111:.3f}" not in line and str(FAKE_HOME.lat) not in line


async def test_dry_run_is_the_default_per_car(toolset, ctx, services, clock):
    cars = {"dry_run": False, "vehicles": {"rivian": {"provider": "rivian", "say": "the Rivian"},
                                           "r2": {"provider": "rivian", "say": "the R2", "dry_run": False}}}
    parsed = parse_cars(cars)["vehicles"]
    assert parsed["rivian"].dry_run is True and parsed["r2"].dry_run is False
    setup(services, clock, cars=cars)
    await route(toolset, ctx)
    assert (await send(toolset, ctx, car="the Rivian"))["dry_run"] and not car_calls(services)
    r = await send(toolset, ctx, car="the R2")
    assert r["ok"] and "dry_run" not in r and [c.car for c in car_calls(services)] == ["r2"]


@pytest.mark.parametrize("kind, said", [
    ("signed_out", "isn't connected"), ("no_vehicle", "isn't connected"), ("rejected", "didn't accept"),
    ("unreachable", "didn't go through (no answer)"), ("limited", "didn't go through (too many tries"),
])
async def test_a_failed_or_refused_send_says_so(toolset, ctx, services, clock, kind, said):
    setup(services, clock)
    services.cars.errors["rivian"] = kind
    await route(toolset, ctx)
    r = await send(toolset, ctx)
    assert said in r["error"] and "ok" not in r


async def test_home_assistant_down_doesnt_matter(toolset, ctx, services, clock):
    setup(services, clock)
    await route(toolset, ctx)
    services.ha.available = False
    assert (await send(toolset, ctx))["ok"] and len(car_calls(services)) == 1


async def test_not_set_up(toolset, ctx, services):
    r = await send(toolset, ctx)
    assert r["not_set_up"] and not services.ha.calls


async def test_a_route_home_sends_home(toolset, ctx, services, clock):
    setup(services, clock)
    await route(toolset, ctx, "home")
    r = await send(toolset, ctx)
    assert r["ok"] and r["place"] == "home" and "address" not in r
    (c,) = car_calls(services)
    assert c.data["location"] == {"latitude": FAKE_HOME.lat, "longitude": FAKE_HOME.lon}


async def test_a_car_send_is_not_the_next_answer_to_send(toolset, ctx, services, clock):
    setup(services, clock, phones=parse_phones({"people": {"alex": {"notify": "mobile_app_alex"}}}))
    await route(toolset, ctx)
    await send(toolset, ctx)
    phone.remember_reply(ctx.conversation, [{"role": "assistant", "text": "Sent it to the Rivian.",
                                             "tool_calls": [{"id": "1", "name": "send_to_car", "args": {}}]}])
    assert ctx.conversation.recent["route"].kind == "route" and "answer" not in ctx.conversation.recent


@pytest.mark.parametrize("bad, msg", [
    ("nope", "must be a mapping"),
    ({"vehicles": {"x": {"provider": "tesla"}}}, "provider must be one of"),
    ({"vehicles": {"x": {}}}, "provider must be one of"),
    ({"vehicles": {"x": {"provider": "rivian", "vin": "1"}}}, "unknown keys"),
    ({"vehicles": {"x": {"provider": "rivian", "dry_run": "off"}}}, "dry_run"),
    ({"vehicles": {"x": {"provider": "rivian", "vehicle": "v" * 65}}}, "vehicle"),
    ({"dry_run": "no", "vehicles": ONE["vehicles"]}, "dry_run"),
    ({"vehicles": ONE["vehicles"], "devices": {"voice-left": "tesla"}}, "not in cars: vehicles"),
    ({"car": {}}, "unknown keys"),
    ({"vehicles": {"my-rivian": {"provider": "rivian"}, "my_rivian": {"provider": "rivian"}}}, "its own login"),
    ({"vehicles": {"x" * 65: {"provider": "rivian"}}}, "up to 64"),
])
def test_config_errors(bad, msg):
    with pytest.raises(ConfigError, match=msg):
        parse_cars(bad)


def test_config_parses():
    c = parse_cars(TWO)
    assert set(c["vehicles"]) == {"rivian", "r2"} and not c["vehicles"]["rivian"].dry_run
    assert c["vehicles"]["rivian"].drivers == ("alex",) and c["vehicles"]["r2"].vehicle == "fedcba9876543210"
    assert parse_cars({}) == {} and parse_cars(None) == {}
    # an older file with the retired Home Assistant device_id still loads; the device id is dropped
    old = parse_cars({"dry_run": False, "vehicles": {"rivian": {"provider": "rivian", "device_id": "0123456789abcdef"}}})
    assert old["vehicles"]["rivian"].dry_run is True and "device_id" not in repr(old)
    f = Features.parse({"cars": ONE})
    assert f.cars["vehicles"]["rivian"].say == "the Rivian"
    assert f.merged({}).cars is f.cars and f.merged({"cars": {}}).cars == {}


async def test_a_route_from_a_private_calendar_goes_to_a_car_only_when_its_owner_asks(toolset, ctx, services, clock):
    """D44: a route made in an exchange that read a gated calendar is that person's (tools/base.py keep_for_history)."""
    setup(services, clock, phones=parse_phones({"people": {"alex": {"notify": "mobile_app_a", "say": "Alex"}}}))
    await route(toolset, ctx)
    ctx.conversation.recent["route"].private_to = "alex"
    r = await send(toolset, ctx, car="the Rivian")                 # nobody recognised
    assert r["error"] == "private" and "Alex's private calendar" in r["say"] and not car_calls(services)
    ctx.device.speaker = "alex"
    assert (await send(toolset, ctx, car="the Rivian"))["ok"] and len(car_calls(services)) == 1


async def test_a_dry_run_never_reaches_for_a_login_or_the_network(toolset, ctx, services, clock):
    setup(services, clock, cars={"vehicles": {"rivian": {"provider": "rivian", "say": "the Rivian"}}})
    services.cars = None                                          # no garage: a send would build the real one
    await route(toolset, ctx)
    r = await send(toolset, ctx)
    assert r["dry_run"] and services.cars is None
