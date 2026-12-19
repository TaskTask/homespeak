# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""What a car provider gives the send_to_car tool: the Home Assistant action that sends a destination to one of its
cars. A provider is one module (rivian.py); Tesla or another make is another module with `action` and a line in
providers.py. The tool makes the call (or, with `cars: dry_run:`, only logs it), so every provider goes through the
same dry-run switch, the same error handling and the same logging rules.

A destination's coordinates go to Home Assistant only: never to the model, a log line or the turn log."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from ..travel.base import Point


@dataclass(frozen=True)
class Car:
    key: str                          # "rivian" (the config's name for it)
    provider: str                     # "rivian"
    device_id: str                    # Home Assistant's device id for the vehicle
    say: str                          # "the Rivian"
    aliases: tuple[str, ...] = ()     # "the truck", "the R1S"
    drivers: tuple[str, ...] = ()     # people keys (whose car it is, for "my car")


@dataclass(frozen=True)
class Destination:
    name: str                         # "Maple Middle School"
    address: str                      # "100 Maple Ave, Faketown"
    point: Point = field(repr=False)  # where the car navigates to; never logged


class Provider(Protocol):
    name: str                         # "rivian"
    label: str                        # how to say the make: "Rivian"
    install_hint: str                 # what to set up in Home Assistant when its action is missing

    def action(self, car: Car, dest: Destination) -> tuple[str, str, dict[str, Any]]:
        """(domain, service, data) for Home Assistant's call that sends `dest` to `car`'s navigation."""

    def rejected(self, code: str, key: str) -> bool:
        """Whether an HA error means the car (or its maker's cloud) refused the destination, rather than a failure
        to reach it."""
