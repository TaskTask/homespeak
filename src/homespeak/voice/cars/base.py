# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""What a car provider gives send_to_car: the maker's own API, called directly (D49), never through Home Assistant
(D42). A provider is one module (rivian.py); Tesla or another make is another module with `send` and a line in
providers.py. The tool decides the car and the place and owns the dry-run switch, so every provider has the same dry
run, the same errors and the same logging rules.

Each car has its own login, kept sealed in the secrets store (login.py), used only to send a destination: never to
unlock, change the climate or anything else.

A destination's coordinates go to the maker's API only: never to the model, a log line or the turn log."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from ..travel.base import Point


@dataclass(frozen=True)
class Car:
    key: str                          # "rivian" (the config's name for it)
    provider: str                     # "rivian"
    say: str                          # "the Rivian"
    aliases: tuple[str, ...] = ()     # "the truck", "the R1S"
    drivers: tuple[str, ...] = ()     # people keys (whose car it is, for "my car")
    dry_run: bool = True              # on unless the owner turns it off for this car: then nothing is sent
    vehicle: str = ""                 # the maker's id for the vehicle, when the login has more than one


@dataclass(frozen=True)
class Destination:
    name: str                         # "Maple Middle School"
    address: str                      # "100 Maple Ave, Faketown"
    point: Point = field(repr=False)  # where the car navigates to; never logged


# Why a send didn't happen. The messages are for logs and the page: never a token, a coordinate or an account detail.
SIGNED_OUT = "signed_out"     # no login for the car, or the maker no longer takes it: sign in again on the web page
NO_VEHICLE = "no_vehicle"     # the login has several vehicles (or none) and the car doesn't say which
REJECTED = "rejected"         # the maker answered and refused the destination
UNREACHABLE = "unreachable"   # no answer, a timeout, a server error
LIMITED = "limited"           # the maker is rate limiting this account


class CarError(Exception):
    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.detail = detail


class Provider(Protocol):
    name: str                         # "rivian"
    label: str                        # how to say the make: "Rivian"

    async def send(self, car: Car, dest: Destination, login: dict[str, Any]) -> None:
        """Send `dest` to `car`'s navigation with the car's own login. Raises CarError."""
