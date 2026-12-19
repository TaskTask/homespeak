# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Rivian, through the unofficial Home Assistant integration bretterer/home-assistant-rivian (2.1.0, Dec 2026):
its `rivian.send_location` action sends a location to a vehicle's navigation, which starts navigating there, or adds
it as a stop if it's already navigating. It needs only the signed-in Rivian account, not a paired phone key.

The fields (services.py SEND_LOCATION_SCHEMA): device_id (the vehicle's HA device), and either `location`
({latitude, longitude}) or `destination` (text Rivian looks up itself). With neither it sends Home Assistant's home,
so a destination is always given here. `name` only goes with a search result's `place_id`, so the car shows the
coordinates' street address rather than the place's name. We always send the coordinates of the place get_travel_time
found and said aloud, never text for Rivian to look up again (it might find another place)."""
from __future__ import annotations

from typing import Any

from .base import Car, Destination

# the integration's translation keys for "Rivian answered and refused it" (location_failed is a failure to reach it)
REJECTED = {"location_rejected"}


class Rivian:
    name = "rivian"
    label = "Rivian"
    install_hint = ("the Rivian (Unofficial) integration (bretterer/home-assistant-rivian, from the Marketplace) "
                    "signed in to the Rivian account")

    def action(self, car: Car, dest: Destination) -> tuple[str, str, dict[str, Any]]:
        if not car.device_id:
            raise ValueError("a Rivian needs its Home Assistant device_id")
        p = dest.point
        return "rivian", "send_location", {
            "device_id": car.device_id,
            "location": {"latitude": round(p.lat, 6), "longitude": round(p.lon, 6)},
        }

    def rejected(self, code: str, key: str) -> bool:
        return key in REJECTED
