# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""TomTom (#30): Routing calculateRoute with traffic, fuzzy Search biased around home, raster map tiles.

https://docs.tomtom.com/routing-api/documentation/tomtom-maps/v1/calculate-route
https://docs.tomtom.com/search-api/documentation/search-service/fuzzy-search
https://docs.tomtom.com/map-display-api/documentation/raster/map-tile

The key goes in the query string, so a URL is never logged or put in an error: failures are a status code or an
exception's type name. TomTom's static map can't draw a route, so the map is drawn here (mapimage.py) on its
tiles."""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import Any
from urllib.parse import quote

import aiohttp

from .base import Place, Point, Route, TravelError

log = logging.getLogger(__name__)

BASE = "https://api.tomtom.com"
TIMEOUT_S = 8


class TomTom:
    name = "tomtom"
    attribution = "© TomTom"
    tile_size = 256

    def __init__(self, key: str, session: aiohttp.ClientSession | None = None, base: str = BASE,
                 language: str = "en-US"):
        if not key:
            raise TravelError("not_configured", "no TomTom key")
        self._key = key
        self._session = session
        self.base = base.rstrip("/")
        self.language = language

    async def _get(self, path: str, params: dict[str, Any], what: str, binary: bool = False) -> Any:
        session = self._session or aiohttp.ClientSession()
        try:
            async with session.get(self.base + path, params={**params, "key": self._key},
                                   timeout=aiohttp.ClientTimeout(total=TIMEOUT_S)) as r:
                if r.status == 200:
                    return await r.read() if binary else await r.json(content_type=None)
                code = ""
                if not binary:
                    try:
                        body = await r.json(content_type=None)
                        code = str(((body or {}).get("detailedError") or {}).get("code") or "")
                    except Exception:  # noqa: BLE001 - the body is only for the error code
                        code = ""
        except asyncio.TimeoutError:
            log.warning("tomtom %s: timed out", what)
            raise TravelError("unavailable", "timed out") from None
        except aiohttp.ClientError as e:
            log.warning("tomtom %s: %s", what, type(e).__name__)
            raise TravelError("unavailable", type(e).__name__) from None
        finally:
            if self._session is None:
                await session.close()
        if code in ("NO_ROUTE_FOUND", "MAP_MATCHING_FAILURE"):
            log.info("tomtom %s: %s", what, code)
            raise TravelError("no_route", code)
        log.warning("tomtom %s: HTTP %s %s", what, r.status, code)
        if r.status in (401, 403):
            raise TravelError("unavailable", "the key was refused")
        if r.status == 429:
            raise TravelError("unavailable", "over the request limit")
        raise TravelError("unavailable", f"HTTP {r.status}")

    async def search(self, query: str, near: Point, limit: int = 5) -> list[Place]:
        d = await self._get(f"/search/2/search/{quote(query, safe='')}.json",
                            {"lat": f"{near.lat:.6f}", "lon": f"{near.lon:.6f}", "limit": str(limit),
                             "language": self.language}, "search")
        out = []
        for r in (d or {}).get("results") or []:
            pos = r.get("position") or {}
            if not isinstance(pos.get("lat"), (int, float)) or not isinstance(pos.get("lon"), (int, float)):
                continue
            addr = str((r.get("address") or {}).get("freeformAddress") or "")
            name = str((r.get("poi") or {}).get("name") or addr)
            dist = r.get("dist")
            out.append(Place(name=name, address=addr, point=Point(float(pos["lat"]), float(pos["lon"])),
                             distance_m=float(dist) if isinstance(dist, (int, float)) else None))
        return out

    async def route(self, origin: Point, dest: Point, depart: dt.datetime | None = None,
                    arrive: dt.datetime | None = None) -> Route:
        params = {"traffic": "true", "travelMode": "car", "routeType": "fastest", "computeTravelTimeFor": "all",
                  "routeRepresentation": "polyline", "instructionsType": "coded", "language": self.language}
        if arrive is not None:
            params["arriveAt"] = arrive.isoformat(timespec="seconds")
        else:
            params["departAt"] = depart.isoformat(timespec="seconds") if depart is not None else "now"
        where = f"{origin.lat:.6f},{origin.lon:.6f}:{dest.lat:.6f},{dest.lon:.6f}"
        d = await self._get(f"/routing/1/calculateRoute/{where}/json", params, "route")
        return parse_route(d)

    async def tile(self, z: int, x: int, y: int) -> bytes:
        return await self._get(f"/map/1/tile/basic/main/{z}/{x}/{y}.png", {"tileSize": str(self.tile_size)},
                               "tile", binary=True)


def parse_route(d: Any) -> Route:
    routes = (d or {}).get("routes") or []
    if not routes:
        raise TravelError("no_route", "no routes in the answer")
    r = routes[0]
    s = r.get("summary") or {}
    try:
        travel = int(s["travelTimeInSeconds"])
        distance = int(s["lengthInMeters"])
        depart = dt.datetime.fromisoformat(s["departureTime"])
        arrive = dt.datetime.fromisoformat(s["arrivalTime"])
    except (KeyError, TypeError, ValueError):
        raise TravelError("unavailable", "an answer without a summary") from None

    def opt(k: str) -> int | None:
        v = s.get(k)
        return int(v) if isinstance(v, (int, float)) else None

    points = [Point(float(p["latitude"]), float(p["longitude"]))
              for leg in r.get("legs") or [] for p in leg.get("points") or []
              if isinstance(p.get("latitude"), (int, float)) and isinstance(p.get("longitude"), (int, float))]
    return Route(travel_s=travel, distance_m=distance, depart=depart, arrive=arrive,
                 delay_s=opt("trafficDelayInSeconds"), no_traffic_s=opt("noTrafficTravelTimeInSeconds"),
                 typical_s=opt("historicTrafficTravelTimeInSeconds"),
                 via=main_road((r.get("guidance") or {}).get("instructions") or [], distance), points=points)


def main_road(instructions: list[dict[str, Any]], total_m: int) -> str:
    """The road the longest stretch of the drive is on: a road number ("I-5") when it has one, else its name."""
    length: dict[str, float] = {}
    for i, ins in enumerate(instructions):
        start = ins.get("routeOffsetInMeters")
        end = instructions[i + 1].get("routeOffsetInMeters") if i + 1 < len(instructions) else total_m
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)) or end <= start:
            continue
        numbers = ins.get("roadNumbers") or []
        road = str(numbers[0] if numbers else ins.get("street") or "").strip()
        if road:
            length[road] = length.get(road, 0) + (end - start)
    return max(length, key=length.get) if length else ""
