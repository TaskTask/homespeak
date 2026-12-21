# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Homespeak's timers and alarms in Home Assistant (#96, D106): one sensor per voice device, and an event when one
rings, so an automation can say "notify me when the pasta is done" and a dashboard can show them.

Homespeak stays the only owner: HA can read these but not start or cancel a timer through them, and a device is on
one backend, so nothing rings twice. They go through the voice engine's own Home Assistant link (REST
`POST /api/states` and the `fire_event` command; the token's user must be an administrator). A later Homespeak
integration is meant to take over the same entity ids with a timer list entity that can start and cancel.

    sensor.homespeak_<device>_timers   state: how many timers and alarms the device has (ringing ones too)
                                       attributes: timers [{id, kind, name, label, clock, duration_s, ends_at,
                                       ringing}], next_ends_at, ringing [names], device, room
    homespeak_timer_finished           event data: {device, room, id, kind, name, label, clock}
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger(__name__)

EVENT_FINISHED = "homespeak_timer_finished"


def entity_id(device: str, devices: list[str] | None = None) -> str:
    """`voice-left` -> sensor.homespeak_voice_left_timers. Device IDs that would share one (`voice-left` and
    `voice_left`) are told apart: the first in sorted order keeps the plain id, the others get a short hash of
    their own ID."""
    def slug(d: str) -> str:
        return re.sub(r"[^a-z0-9]+", "_", d.lower()).strip("_") or "device"
    mine = slug(device)
    first = min((d for d in (devices or []) if slug(d) == mine), default=device)
    if first != device:
        mine += "_" + hashlib.sha1(device.encode()).hexdigest()[:6]
    return f"sensor.homespeak_{mine}_timers"


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


class TimerPublisher:
    """Publishes a device's sensor after each change, off the timer path: a slow or absent Home Assistant never
    holds a timer up. Changes queue per device and the newest state goes; everything again when HA reconnects."""

    def __init__(self, ha: Any, timers: Any, cfg: Any):
        self.ha = ha
        self.timers = timers
        self.cfg = cfg
        self._pending: set[str] = set()
        self._retry: set[str] = set()      # failed while HA stayed connected: tried again with a backoff
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._warned = False
        self._sending: set[asyncio.Task] = set()

    def rang(self, t: Any) -> None:
        """A timer or alarm started ringing: its event goes on its own, never holding the ring up."""
        task = asyncio.create_task(self.finished(t))
        self._sending.add(task)
        task.add_done_callback(self._sending.discard)

    def devices(self) -> list[str]:
        """The voice devices (each one's timers are its own); a device with none publishes 0."""
        return sorted(self.cfg.devices)

    def changed(self, device: str) -> None:
        self._pending.add(device)
        self._wake.set()

    def all(self) -> None:
        self._pending.update(self.devices())
        self._wake.set()

    def sensor(self, device: str) -> tuple[str, dict[str, Any]]:
        """The sensor's state and attributes for `device` now."""
        ts = self.timers.list(device)
        dev = self.cfg.device(device) if hasattr(self.cfg, "device") else None
        room = (getattr(dev, "room", "") or "") if dev is not None else ""
        running = [t for t in ts if not t.ringing]
        attrs: dict[str, Any] = {
            "friendly_name": f"{device} timers",
            "icon": "mdi:timer-outline",
            "device": device,
            "room": room,
            "timers": [{"id": t.id, "kind": t.kind, "name": t.name, "label": t.label, "clock": t.clock,
                        "duration_s": t.duration_s, "ends_at": _iso(t.ends_at), "ringing": t.ringing} for t in ts],
            "next_ends_at": _iso(min(t.ends_at for t in running)) if running else None,
            "ringing": [t.name for t in ts if t.ringing],
        }
        return str(len(ts)), attrs

    async def finished(self, t: Any) -> None:
        """A timer or alarm started ringing: the event an automation listens for."""
        dev = self.cfg.device(t.device) if hasattr(self.cfg, "device") else None
        data = {"device": t.device, "room": (getattr(dev, "room", "") or "") if dev is not None else "",
                "id": t.id, "kind": t.kind, "name": t.name, "label": t.label, "clock": t.clock}
        try:
            await self.ha.fire_event(EVENT_FINISHED, data)
        except Exception as e:  # noqa: BLE001 - Home Assistant down or refusing: the ring itself goes on
            self._warn(f"{EVENT_FINISHED} for {t.device}: {e}")

    def _warn(self, what: str) -> None:
        if not self._warned:
            log.warning("timers to Home Assistant: %s (logged once until one goes through)", what)
            self._warned = True

    async def publish(self, device: str) -> bool:
        state, attrs = self.sensor(device)
        eid = entity_id(device, self.devices())
        try:
            await self.ha.publish_state(eid, state, attrs)
        except Exception as e:  # noqa: BLE001
            self._warn(f"{eid}: {e}")
            return False
        self._warned = False
        return True

    async def run(self, max_backoff: float = 60.0) -> None:
        delay = 1.0
        while True:
            if self._retry:
                # what failed goes again after 1, 2, 4 ... s (at most a minute), or with the next change sooner
                try:
                    await asyncio.wait_for(self._wake.wait(), delay)
                except asyncio.TimeoutError:
                    self._pending |= self._retry
                    self._retry.clear()
                    delay = min(delay * 2, max_backoff)
            else:
                delay = 1.0
                await self._wake.wait()
            self._wake.clear()
            while self._pending:
                d = self._pending.pop()
                if await self.publish(d):
                    self._retry.discard(d)
                else:
                    self._retry.add(d)

    def start(self) -> None:
        self.all()
        self._task = asyncio.create_task(self.run(), name="ha-timers")

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
