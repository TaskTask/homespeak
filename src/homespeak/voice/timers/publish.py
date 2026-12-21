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
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

EVENT_FINISHED = "homespeak_timer_finished"


def entity_id(device: str, taken: set[str] | frozenset[str] = frozenset()) -> str:
    """`voice-left` -> sensor.homespeak_voice_left_timers; when another device already has that one (`voice_left`
    and `voice-left` share a slug), a short hash of this device's own ID is added."""
    slug = re.sub(r"[^a-z0-9]+", "_", device.lower()).strip("_") or "device"
    eid = f"sensor.homespeak_{slug}_timers"
    if eid in taken:
        eid = f"sensor.homespeak_{slug}_{hashlib.sha1(device.encode()).hexdigest()[:6]}_timers"
    return eid


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


class TimerPublisher:
    """Publishes a device's sensor after each change, off the timer path: a slow or absent Home Assistant never
    holds a timer up. Changes queue per device and the newest state goes; everything again when HA reconnects."""

    def __init__(self, ha: Any, timers: Any, cfg: Any, path: str | Path | None = None):
        self.ha = ha
        self.timers = timers
        self.cfg = cfg
        # Each device's entity id, kept once given (data/ha_timer_entities.json), so a device added later never
        # takes an id an automation already uses.
        self._path = Path(path) if path else None
        self._ids: dict[str, str] = {}
        if self._path is not None and self._path.exists():
            try:
                loaded = json.loads(self._path.read_text())
                self._ids = {str(k): str(v) for k, v in loaded.items()} if isinstance(loaded, dict) else {}
            except (OSError, ValueError) as e:
                log.warning("%s: %s; entity ids given again", self._path.name, e)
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

    def entity_for(self, device: str) -> str:
        if device not in self._ids:
            for d in sorted({*self.devices(), device} - set(self._ids)):   # new ones together: in sorted order
                self._ids[d] = entity_id(d, set(self._ids.values()))
            if self._path is not None:
                try:
                    self._path.write_text(json.dumps(self._ids, indent=1, sort_keys=True))
                except OSError as e:
                    log.warning("%s: %s", self._path.name, e)
        return self._ids[device]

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
        eid = self.entity_for(device)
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
