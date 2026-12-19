# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""send_to_car: the latest route's destination, or a named place, to a car's navigation through Home Assistant
(rivian.send_location, faked: FakeHA records the call), which car, the dry run, the config, and failures."""
import datetime as dt
import logging
from zoneinfo import ZoneInfo

import pytest

from homespeak.voice.cars.base import Destination
from homespeak.voice.cars.rivian import Rivian
from homespeak.voice.config import ConfigError, Features, parse_cars, parse_phones, parse_travel
from homespeak.voice.tools import car as car_tool
from homespeak.voice.tools import phone
from homespeak.voice.travel.base import Point
from homespeak.voice.travel.fake import FAKE_HOME, FakeTravel

TZ = "America/Los_Angeles"
DEV = "0123456789abcdef0123456789abcdef"
ONE = {"dry_run": False, "vehicles": {"rivian": {"provider": "rivian", "device_id": DEV, "say": "the Rivian",
                                                 "aliases": ["the truck"], "drivers": ["alex"]}}}
TWO = {"dry_run": False, "vehicles": {
    "rivian": {"provider": "rivian", "device_id": DEV, "say": "the Rivian", "drivers": ["alex"]},
    "r2": {"provider": "rivian", "device_id": "fedcba9876543210", "say": "the R2", "drivers": ["sam"]}}}
PLACES = [{"name": "Maple Middle School", "address": "100 Maple Ave, Faketown", "north_km": 2, "east_km": 1},
          {"name": "Riverside Park", "address": "200 River Rd, Faketown", "north_km": 6, "east_km": -4}]


def car_calls(services):
    return [c for c in services.ha.calls if c.domain == "rivian"]


def setup(services, clock, cars=ONE, **features):
    clock.t = dt.datetime(2026, 12, 16, 8, 19, tzinfo=ZoneInfo(TZ)).timestamp()
    services.timezone = TZ
    services.ha.exact_home = (FAKE_HOME.lat, FAKE_HOME.lon)
    services.travel = FakeTravel(PLACES, now=clock)
    services.features = Features(cars=parse_cars(cars), travel=parse_travel({"places": {"work": "200 River Rd"}}),
                                 **features)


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
    assert c.service == "send_location" and c.data["device_id"] == DEV
    loc = c.data["location"]
    assert set(c.data) == {"device_id", "location"}             # always a location: never HA's home by default
    assert abs(loc["latitude"] - (FAKE_HOME.lat + 2 / 111)) < 1e-4 and loc["longitude"] > FAKE_HOME.lon
    # the coordinates are for Home Assistant only: not in what the model sees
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
    assert r["ok"] and car_calls(services)[-1].data["device_id"] == "fedcba9876543210"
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
    setup(services, clock, cars={**ONE, "dry_run": True})
    await route(toolset, ctx)
    with caplog.at_level(logging.INFO, logger="homespeak.voice.tools.car"):
        r = await send(toolset, ctx)
    assert r["ok"] and r["dry_run"] and r["would_call"] == "rivian.send_location" and "test mode" in r["say"]
    assert r["place"] == "Maple Middle School"
    assert not car_calls(services) and not services.ha.calls
    line = caplog.text
    assert "DRY RUN" in line and "'Maple Middle School'" in line and "100 Maple Ave" in line
    assert f"{FAKE_HOME.lat + 2 / 111:.3f}" not in line and str(FAKE_HOME.lat) not in line


async def test_dry_run_is_the_default(toolset, ctx, services, clock):
    cars = {"vehicles": ONE["vehicles"]}
    assert parse_cars(cars)["dry_run"] is True
    setup(services, clock, cars=cars)
    await route(toolset, ctx)
    assert (await send(toolset, ctx))["dry_run"] and not car_calls(services)


async def test_integration_missing_says_so(toolset, ctx, services, clock):
    setup(services, clock)
    services.ha.service_errors["rivian.send_location"] = "service_not_found"
    await route(toolset, ctx)
    r = await send(toolset, ctx)
    assert "isn't there" in r["error"] and "Rivian (Unofficial)" in r["error"] and "ok" not in r


async def test_a_failed_or_refused_call_says_so(toolset, ctx, services, clock):
    setup(services, clock)
    await route(toolset, ctx)
    services.ha.service_errors["rivian.send_location"] = "home_assistant_error"
    r = await send(toolset, ctx)
    assert "didn't go through" in r["error"] and "ok" not in r


async def test_ha_down(toolset, ctx, services, clock):
    setup(services, clock)
    await route(toolset, ctx)
    services.ha.available = False
    r = await send(toolset, ctx)
    assert r["error"] == car_tool.NO_HA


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


def test_rivian_action():
    from homespeak.voice.cars.base import Car
    car = Car("r", "rivian", DEV, "the Rivian")
    assert Rivian().action(car, Destination("X", "", Point(1.23456789, -2.5))) == (
        "rivian", "send_location", {"device_id": DEV, "location": {"latitude": 1.234568, "longitude": -2.5}})
    assert Rivian().rejected("home_assistant_error", "location_rejected")
    assert not Rivian().rejected("home_assistant_error", "location_failed")


@pytest.mark.parametrize("bad, msg", [
    ("nope", "must be a mapping"),
    ({"vehicles": {"x": {"provider": "tesla", "device_id": DEV}}}, "provider must be one of"),
    ({"vehicles": {"x": {"provider": "rivian"}}}, "device_id"),
    ({"vehicles": {"x": {"provider": "rivian", "device_id": "has spaces in it"}}}, "device_id"),
    ({"vehicles": {"x": {"provider": "rivian", "device_id": DEV, "vin": "1"}}}, "unknown keys"),
    ({"dry_run": "no", "vehicles": ONE["vehicles"]}, "dry_run"),
    ({"vehicles": ONE["vehicles"], "devices": {"voice-left": "tesla"}}, "not in cars: vehicles"),
    ({"car": {}}, "unknown keys"),
])
def test_config_errors(bad, msg):
    with pytest.raises(ConfigError, match=msg):
        parse_cars(bad)


def test_config_parses():
    c = parse_cars(TWO)
    assert c["dry_run"] is False and set(c["vehicles"]) == {"rivian", "r2"}
    assert c["vehicles"]["rivian"].drivers == ("alex",)
    assert parse_cars({}) == {} and parse_cars(None) == {}
    f = Features.parse({"cars": ONE})
    assert f.cars["vehicles"]["rivian"].device_id == DEV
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
