# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A garage for the evals and tests: it records each send (provider, car, vehicle, coordinates) instead of calling a
maker, and fails a car's sends with a chosen CarError kind (`car_errors: {car or provider: kind}` in an eval case's
ha_data)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .base import Car, CarError, Destination
from .providers import PROVIDERS


@dataclass
class CarCall:
    provider: str                     # "rivian"
    car: str                          # the config's key
    data: dict[str, Any]              # {vehicle, location: {latitude, longitude}}

    @property
    def service(self) -> str:
        return f"{self.provider}.send_location"


@dataclass
class FakeGarage:
    errors: dict[str, str] = field(default_factory=dict)
    calls: list[CarCall] = field(default_factory=list)

    def label(self, car: Car) -> str:
        return PROVIDERS[car.provider].label

    async def send(self, car: Car, dest: Destination) -> None:
        self.calls.append(CarCall(car.provider, car.key, {
            "vehicle": car.vehicle or car.key,
            "location": {"latitude": round(dest.point.lat, 6), "longitude": round(dest.point.lon, 6)}}))
        kind = self.errors.get(car.key) or self.errors.get(car.provider)
        if kind:
            raise CarError(kind, "fake")
