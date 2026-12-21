# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Events coming in (docs/design/events.md): "X happened, tell someone". The first kind is `alert`, a text alert
from an automation or a script, shown on screens (docs/ux/2026-12-20-screen-builtins.md, section 3)."""
from .model import Event, EventError, parse_event, to_acknowledge
from .store import EventStore

__all__ = ["Event", "EventError", "EventStore", "parse_event", "to_acknowledge"]
