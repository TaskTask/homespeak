# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""What every travel provider gives the get_travel_time tool: places near home, a driving route with live traffic
(now, or a departure or arrival time), and map tiles to draw the route on. A provider is one module (tomtom.py);
adding Google or Mapbox is another module with the same three calls and a line in providers.py.

Coordinates stay inside this package and the tool: they are never returned to the model, logged, or put in the
turn log (the home's exact location most of all; see ha/home.py). Errors carry a kind, never a URL (a URL holds
the key and the coordinates)."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class Point:
    lat: float
    lon: float

    def __repr__(self) -> str:          # never print where a point is, even by accident in a log line
        return "Point(…)"


@dataclass(frozen=True)
class Place:
    name: str                 # "Maple Middle School"
    address: str              # "100 Maple Ave, Town, ST 00000"
    point: Point
    distance_m: float | None = None     # from the search's bias point (home), when the provider says


@dataclass
class Route:
    travel_s: int                      # with live traffic (or predicted traffic for a later departure)
    distance_m: int
    depart: dt.datetime                # aware
    arrive: dt.datetime                # aware
    delay_s: int | None = None         # live traffic delay against free flow
    no_traffic_s: int | None = None    # free flow
    typical_s: int | None = None       # historic traffic at this time of day ("usual")
    via: str = ""                      # the road most of the drive is on
    points: list[Point] = field(default_factory=list)   # the polyline, for the map


class TravelError(Exception):
    """kind: not_configured, not_found, no_route, unavailable (provider down, refused, timed out)."""

    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.detail = detail


class Provider(Protocol):
    name: str
    attribution: str                   # drawn on the map, e.g. "© TomTom"
    tile_size: int                     # pixels per map tile (256)

    async def search(self, query: str, near: Point, limit: int = 5) -> list[Place]:
        """Places and addresses matching `query`, nearest `near` first (biased, not filtered)."""

    async def route(self, origin: Point, dest: Point, depart: dt.datetime | None = None,
                    arrive: dt.datetime | None = None) -> Route:
        """A driving route with traffic. depart None and arrive None: leave now. At most one of the two."""

    async def tile(self, z: int, x: int, y: int) -> bytes:
        """One map tile (PNG or JPEG bytes) in the usual web mercator z/x/y scheme."""
