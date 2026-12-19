# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A provider for tests and evals: named places at made-up points, routes timed from the distance, and switches for
"no route" and "the provider is down". Its points are invented and far from any real house."""
from __future__ import annotations

import datetime as dt
import io
import math
import time
from typing import Any, Callable

from .base import Place, Point, Route, TravelError

# A made-up home in the middle of nowhere (never a real house's location: AGENTS.md).
FAKE_HOME = Point(45.0, -100.0)


def _km(a: Point, b: Point) -> float:
    r = 6371.0
    dlat, dlon = math.radians(b.lat - a.lat), math.radians(b.lon - a.lon)
    h = math.sin(dlat / 2) ** 2 + math.cos(math.radians(a.lat)) * math.cos(math.radians(b.lat)) * math.sin(dlon / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


class FakeTravel:
    name = "fake"
    attribution = "© fake maps"
    tile_size = 256

    def __init__(self, places: list[dict[str, Any]] | None = None, down: bool = False,
                 no_route: set[str] | None = None, delay_s: int = 120, speed_kmh: float = 40.0,
                 now: Callable[[], float] | None = None):
        """places: [{name, address, north_km, east_km}] relative to FAKE_HOME."""
        self.places = [self._place(p) for p in (places or [])]
        self.down = down
        self.no_route = {n.lower() for n in (no_route or set())}
        self.delay_s = delay_s
        self.speed_kmh = speed_kmh
        self.searches: list[str] = []
        self.routes: list[dict[str, Any]] = []
        self.tiles = 0
        self.now = now or time.time

    @staticmethod
    def _place(p: dict[str, Any]) -> Place:
        north, east = float(p.get("north_km", 0)), float(p.get("east_km", 0))
        pt = Point(FAKE_HOME.lat + north / 111.0, FAKE_HOME.lon + east / (111.0 * math.cos(math.radians(FAKE_HOME.lat))))
        return Place(str(p["name"]), str(p.get("address") or p["name"]), pt)

    async def search(self, query: str, near: Point, limit: int = 5) -> list[Place]:
        self.searches.append(query)
        if self.down:
            raise TravelError("unavailable", "HTTP 503")
        q = query.lower()
        words = [w for w in q.replace(",", " ").split() if len(w) > 2]
        hits = [p for p in self.places if q in p.name.lower() or q in p.address.lower()
                or (words and all(w in (p.name + " " + p.address).lower() for w in words))]
        hits.sort(key=lambda p: _km(near, p.point))
        return [Place(p.name, p.address, p.point, _km(near, p.point) * 1000) for p in hits[:limit]]

    async def route(self, origin: Point, dest: Point, depart: dt.datetime | None = None,
                    arrive: dt.datetime | None = None) -> Route:
        self.routes.append({"depart": depart, "arrive": arrive})
        if self.down:
            raise TravelError("unavailable", "HTTP 503")
        target = next((p for p in self.places if p.point == dest), None)
        if target is not None and target.name.lower() in self.no_route:
            raise TravelError("no_route", "NO_ROUTE_FOUND")
        km = _km(origin, dest) * 1.3
        free = int(km / self.speed_kmh * 3600)
        travel = free + self.delay_s
        if arrive is not None:
            end = arrive
            start = arrive - dt.timedelta(seconds=travel)
        else:
            start = depart or dt.datetime.fromtimestamp(self.now(), dt.timezone.utc)
            end = start + dt.timedelta(seconds=travel)
        pts = [origin, Point((origin.lat + dest.lat) / 2 + 0.002, (origin.lon + dest.lon) / 2), dest]
        return Route(travel_s=travel, distance_m=int(km * 1000), depart=start, arrive=end, delay_s=self.delay_s,
                     no_traffic_s=free, typical_s=free + self.delay_s // 2, via="Main Street", points=pts)

    async def tile(self, z: int, x: int, y: int) -> bytes:
        self.tiles += 1
        if self.down:
            raise TravelError("unavailable", "HTTP 503")
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (self.tile_size, self.tile_size), (238, 236, 230)).save(buf, format="PNG")
        return buf.getvalue()
