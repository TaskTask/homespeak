# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The voice engine's way to a car: the car's sealed login (login.py) and its make's provider (providers.py).
send_to_car calls `send` only when the car's dry run is off; the evals and tests use fake.FakeGarage instead."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .base import SIGNED_OUT, Car, CarError, Destination, Provider
from .login import LoginError, Logins
from .providers import PROVIDERS


class Garage:
    def __init__(self, logins: Logins, providers: dict[str, Provider] | None = None):
        self.logins = logins
        self.providers = PROVIDERS if providers is None else providers

    @classmethod
    def from_data_dir(cls, data: Path) -> "Garage":
        return cls(Logins(Path(data) / "secrets.yaml", Path(data)))

    def label(self, car: Car) -> str:
        return self.providers[car.provider].label

    async def send(self, car: Car, dest: Destination) -> None:
        """Raises CarError."""
        try:
            login: dict[str, Any] | None = self.logins.get(car.key)
        except LoginError as e:
            raise CarError(SIGNED_OUT, str(e)) from None
        if not login:
            raise CarError(SIGNED_OUT, "not signed in")
        if login.get("provider") not in (None, car.provider):
            raise CarError(SIGNED_OUT, f"the login is for {login.get('provider')}, not {car.provider}")
        await self.providers[car.provider].send(car, dest, login)
