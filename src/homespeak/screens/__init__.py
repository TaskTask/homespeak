# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The screen engine: custom-firmware screens on protocol 1.0 (MQTT), or protocol 2 (`protocol: 2`, over the voice
link) once the screen says hello on it.

NSPanel and Tasmota stay on the existing add-on. This package does not speak Nextion. `render.driver_for` picks
one protocol per screen; a screen is never driven by two at once.
"""
from __future__ import annotations

from .engine import serve

__all__ = ["serve"]
