# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Where the home is, at town or city level, from Home Assistant's config (or zone.home).

Only coordinates rounded to one decimal place (about 10 km) are kept, so the exact location never reaches the
prompt, the turn log, the logs or the repo. The assistant uses it for weather and other local questions."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Home:
    lat: float          # rounded to 0.1 degree
    lon: float
    time_zone: str = ""

    @classmethod
    def from_ha(cls, config: dict[str, Any] | None, zone_home: dict[str, Any] | None = None) -> Home | None:
        """From the get_config result, or failing that zone.home's attributes."""
        for src in (config or {}, ((zone_home or {}).get("attributes") or {})):
            lat, lon = src.get("latitude"), src.get("longitude")
            if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and (lat or lon):
                return cls(round(float(lat), 1), round(float(lon), 1), str((config or {}).get("time_zone") or ""))
        return None

    def describe(self) -> str:
        ns = f"{abs(self.lat):.1f}° {'N' if self.lat >= 0 else 'S'}"
        ew = f"{abs(self.lon):.1f}° {'E' if self.lon >= 0 else 'W'}"
        tz = f", time zone {self.time_zone}" if self.time_zone else ""
        return f"about {ns}, {ew}{tz}"
