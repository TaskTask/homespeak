# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Which car makes send_to_car can send to. One entry per provider; adding one is a module and a line here."""
from __future__ import annotations

from .base import Provider
from .rivian import Rivian

PROVIDERS: dict[str, Provider] = {
    "rivian": Rivian(),
}

# Home Assistant domains whose calls reach a car (the evals' scorer counts these as car calls)
CAR_DOMAINS = frozenset({"rivian"})
