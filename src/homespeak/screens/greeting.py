# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A greeting on the screen when the room comes alive (#20, D151): "Good morning", "Good afternoon" or "Good
evening" as a banner for a few seconds. It needs no new hardware and no new firmware.

When: the screen is woken from its screensaver by a tap, or its light sensor sees the room light up (a lamp or the
ceiling light coming on, the shades opening: a clear step in lux). At most once per part of the day on each screen
(the house's time zone, voice.yaml `timezone`, as the night and the alert quiet hours), and never at night: nothing
between the evening's end and the morning's start, or in the house's night (voice.yaml `night:`) for a screen that is
quiet at night. A greeting the screen didn't get (its alert quiet hours, offline, the voice engine down) doesn't
count: the next trigger in that part of the day tries again.

How: an info banner to that screen alone, through the voice engine as every alert goes (`show: banner`, `show_s`
GREETING_S, `reach: banner_now`), so only a screen that draws banners and is linked now gets it. The firmware's own
rule holds: a banner never lights a dark room. A screen that doesn't want it says `greeting: false` in its screen file.

This module only decides; screens/engine.py feeds it the readings and taps and sends the banner."""
from __future__ import annotations

from collections import deque
from datetime import datetime

GREETING_S = 6                 # the banner's time on the screen
WINDOW_S = 180.0               # the readings a step is measured against: the lowest in this long
STEP_RATIO = 3.0               # a step: at least this many times the lowest reading...
STEP_LX = 25.0                 # ...and at least this many lux more
FLOOR_LX = 3.0                 # a dark room's reading counts as at least this, so 0 -> 1 lx is no step
# (part, first hour, end hour) in the house's time; outside them there is no greeting
PARTS = (("morning", 5, 12), ("afternoon", 12, 17), ("evening", 17, 22))
WORDS = {"morning": "Good morning", "afternoon": "Good afternoon", "evening": "Good evening"}


def part_of_day(local: datetime) -> str | None:
    """'morning' (5:00 to noon), 'afternoon' (to 17:00), 'evening' (to 22:00), or None at night."""
    for part, start, end in PARTS:
        if start <= local.hour < end:
            return part
    return None


class Greeter:
    """For each screen: its recent lux readings and the part of the day it was last greeted in."""

    def __init__(self) -> None:
        self._lux: dict[str, deque[tuple[float, float]]] = {}
        self._greeted: dict[str, tuple[str, str]] = {}     # screen -> (date, part)

    def lux(self, name: str, value: float, t: float) -> bool:
        """A reading from the screen's light sensor at monotonic time `t`. True when it is a step up: the room lit.
        The last reading is kept however old, so a screen that reports seldom is still compared with where it was."""
        q = self._lux.setdefault(name, deque())
        while len(q) > 1 and t - q[0][0] > WINDOW_S:
            q.popleft()
        low = min((v for _, v in q), default=None)
        q.append((t, value))
        if low is None:
            return False                 # the first reading after a (re)connect is where the room is, not a change
        base = max(low, FLOOR_LX)
        if value >= base * STEP_RATIO and value - low >= STEP_LX:
            q.clear()                    # the new level is the baseline from now on
            q.append((t, value))
            return True
        return False

    def due(self, name: str, local: datetime) -> str | None:
        """The greeting for this screen now (`local`: the house's time), or None: night, or already greeted in this
        part of the day. given() marks it once the screen got it."""
        part = part_of_day(local)
        if part is None or self._greeted.get(name) == (local.date().isoformat(), part):
            return None
        return WORDS[part]

    def given(self, name: str, local: datetime) -> None:
        part = part_of_day(local)
        if part is not None:
            self._greeted[name] = (local.date().isoformat(), part)

    def forget(self, name: str) -> None:
        """The screen went away: its readings start again when it is back (its greeted part of the day stays)."""
        self._lux.pop(name, None)
