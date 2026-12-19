# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""get_travel_time (#30): how long a drive takes with live traffic, from a routing provider (travel/, TomTom first),
and a route map on the activating device's paired screen.

The origin is home unless the user names another place. The home's exact location comes from Home Assistant and
stays in this module: the model, the turn log and the logs see the place found (name and address), the minutes and
times, never coordinates. Named places (`travel: places:` in voice.yaml) answer the regulars exactly; anything else
is searched near home, and the answer names what was found, so a wrong match is obvious. A calendar event's location
works the same way: the model passes it as the destination with arrive_by set to the event's start.

When the provider is missing or down the tool says so and the model must not guess (the prompt's travel rule):
a web search once turned "how long to the school?" into a guess from the wrong town (2026-12-16)."""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
from typing import Any
from zoneinfo import ZoneInfo

from ..cars.base import Destination
from ..timers.clock import next_occurrence, on_day, parse_clock, say_clock
from ..travel.base import Place, Point, Route, TravelError
from .base import Tool, ToolContext
from .phone import maps_links, remember_route

log = logging.getLogger(__name__)

NEARBY_M = 150_000           # a search result further than this from home is not what was meant
HOME_WORDS = {"", "home", "the house", "house", "here", "my house", "our house"}
PENDING: set[asyncio.Task] = set()    # route maps being drawn and sent (tests wait on these)

NOT_SET_UP = ("Travel times aren't set up here (no routing provider). Say you can't look up drive times yet. "
              "Don't guess a time and don't use web_search for it.")
NO_HOME = ("Home's location isn't known right now, so there's no starting point. Say so. Don't guess a time and "
           "don't use web_search for it.")
DOWN = ("The traffic service isn't answering right now. Say you can't get the drive time at the moment. Don't guess "
        "a time and don't use web_search for it.")
SAY = ("Answer in one or two short sentences: the minutes with traffic and when they'd arrive, naming the place found "
       "the way a person would (so a wrong match is obvious). Say nothing about traffic unless they asked about it "
       "(then say how many minutes it adds) or traffic_delay_minutes is 5 or more; mention the map only if one was shown. No coordinates.")


def _norm(s: str) -> str:
    s = re.sub(r"\s+", " ", (s or "").strip().lower())
    for p in ("the ", "my ", "our "):
        if s.startswith(p):
            s = s[len(p):]
    return s


def parse_time(text: Any, day: Any, now: float, tz: str) -> dt.datetime | None:
    """'now' or nothing: None. An ISO date-time (local if it has no offset), or a clock time ('5:30 PM', 'noon')
    on `day` (today, tomorrow, a weekday, YYYY-MM-DD) or else its next occurrence. Raises ValueError."""
    t = str(text or "").strip()
    if not t or t.lower() in ("now", "right now", "leaving now"):
        return None
    z = ZoneInfo(tz)
    try:
        d = dt.datetime.fromisoformat(t)
        d = d if d.tzinfo else d.replace(tzinfo=z)
    except ValueError:
        c = parse_clock(t)
        ts, _ = on_day(c, str(day), now, tz) if str(day or "").strip() else next_occurrence(c, now, tz)
        d = dt.datetime.fromtimestamp(ts, z)
    if d.timestamp() < now - 120:
        raise ValueError("that time has already passed")
    return d


async def _geocode(svc: Any, address: str, home: Point) -> Place | None:
    cache = svc.travel_cache
    if address in cache:
        return cache[address]
    found = await svc.travel.search(address, home, limit=1)
    place = found[0] if found else None
    if place is not None:
        cache[address] = place
    return place


async def resolve(svc: Any, text: str, home: Point) -> tuple[Place, str]:
    """(the place, how to say it). Raises TravelError not_found."""
    key = _norm(text)
    if key in HOME_WORDS:
        return Place("home", "", home), "home"
    places = (svc.features.travel or {}).get("places") or {}
    named = places.get(key) or next((v for k, v in places.items() if _norm(v.get("say", "")) == key), None)
    if named:
        place = await _geocode(svc, named["address"], home)
        if place is None:
            raise TravelError("not_found", named["say"])
        return place, named["say"]
    found = await svc.travel.search(text, home, limit=5)
    near = [p for p in found if p.distance_m is None or p.distance_m <= NEARBY_M]
    if not near:
        raise TravelError("not_found", text)
    return near[0], near[0].name


def _minutes(s: int | None) -> int | None:
    return None if s is None else max(1, round(s / 60))


def _distance(m: int, metric: bool) -> str:
    if metric:
        return f"{m / 1000:.1f} km"
    mi = m / 1609.344
    return f"{mi:.1f} miles" if mi < 10 else f"{round(mi)} miles"


def summary_line(route: Route, tz: ZoneInfo, metric: bool) -> str:
    """The map's second line: '8 min (+2 traffic) · 3.1 miles via I-5 · arrive 8:31 AM'."""
    mins = _minutes(route.travel_s)
    parts = [f"{mins} min" + (f" (+{_minutes(route.delay_s)} traffic)" if route.delay_s and route.delay_s >= 90
                              else "")]
    parts.append(_distance(route.distance_m, metric) + (f" via {route.via}" if route.via else ""))
    a = route.arrive.astimezone(tz)
    parts.append(f"arrive {say_clock(a.hour, a.minute)}")
    return " · ".join(parts)


async def _show_map(svc: Any, screen: str, route: Route, title: str, subtitle: str, timeout: int) -> None:
    from ..travel.mapimage import render_route_map
    prov = svc.travel
    try:
        jpeg = await render_route_map(route.points, title, subtitle, prov.tile, prov.tile_size, prov.attribution)
        ok = await svc.show_picture(screen, jpeg, title, timeout)
        log.info("travel: route map (%d bytes) %s %s", len(jpeg), "shown on" if ok else "not shown on", screen)
    except Exception as e:  # noqa: BLE001 - the spoken answer stands without the map
        log.warning("travel: route map for %s failed: %s", screen, type(e).__name__)


async def get_travel_time(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    svc = ctx.services
    if svc.travel is None:
        return {"error": NOT_SET_UP}
    dest_text = str(args.get("destination") or "").strip()
    if not dest_text:
        return {"error": "Which place? Ask where they want to go."}
    raw = svc.ha.home_point() if hasattr(svc.ha, "home_point") else None
    if not raw:
        return {"error": NO_HOME}
    home = Point(*raw)
    tz = ZoneInfo(svc.timezone)
    now = svc.now()
    try:
        depart = parse_time(args.get("depart_at"), args.get("day"), now, svc.timezone)
        arrive = parse_time(args.get("arrive_by"), args.get("day"), now, svc.timezone)
    except ValueError as e:
        return {"error": f"That time doesn't work ({e}). Ask when they're leaving."}
    if depart is not None and arrive is not None:
        depart = None              # "leave at 5 to arrive by 6": the arrival is what matters
    try:
        dest, dest_say = await resolve(svc, dest_text, home)
        origin, origin_say = await resolve(svc, str(args.get("origin") or ""), home)
        route = await svc.travel.route(origin.point, dest.point, depart, arrive)
    except TravelError as e:
        log.info("travel: %s", e.kind)
        if e.kind == "not_found":
            return {"error": f"Couldn't find {e.detail!r} near home. Ask for the town or the street address. "
                             "Don't guess a time."}
        if e.kind == "no_route":
            return {"error": f"There's no driving route to {dest_text} from {'home' if not args.get('origin') else args.get('origin')}. "
                             "Say so; don't guess a time."}
        if e.kind == "not_configured":
            return {"error": NOT_SET_UP}
        return {"error": DOWN}
    metric = str(getattr(svc.ha, "unit_system", "") or "") == "°C"
    leave = route.depart.astimezone(tz)
    get_there = route.arrive.astimezone(tz)
    out: dict[str, Any] = {"place_found": dest_say if dest_say == dest.name else f"{dest_say} ({dest.name})",
                           "address": dest.address, "from": origin_say,
                           "minutes_with_traffic": _minutes(route.travel_s)}
    if route.typical_s is not None:
        out["usual_minutes_at_this_time"] = _minutes(route.typical_s)
    if route.delay_s:
        out["traffic_delay_minutes"] = _minutes(route.delay_s)
    out["distance"] = _distance(route.distance_m, metric)
    if route.via:
        out["mostly_via"] = route.via
    out["leave"] = "now" if depart is None and arrive is None else say_clock(leave.hour, leave.minute)
    out["arrive"] = say_clock(get_there.hour, get_there.minute)
    screen = svc.display_screen(ctx.device) if args.get("show_map", True) is not False else ""
    if screen and svc.show_picture is not None and len(route.points) >= 2:
        timeout = int((svc.features.travel or {}).get("map_timeout_s") or 75)
        title = dest_say if dest_say != "home" else "Home"
        task = asyncio.create_task(_show_map(svc, screen, route, title, summary_line(route, tz, metric), timeout))
        PENDING.add(task)
        task.add_done_callback(PENDING.discard)
        out["map"] = "the route is going up on the screen"
    # a link that opens the route in Maps; home is "Home" there (the phone's own idea of it), never a location
    at_home = dest_say == "home"
    apple, google = maps_links("Home" if at_home else dest.name, "" if at_home else dest.address,
                               None if at_home else dest.point, origin.address if origin_say != "home" else "")
    title = "Home" if at_home else dest_say
    # where "send that to the car" sends it (tools/car.py): the place found, kept on the server
    remember_route(ctx.conversation, title, dest.address, summary_line(route, tz, metric), apple, google,
                   Destination("home" if at_home else dest_say, "" if at_home else dest.address, dest.point))
    out["say"] = SAY
    log.info("travel: %d min with traffic%s", out["minutes_with_traffic"], ", map" if "map" in out else "")
    return out


def tools() -> list[Tool]:
    return [Tool(
        "get_travel_time",
        "How long a drive takes right now (or leaving or arriving at a time) with live traffic, from home unless "
        "another starting place is named; when to leave to arrive on time. Use it for every drive time, commute, "
        "'how long to get to...', 'when should I leave for...' and traffic question; never web_search. "
        "destination: what the user said ('Maple Middle School', 'work', 'the airport', an address) or a "
        "calendar event's location. depart_at / arrive_by: 'now', a clock time ('5:30 PM') or an ISO date-time; "
        "day: today, tomorrow, a weekday or YYYY-MM-DD. For an event, pass its location and arrive_by its start.",
        {"type": "object",
         "properties": {
             "destination": {"type": "string"},
             "origin": {"type": "string", "description": "only when the user names a starting place other than home"},
             "depart_at": {"type": "string"},
             "arrive_by": {"type": "string"},
             "day": {"type": "string"},
             "show_map": {"type": "boolean", "description": "default true: show the route on the screen"}},
         "required": ["destination"], "additionalProperties": False},
        get_travel_time)]
