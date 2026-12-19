# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""get_travel_time (#30) with a fake routing provider, TomTom's answers parsed, the route map, the config, and
"Answer:" kept out of replies. No network: the provider is faked, and its points are made up (travel/fake.py)."""
import asyncio
import datetime as dt
import io
import json
import re
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from homespeak.voice.config import ConfigError, Features, parse_travel
from homespeak.voice.tools import travel as travel_tool
from homespeak.voice.tools.base import UNTRUSTED_TOOLS
from homespeak.voice.travel import TravelError, make_provider
from homespeak.voice.travel.base import Point
from homespeak.voice.travel.fake import FAKE_HOME, FakeTravel
from homespeak.voice.travel.mapimage import MAX_BYTES, fit_zoom, render_route_map
from homespeak.voice.travel.tomtom import TomTom, main_road, parse_route

TZ = "America/Los_Angeles"
PLACES = [{"name": "Maple Middle School", "address": "100 Maple Ave, Faketown", "north_km": 2, "east_km": 1},
          {"name": "Island Ferry Dock", "address": "1 Dock Rd, Faketown", "north_km": 9, "east_km": -6},
          {"name": "Corner Office", "address": "500 Work Way, Faketown", "north_km": -5, "east_km": 3}]


@pytest.fixture
def tctx(ctx, services, clock):
    clock.t = dt.datetime(2026, 12, 16, 8, 19, tzinfo=ZoneInfo(TZ)).timestamp()
    services.timezone = TZ
    services.ha.exact_home = (FAKE_HOME.lat, FAKE_HOME.lon)
    services.travel = FakeTravel(PLACES, no_route={"Island Ferry Dock"}, now=clock)
    services.features = Features(travel=parse_travel({"places": {"work": "500 Work Way, Faketown"}}))
    return ctx


async def call(toolset, ctx, **args):
    return (await toolset.call("get_travel_time", args, ctx)).result


async def test_searched_place_names_what_it_found_and_gives_minutes(toolset, tctx, services):
    r = await call(toolset, tctx, destination="Maple Middle School")
    assert r["place_found"] == "Maple Middle School" and r["address"].startswith("100")
    assert r["from"] == "home" and r["leave"] == "now"
    assert 2 <= r["minutes_with_traffic"] <= 15 and r["traffic_delay_minutes"] == 2
    assert r["usual_minutes_at_this_time"] < r["minutes_with_traffic"]
    assert r["arrive"].endswith("AM") and r["mostly_via"] == "Main Street" and r["distance"].endswith("miles")
    assert "map" not in r                                      # no map screen for this agent
    assert services.travel.searches == ["Maple Middle School"]


async def test_the_result_never_holds_coordinates(toolset, tctx):
    r = await call(toolset, tctx, destination="Maple Middle School")
    text = json.dumps(r)
    assert not re.search(r"\b45\.\d|100\.\d", text)
    assert repr(Point(1.0, 2.0)) == "Point(…)"


async def test_named_place_from_config(toolset, tctx, services):
    r = await call(toolset, tctx, destination="work")
    assert r["place_found"] == "work (Corner Office)"
    await call(toolset, tctx, destination="my work")
    assert services.travel.searches == ["500 Work Way, Faketown"]         # geocoded once, then cached


async def test_calendar_event_location_with_arrive_by(toolset, tctx, services):
    r = await call(toolset, tctx, destination="1 Dock Rd, Faketown", arrive_by="5:00 PM", day="today")
    # the dock has no route in the fake; the corner office does
    assert "no driving route" in r["error"].lower()
    r = await call(toolset, tctx, destination="500 Work Way, Faketown", arrive_by="5:00 PM")
    assert r["arrive"] == "5 PM" and r["leave"] != "now"
    assert services.travel.routes[-1]["arrive"].hour == 17 and services.travel.routes[-1]["depart"] is None


async def test_unknown_place_asks_instead_of_guessing(toolset, tctx):
    r = await call(toolset, tctx, destination="Narnia Castle")
    assert "couldn't find" in r["error"].lower() and "don't guess" in r["error"].lower()


async def test_provider_down_says_so(toolset, tctx, services):
    services.travel.down = True
    r = await call(toolset, tctx, destination="Maple Middle School")
    assert "isn't answering" in r["error"] and "web_search" in r["error"]


async def test_not_set_up_and_no_home(toolset, tctx, services):
    services.ha.exact_home = None
    assert "isn't known" in (await call(toolset, tctx, destination="Maple Middle School"))["error"]
    services.travel = None
    assert "aren't set up" in (await call(toolset, tctx, destination="Maple Middle School"))["error"]


async def test_a_time_in_the_past_is_refused(toolset, tctx):
    r = await call(toolset, tctx, destination="Maple Middle School", depart_at="2026-12-16T07:00:00")
    assert "passed" in r["error"]


async def test_map_goes_to_activating_devices_paired_screen(toolset, tctx, services):
    shown = []

    async def show(screen, jpeg, caption, timeout):
        shown.append((screen, jpeg, caption, timeout))
        return True

    services.show_picture = show
    # tctx's activating device is voice-left, paired with nightstand-left
    r = await call(toolset, tctx, destination="Maple Middle School")
    assert r["map"]
    await asyncio.gather(*list(travel_tool.PENDING))
    (screen, jpeg, caption, timeout), = shown
    assert screen == "nightstand-left" and caption == "Maple Middle School" and timeout == 75
    assert jpeg[:2] == b"\xff\xd8" and len(jpeg) <= MAX_BYTES
    shown.clear()
    # Explicitly suppressing show_map sends nothing
    r = await call(toolset, tctx, destination="Maple Middle School", show_map=False)
    assert "map" not in r and not travel_tool.PENDING and not shown
    # A device without a paired screen (e.g. voice-mac) never pushes to an arbitrary screen
    from homespeak.voice.tools.base import Conversation, DeviceContext, ToolContext
    no_scr = ToolContext(services, DeviceContext("voice-mac", "bedroom", None), Conversation())
    r = await call(toolset, no_scr, destination="Maple Middle School")
    assert "map" not in r and not travel_tool.PENDING and not shown


async def test_display_routing_unifies_paired_combo_and_screenless_devices(cfg, services, toolset, clock):
    """Hub wires one activating-device screen helper shared by route maps, recipes, and text replies."""
    from homespeak.voice.config import DeviceConfig
    from homespeak.voice.devices.hub import Hub
    from homespeak.voice.tools.base import Conversation, DeviceContext, ToolContext
    from homespeak.voice.turnlog.store import TurnLog

    clock.t = dt.datetime(2026, 12, 16, 8, 19, tzinfo=ZoneInfo(TZ)).timestamp()
    services.timezone = TZ
    services.ha.exact_home = (FAKE_HOME.lat, FAKE_HOME.lon)
    services.travel = FakeTravel(PLACES, now=clock)
    cfg.devices["combo"] = DeviceConfig("combo", "kitchen", screen="combo", capabilities=("voice", "display"))
    cfg.devices["voice-mac"] = DeviceConfig("voice-mac", "bedroom", screen=None, capabilities=("voice",))
    shown = []

    async def show(screen, jpeg, caption, timeout):
        shown.append(screen)
        return True

    services.show_picture = show
    hub = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))
    assert hub.display_screen_for("voice-left") == "nightstand-left"
    assert hub.display_screen_for("combo") == "combo"
    assert hub.display_screen_for("voice-mac") == ""
    assert hub.display_screen_for("web") == ""

    recipe_args = {"title": "Toast", "ingredients": ["bread"], "steps": ["Toast it."]}
    # Paired screen device: both route map and recipe route to nightstand-left
    left_ctx = ToolContext(services, DeviceContext("voice-left", "bedroom", "nightstand-left"), Conversation())
    assert (await toolset.call("show_recipe", recipe_args, left_ctx)).result.get("shown") is True
    assert "map" in (await call(toolset, left_ctx, destination="Maple Middle School"))
    # Combo voice+display device: both route map and recipe route to itself ("combo")
    combo_ctx = ToolContext(services, DeviceContext("combo", "kitchen", "combo"), Conversation())
    assert (await toolset.call("show_recipe", recipe_args, combo_ctx)).result.get("shown") is True
    assert "map" in (await call(toolset, combo_ctx, destination="Maple Middle School"))
    # Device with no screen: neither route map nor recipe claims a screen
    mac_ctx = ToolContext(services, DeviceContext("voice-mac", "bedroom", None), Conversation())
    assert (await toolset.call("show_recipe", recipe_args, mac_ctx)).result.get("no_screen") is True
    assert "map" not in (await call(toolset, mac_ctx, destination="Maple Middle School"))
    await asyncio.gather(*list(travel_tool.PENDING))
    assert shown == ["nightstand-left", "combo"]


def test_tool_is_offered_and_its_results_kept_out_of_history(toolset):
    assert "get_travel_time" in toolset.tools and "get_travel_time" in UNTRUSTED_TOOLS


# ---------------------------------------------------------------- TomTom

ROUTE = {"routes": [{"summary": {
    "lengthInMeters": 5120, "travelTimeInSeconds": 540, "trafficDelayInSeconds": 120,
    "departureTime": "2026-12-16T08:19:00-08:00", "arrivalTime": "2026-12-16T08:28:00-08:00",
    "noTrafficTravelTimeInSeconds": 420, "historicTrafficTravelTimeInSeconds": 480,
    "liveTrafficIncidentsTravelTimeInSeconds": 540},
    "legs": [{"points": [{"latitude": 45.0, "longitude": -100.0}, {"latitude": 45.01, "longitude": -100.01},
                         {"latitude": 45.02, "longitude": -100.0}]}],
    "guidance": {"instructions": [
        {"routeOffsetInMeters": 0, "street": "Elm St"},
        {"routeOffsetInMeters": 400, "street": "15th Ave NE"},
        {"routeOffsetInMeters": 3900, "street": "Oak St"},
        {"routeOffsetInMeters": 5120}]}}]}


def test_parse_route():
    r = parse_route(ROUTE)
    assert (r.travel_s, r.distance_m, r.delay_s, r.no_traffic_s, r.typical_s) == (540, 5120, 120, 420, 480)
    assert r.via == "15th Ave NE" and len(r.points) == 3
    assert r.arrive - r.depart == dt.timedelta(minutes=9)
    with pytest.raises(TravelError) as e:
        parse_route({"routes": []})
    assert e.value.kind == "no_route"


def test_main_road_prefers_road_numbers():
    ins = [{"routeOffsetInMeters": 0, "street": "Ramp"}, {"routeOffsetInMeters": 100, "roadNumbers": ["I-5"],
                                                          "street": "Interstate 5"}]
    assert main_road(ins, 9000) == "I-5"
    assert main_road([], 100) == ""


async def tomtom_server(handler):
    app = web.Application()
    app.router.add_route("GET", "/{tail:.*}", handler)
    server = TestServer(app)
    await server.start_server()
    return server


async def test_tomtom_calls_and_errors():
    seen = []

    async def handler(req):
        seen.append((req.path, dict(req.query)))
        if req.path.startswith("/search/"):
            return web.json_response({"results": [{"type": "POI", "poi": {"name": "Maple Middle School"},
                                                   "address": {"freeformAddress": "100 Maple Ave"},
                                                   "position": {"lat": 45.02, "lon": -100.0}, "dist": 2100.5}]})
        if "NOROUTE" in req.query.get("departAt", "") or req.path.endswith("45.500000,-100.000000/json"):
            return web.json_response({"detailedError": {"code": "NO_ROUTE_FOUND", "message": "x"}}, status=400)
        if req.path.startswith("/routing/"):
            return web.json_response(ROUTE)
        if req.path.startswith("/map/"):
            return web.Response(body=b"\x89PNG", content_type="image/png")
        return web.Response(status=403)

    server = await tomtom_server(handler)
    try:
        tt = TomTom("k3y", base=str(server.make_url("")).rstrip("/"))
        [p] = await tt.search("Maple Middle School", Point(45.0, -100.0))
        assert p.name == "Maple Middle School" and p.distance_m == 2100.5
        r = await tt.route(Point(45.0, -100.0), p.point)
        assert r.travel_s == 540
        path, q = seen[-1]
        assert path == "/routing/1/calculateRoute/45.000000,-100.000000:45.020000,-100.000000/json"
        assert q["traffic"] == "true" and q["departAt"] == "now" and q["key"] == "k3y"
        await tt.route(Point(45.0, -100.0), p.point, arrive=dt.datetime(2026, 12, 16, 17, tzinfo=ZoneInfo(TZ)))
        assert seen[-1][1]["arriveAt"] == "2026-12-16T17:00:00-08:00" and "departAt" not in seen[-1][1]
        with pytest.raises(TravelError) as e:
            await tt.route(Point(45.0, -100.0), Point(45.5, -100.0))
        assert e.value.kind == "no_route"
        assert await tt.tile(12, 1, 2) == b"\x89PNG"
        bad = TomTom("k3y", base=str(server.make_url("/nope")).rstrip("/"))
        with pytest.raises(TravelError) as e:
            await bad.search("x", Point(45.0, -100.0))
        assert e.value.kind == "unavailable" and "k3y" not in str(e.value) and "45" not in str(e.value)
    finally:
        await server.close()


def test_make_provider_needs_a_key():
    assert make_provider({"provider": "tomtom"}, env={}) is None
    assert make_provider({"provider": "tomtom"}, env={"TOMTOM_API_KEY": "x"}).name == "tomtom"
    assert make_provider({"provider": "tomtom", "key_env": "MY_KEY"}, env={"MY_KEY": "x"}).name == "tomtom"


def test_parse_travel_config():
    t = parse_travel({"places": {"School": "100 Maple Ave", "Gym": {"address": "1 Main", "say": "the gym"}},
                      "map_timeout_s": 90})
    assert t["provider"] == "tomtom" and t["map_timeout_s"] == 90
    assert t["places"] == {"school": {"address": "100 Maple Ave", "say": "School"},
                           "gym": {"address": "1 Main", "say": "the gym"}}
    assert parse_travel(None)["map_timeout_s"] == 75
    for bad in ({"provider": "nope"}, {"key": "secret"}, {"places": {"x": ""}}, {"map_timeout_s": 5}):
        with pytest.raises(ConfigError):
            parse_travel(bad)


# ---------------------------------------------------------------- the map


async def test_route_map_is_a_small_baseline_jpeg_at_panel_size():
    from PIL import Image
    fake = FakeTravel()
    pts = [Point(45.0, -100.0), Point(45.01, -100.02), Point(45.03, -100.01)]
    jpeg = await render_route_map(pts, "Maple Middle School", "8 min · 3.1 miles via I-5 · arrive 8:31 AM",
                                  fake.tile, attribution=fake.attribution)
    assert jpeg[:2] == b"\xff\xd8" and len(jpeg) <= MAX_BYTES
    with Image.open(io.BytesIO(jpeg)) as img:
        assert img.size == (800, 480) and not img.info.get("progressive")
    assert fake.tiles >= 4

    async def broken(z, x, y):
        raise TravelError("unavailable")

    assert (await render_route_map(pts, "A", "B", broken))[:2] == b"\xff\xd8"     # no tiles: still a map


def test_fit_zoom_keeps_the_route_on_screen():
    short = [Point(45.0, -100.0), Point(45.01, -100.01)]
    long = [Point(45.0, -100.0), Point(46.0, -101.0)]
    assert fit_zoom(short, 800, 404, 256) > fit_zoom(long, 800, 404, 256)


# ---------------------------------------------------------------- "Answer:"


def test_lead_strip():
    from homespeak.voice.brains.base import LeadStrip

    def run(chunks):
        s = LeadStrip()
        return "".join(s.feed(c) for c in chunks) + s.flush()

    assert run(["Answer: about 8 minutes."]) == "about 8 minutes."
    assert run(["Ans", "wer", ":", " about 8."]) == "about 8."
    assert run(["A", " few minutes."]) == "A few minutes."
    assert run(["Answers vary."]) == "Answers vary."
    assert run(["It takes 8 minutes."]) == "It takes 8 minutes."


# ---------------------------------------------------------------- legacy map_screen backwards compatibility


def test_legacy_map_screen_is_ignored_on_load_and_stripped_on_save(tmp_path):
    from homespeak.core.store import clean_agent
    from homespeak.voice.agents import parse_agents
    (tmp_path / "r.md").write_text("Rocky. {rules}")
    a = parse_agents({"agents": {"rocky": {"persona": "r.md", "map_screen": "voice_dev"}}, "agent": "rocky"},
                     lambda p: tmp_path / p, {}, {})
    assert "rocky" in a.agents
    assert clean_agent({"map_screen": " voice_dev ", "human_name": "Jordan"}) == {"human_name": "Jordan"}
    assert clean_agent({"map_screen": ""}) == {}
