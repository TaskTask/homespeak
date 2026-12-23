# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Everything a tool can reach, in one place, so live server and evals wire the same tools to different backends."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .config import Features
from .ha.base import HA
from .ha.entities import Exposure
from .ha.resolver import Resolver
from .reminders.store import ReminderStore
from .sounds.catalog import Catalog
from .sounds.controller import SoundController
from .timers.store import TimerStore
from .tools import (briefing, calendar_tools, car, good_night, ha_tools, music, phone, recipe, reminder_tools, shopping_list, sound_tools, timer_tools, translate, travel,
                    weather, web_search)
from .tools.base import ToolSet
from .tools.web_search import Searcher


@dataclass
class Services:
    ha: HA
    exposure: Exposure
    timers: TimerStore
    catalog: Catalog
    sounds: SoundController
    searcher: Searcher
    timezone: str = "UTC"
    now: Callable[[], float] = time.time
    features: Features = field(default_factory=Features)     # where weather, calendars and lists come from
    calendar: Any = None                                      # cal.CalendarReader, when a calendar server is set up
    reminders: ReminderStore = field(default_factory=ReminderStore)
    travel: Any = None                                        # travel.Provider, when a routing key is set (#30)
    travel_cache: dict[str, Any] = field(default_factory=dict)   # named places' addresses -> travel.Place
    # (screen, jpeg, caption, timeout_s) -> shown?; the voice app posts it to the screens process
    show_picture: Callable[[str, bytes, str, int], Awaitable[bool]] | None = None
    # a built-in view up on the device's paired screen: (device, view, focus, reason); the hub sets it (#89)
    show_view: Callable[[str, str, str, str], Awaitable[None]] | None = None
    # the hub: the screen paired with the activating voice device (or itself if voice+display), else ""
    screen_for_device: Callable[[str], str] | None = None
    # the hub: what a voice device can do now (core/capabilities.py, D124), for tools that need a capability
    device_caps: Callable[[str], dict[str, dict[str, Any]]] | None = None
    device_rooms: Callable[[], dict[str, str]] | None = None    # the hub: every voice device and its room
    speakers: Any = None                                      # speakers.Speakers: who is talking (#14), when set up
    wake_check: Any = None                                    # wakecheck.WakeCheck: the wake word's second check (#81)
    events: Any = None                                        # events.EventStore: alerts that are up (the hub's if unset)
    cars: Any = None                                          # cars.Garage (send_to_car makes it); a FakeGarage in evals
    mcp: Any = None                                           # mcp.tools.McpTools: the agents' remote MCP tools (#84)
    media: Any = None                                         # media.MediaController: music on Homespeak's devices
    resolver: Resolver = field(init=False)

    def __post_init__(self) -> None:
        self.resolver = Resolver(self.exposure)

    def display_screen(self, device: Any) -> str:
        """The target screen name for the activating device (its paired `screen:` in devices.yaml, or the device
        itself when it has both voice and display capabilities), or '' if it has no screen (e.g. voice-mac or web)."""
        if device is None:
            return ""
        if isinstance(device, str):
            return self.screen_for_device(device) if self.screen_for_device is not None else ""
        if self.screen_for_device is not None:
            return self.screen_for_device(device.name)
        return str(getattr(device, "screen", None) or "")

    async def turn_tools(self, base: ToolSet, agent: str) -> ToolSet:
        """The tool set for one turn of `agent`: `base`, with the agent's MCP tools when it has any (#84)."""
        if self.mcp is None:
            return base
        try:
            return await self.mcp.toolset(base, agent)
        except Exception:  # noqa: BLE001 - a server's odd answer never stops a turn: the turn goes on without it
            logging.getLogger(__name__).exception("mcp: tools for agent %s failed", agent)
            return base

    def set_exposure(self, exposure: Exposure) -> None:
        self.exposure = exposure
        self.resolver = Resolver(exposure)


def build_toolset(catalog: Catalog) -> ToolSet:
    ts = ToolSet()
    for t in [*ha_tools.tools(), *timer_tools.tools(), *web_search.tools(), *sound_tools.tools(catalog),
              *weather.tools(), *reminder_tools.tools(), *shopping_list.tools(),
              *calendar_tools.tools(), *good_night.tools(),
              *music.tools(), *briefing.tools(), *recipe.tools(), *travel.tools(),
              *phone.tools(), *car.tools(), *translate.tools()]:
        ts.add(t)
    return ts
