# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""send_to_car: "send that to the Rivian" sends a destination to a car's navigation through the car maker's own
API, directly (D49: cars/rivian.py), with the car's own sealed login (cars/login.py). Never through Home Assistant
(D42).

What is sent: the destination of the latest route (get_travel_time keeps the place it found, with its coordinates,
in Conversation.recent; tools/phone.py), or a place the user names, found the same way get_travel_time finds one
(a named place from `travel: places:`, else a search near home; a calendar event's location works the same). The
model never gives coordinates or an address to send: the server resolves the place, and the reply names it, so a
wrong match is obvious. Coordinates go to the maker only, never to the model, a log line or the turn log.

Which car: one the user named ("the Rivian", an alias), else the only car, else the car of who is talking
(speaker recognition, nightstand-voice #14: speakers.speaker_of(), when the match is clear), else the device's car (`cars:
devices:`). Otherwise it asks which car.

Each car's `dry_run:` (on unless set to false for that car; `cars: dry_run: true` keeps every car on it) logs what
it would send instead of sending: nothing reaches a car, and no login is needed.

Not refused after a web search or a calendar read in the same exchange (unlike the house-changing tools): it
changes nothing in the house, a destination is only a place near home that the server found and the reply names,
and "send the soccer game to the car" has to read the calendar first."""
from __future__ import annotations

import logging
import re
import time
from typing import Any

from ..cars.base import LIMITED, NO_VEHICLE, REJECTED, SIGNED_OUT, Car, CarError, Destination
from ..cars.providers import PROVIDERS
from ..speakers.recognizer import speaker_of
from ..travel.base import Point, TravelError
from .base import Tool, ToolContext
from .phone import KEEP_S, private_refusal
from .travel import resolve

log = logging.getLogger(__name__)

SELF_WORDS = {"", "car", "my car", "the car", "our car", "vehicle", "my vehicle", "the vehicle", "it", "my", "me",
              "nav", "navigation", "the navigation", "my navigation", "car's navigation", "the car's navigation"}

NOT_SET_UP = ("Sending to a car isn't set up here (no cars in the config). Say so in a short sentence; don't offer "
              "anything else.")
NO_PLACE = ("There's no recent route or place to send. Ask where they want to go, in a few words; then call "
            "send_to_car with destination.")
NO_TRAVEL = ("Places can't be looked up here (travel times aren't set up), so there's nothing to send the car. Say "
             "so briefly.")
SENT = ("Sent. Say in a few words that it's on the car's navigation, naming the place, e.g. 'Sent Maple Middle "
        "School to the Rivian.' Nothing else.")
DRY_RUN = ("Car sending is in test mode (a dry run): nothing went to the car. Say that in one short sentence, naming "
           "the place it would have sent, e.g. 'Test mode, so I didn't send Maple Middle School to the Rivian.'")
WHICH = "Ask which car, naming the cars listed, in one short question. Then call send_to_car again with car."


def _norm(s: str) -> str:
    s = re.sub(r"[’`]", "'", (s or "").strip().lower())
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"'s (car|vehicle)$", "'s", s)
    return s


def _bare(s: str) -> str:
    for p in ("the ", "my ", "our "):
        if s.startswith(p):
            s = s[len(p):]
    return s


def which_car(cars: dict[str, Any], device: str, speaker: str | None, said: str) -> tuple[Car | None, str]:
    """(the car, how it was decided) or (None, "ask") / (None, "unknown"). The order: a car they named (or whose car:
    "Sam's car"), the only car, who is talking (speaker recognition, #14), the device's car."""
    vehicles: dict[str, Car] = cars.get("vehicles") or {}
    s = _norm(said)
    if s not in SELF_WORDS:
        b = _bare(s)
        for car in vehicles.values():
            names = {car.key, _bare(car.say.lower()), *(_bare(a) for a in car.aliases)}
            if s in names or b in names:
                return car, "named"
        makes = [c for c in vehicles.values() if b == c.provider or b == PROVIDERS[c.provider].label.lower()]
        if len(makes) == 1:
            return makes[0], "named"
        if s.endswith("'s"):                                   # "Sam's car": the car Sam drives, if only one
            owned = [c for c in vehicles.values() if s[:-2] in c.drivers]
            if len(owned) == 1:
                return owned[0], "named"
        return None, "unknown"
    if len(vehicles) == 1:
        return next(iter(vehicles.values())), "only"
    if speaker:
        theirs = [c for c in vehicles.values() if speaker in c.drivers]
        if len(theirs) == 1:
            return theirs[0], "speaker"
    key = (cars.get("devices") or {}).get(device)
    if key in vehicles:
        return vehicles[key], "device"
    return None, "ask"


def _recent_place(ctx: ToolContext) -> Destination | None:
    share = ctx.conversation.recent.get("route")
    if share is None or share.place is None or time.monotonic() - share.at > KEEP_S:
        return None
    return share.place


async def _named_place(svc: Any, text: str) -> Destination | dict[str, Any]:
    if svc.travel is None:
        return {"error": NO_TRAVEL}
    raw = svc.ha.home_point() if hasattr(svc.ha, "home_point") else None
    if not raw:
        return {"error": "Home's location isn't known right now, so the place can't be looked up. Say so."}
    try:
        place, say = await resolve(svc, text, Point(*raw))
    except TravelError as e:
        if e.kind == "not_found":
            return {"error": f"Couldn't find {e.detail!r} near home. Ask for the town or the street address. "
                             "Nothing was sent."}
        return {"error": "Places can't be looked up right now, so nothing was sent. Say so briefly."}
    return Destination(say, place.address, place.point)


async def send_to_car(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    svc = ctx.services
    cars = svc.features.cars or {}
    vehicles: dict[str, Car] = cars.get("vehicles") or {}
    if not vehicles:
        return {"not_set_up": True, "say": NOT_SET_UP}
    car, how = which_car(cars, ctx.device.name, await speaker_of(ctx.device), str(args.get("car") or ""))
    if car is None:
        names = [c.say for c in vehicles.values()]
        if how == "unknown":
            return {"error": f"There's no car set up called {args.get('car')!r}. The cars are: {', '.join(names)}. "
                             "Ask which of them."}
        return {"needs_car": True, "cars": names, "say": WHICH}
    text = str(args.get("destination") or "").strip()
    if text:
        found = await _named_place(svc, text)
        if isinstance(found, dict):
            return found
        dest = found
    else:
        dest = _recent_place(ctx)
        if dest is None:
            return {"nothing_to_send": True, "say": NO_PLACE}
        share = ctx.conversation.recent.get("route")
        refused = share is not None and await private_refusal(share, ctx, None,
                                                               (svc.features.phones or {}).get("people") or {})
        if refused:
            return refused
    where = "home" if dest.name == "home" else dest.name
    out: dict[str, Any] = {"place": where, "car": car.say}
    if dest.address:
        out["address"] = dest.address
    op = f"{car.provider}.send_location"
    if car.dry_run:
        # what it would send, without the coordinates (they never go in a log line)
        log.info("car: DRY RUN, not sending %r (%s) to %s (%s, %s)", where, dest.address or "-", car.key, op, how)
        return {**out, "ok": True, "dry_run": True, "would_call": op, "say": DRY_RUN}
    garage = _garage(svc)
    try:
        await garage.send(car, dest)
    except CarError as e:
        log.warning("car: %s for %s failed: %s", op, car.key, e)
        return {"error": _failed(e.kind, car)}
    log.info("car: sent %r to %s (%s, %s)", where, car.key, op, how)
    return {**out, "ok": True, "say": SENT}


def _garage(svc: Any) -> Any:
    """The services' garage (a FakeGarage in the evals), else the data directory's, made once."""
    if getattr(svc, "cars", None) is None:
        from ...paths import data_dir
        from ..cars.garage import Garage
        svc.cars = Garage.from_data_dir(data_dir())
    return svc.cars


def _failed(kind: str, car: Car) -> str:
    if kind in (SIGNED_OUT, NO_VEHICLE):
        return (f"{car.say} isn't connected (its {PROVIDERS[car.provider].label} sign-in is missing or ran out), so "
                f"nothing was sent. Say in one short sentence that sending to {car.say} isn't connected right now.")
    if kind == REJECTED:
        return f"{car.say} didn't accept the destination. Say so in one short sentence."
    why = "too many tries for now" if kind == LIMITED else "no answer"
    return f"Sending to {car.say} didn't go through ({why}). Say you couldn't send it to the car right now."


def tools() -> list[Tool]:
    return [Tool(
        "send_to_car",
        "Send a destination to a car's navigation ('send that to the Rivian', 'send it to my car', 'put the soccer "
        "game in the car'). Leave out destination to send the place from the latest route (get_travel_time); the "
        "server keeps it, so don't look it up again. destination: only when they name a place, as they said it, "
        "or a calendar event's location. car: only when they name one ('the Rivian'). If it asks which car or "
        "where to, ask that in a few words, then call again.",
        {"type": "object",
         "properties": {
             "destination": {"type": "string", "description": "a place they named, or an event's location"},
             "car": {"type": "string", "description": "only when they name a car ('the Rivian', 'Sam's car')"}},
         "additionalProperties": False},
        send_to_car)]
