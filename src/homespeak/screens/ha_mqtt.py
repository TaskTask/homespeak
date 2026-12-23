# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Homespeak's devices as Home Assistant entities, by MQTT discovery from the server (#75, D124).

The devices themselves no longer talk to the broker: a screen on protocol 2 talks only to Homespeak. This process
holds the one MQTT client (the login `home-mqtt-homespeak`) and publishes, for every Homespeak device:

- `homeassistant/device/homespeak_<id>/config` (retained): device-based discovery, one HA device with its entities:
  Connected (connectivity), Wi-Fi signal (dBm, from the device's `hello` diag), Firmware, Last restart, and for a
  screen its Page. The ids are the device's Homespeak name, so renaming a panel's MQTT name changes nothing.
- `homespeak/<id>/state` (retained): one JSON object the entities read.
- `homespeak/<id>/availability` (retained): `online` while its link is up. A link that drops for less than
  OFFLINE_GRACE_S (a reconnect) doesn't flap it.
- `homespeak/status` (retained): `online`, and the client's last will `offline`, so every entity shows unavailable
  when Homespeak is gone rather than an old value. Connected reads only this one, so it says "off", not unavailable.

On every connect, and whenever Home Assistant says `online` on `homeassistant/status` (its birth message), the whole
set is published again. Before that, the retained discovery that protocol 1.0 firmware published for itself
(`homeassistant/sensor/<panel>_<what>/config`) is cleared for every screen on protocol 2. That removes the old
entities, so the new ones take the same entity IDs (`default_entity_id`) and their history carries on.

Light and backlight readings come with the protocol 2 `sensor` message, which firmware doesn't send yet (#163).
Nothing here changes a device or reads a command: this is state out only.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .. import __version__

ROOT = "homespeak"
STATUS_TOPIC = f"{ROOT}/status"
HA_STATUS_TOPIC = "homeassistant/status"
OFFLINE_GRACE_S = 20.0       # a link down this long is offline in HA; a quicker reconnect isn't
CLEAR_SETTLE_S = 5.0         # after clearing old discovery, before the new: HA removes the old entities first
POLL_S = 10.0                # how often the devices' state is read (the voice engine's /status, the screen engine)
# The entities protocol 1.0 firmware published for itself (homespeak-hardware board/net.cpp), by panel name.
LEGACY_SUFFIXES = ("firmware", "last_reset", "ota", "lux", "brightness")

_SLUG = re.compile(r"[^a-z0-9_]+")

Publish = Callable[[str, str, bool], Awaitable[Any]]


def slug(name: str) -> str:
    """A device name as an MQTT topic level and an entity ID part: `nightstand-a1b2c3` is `nightstand_a1b2c3`."""
    return _SLUG.sub("_", name.lower()).strip("_") or "device"


@dataclass
class Device:
    """What Home Assistant hears of one Homespeak device."""
    name: str
    voice: bool = False          # a voice device (its hello's diag gives Wi-Fi and the last restart)
    screen: bool = False         # a custom screen (it has a page)
    connected: bool = False
    fw: str = ""
    board: str = ""
    rssi: int | None = None
    reset: str = ""
    page: str = ""
    panel: str = ""              # a screen's MQTT panel name, whose 1.0 entity IDs are kept
    p2: bool = False             # a screen whose file asks for protocol 2 (its old discovery is cleared)

    @property
    def id(self) -> str:
        return slug(self.name)

    @property
    def entity_base(self) -> str:
        """The entity ID stem: the panel's, as protocol 1.0 firmware named them, else the device's."""
        return slug(self.panel) if self.panel else self.id


def devices_from(voice: dict[str, Any] | None, screens: dict[str, Any] | None) -> list[Device]:
    """Homespeak's devices from the voice engine's GET /status and the screen engine's status. A voice device and
    an enabled screen with the same name are one board, so one HA device. `voice` None: the voice engine didn't
    answer (no voice devices known this round)."""
    out: dict[str, Device] = {}
    for name, d in ((voice or {}).get("devices") or {}).items():
        if not isinstance(d, dict):
            continue
        diag = d.get("diag") if isinstance(d.get("diag"), dict) else {}
        rssi = diag.get("rssi")
        out[name] = Device(name=name, voice=True, connected=bool(d.get("connected")), fw=str(d.get("fw") or ""),
                           board=str(d.get("board") or ""),
                           rssi=rssi if isinstance(rssi, int) and not isinstance(rssi, bool) else None,
                           reset=str(diag.get("reset") or ""))
    for s in (screens or {}).get("screens") or []:
        if not isinstance(s, dict) or not s.get("enabled") or not s.get("name"):
            continue
        name = str(s["name"])
        p2 = str(s.get("wanted_protocol") or "") == "2"
        # On protocol 2 the screen is up when its link is (the engine drives it on 2 only then); on 1.0, when it
        # last announced itself on MQTT.
        up = str(s.get("protocol") or "") == "2" if p2 else bool(s.get("online"))
        dev = out.get(name) or Device(name=name)
        dev.screen = True
        dev.p2 = p2
        dev.panel = str(s.get("topic") or "")
        dev.page = str(s.get("page") or "")
        dev.connected = dev.connected or up
        dev.fw = dev.fw or str(s.get("firmware") or "")
        dev.board = dev.board or str(s.get("board") or "")
        out[name] = dev
    return list(out.values())


def legacy_topics(devices: list[Device]) -> list[str]:
    """The retained 1.0 discovery topics to clear: every screen on protocol 2, by its panel name."""
    out = []
    for d in devices:
        if d.screen and d.p2 and d.panel:
            out += [f"homeassistant/sensor/{d.panel}_{s}/config" for s in LEGACY_SUFFIXES]
    return out


def discovery(d: Device) -> tuple[str, dict[str, Any]]:
    """The device-based discovery topic and payload for `d`."""
    base, uid = d.entity_base, f"homespeak_{d.id}"
    state = f"{ROOT}/{d.id}/state"
    avail = [{"topic": STATUS_TOPIC}, {"topic": f"{ROOT}/{d.id}/availability"}]

    def entity(platform: str, key: str, name: str, template: str, entity_id: str, **extra: Any) -> dict[str, Any]:
        return {"p": platform, "name": name, "unique_id": f"{uid}_{key}", "default_entity_id": entity_id,
                "state_topic": state, "value_template": template, "availability": avail,
                "availability_mode": "all", **extra}

    cmps: dict[str, Any] = {
        "connected": {**entity("binary_sensor", "connected", "Connected",
                               "{{ 'ON' if value_json.connected else 'OFF' }}", f"binary_sensor.{base}_connected",
                               device_class="connectivity", entity_category="diagnostic"),
                      # Only Homespeak's own status: a device that is off reads "off", not unavailable.
                      "availability": [{"topic": STATUS_TOPIC}]},
        "firmware": entity("sensor", "firmware", "Firmware", "{{ value_json.fw }}", f"sensor.{base}_firmware",
                           icon="mdi:chip", entity_category="diagnostic"),
    }
    if d.voice:
        cmps["wifi_signal"] = entity("sensor", "wifi_signal", "Wi-Fi signal", "{{ value_json.rssi }}",
                                     f"sensor.{base}_wifi_signal", device_class="signal_strength",
                                     unit_of_measurement="dBm", state_class="measurement",
                                     entity_category="diagnostic")
        cmps["last_restart"] = entity("sensor", "last_restart", "Last restart", "{{ value_json.reset }}",
                                      f"sensor.{base}_last_reset", icon="mdi:restart-alert",
                                      entity_category="diagnostic")
    if d.screen:
        cmps["page"] = entity("sensor", "page", "Page", "{{ value_json.page }}", f"sensor.{base}_page",
                              icon="mdi:page-layout-body")
    dev: dict[str, Any] = {"ids": [uid], "name": d.name, "mf": "Homespeak",
                           "mdl": d.board or ("screen" if d.screen else "voice device")}
    if d.fw:
        dev["sw"] = d.fw
    payload = {"dev": dev, "o": {"name": "Homespeak", "sw": __version__,
                                 "url": "https://github.com/TaskTask/homespeak"}, "cmps": cmps}
    return f"homeassistant/device/{uid}/config", payload


def state(d: Device, connected: bool | None = None) -> dict[str, Any]:
    return {"connected": d.connected if connected is None else connected, "fw": d.fw or None, "rssi": d.rssi, "reset": d.reset or None,
            "page": d.page or None}


@dataclass
class HAPublisher:
    """Turns rounds of device state into retained MQTT messages: only what changed, again in full after a
    (re)connect or HA's birth message. `publish(topic, payload, retain)` is the connected client's."""
    publish: Publish
    mono: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[Any]] | None = None
    _known: dict[str, Device] = field(default_factory=dict)
    _sent: dict[str, str] = field(default_factory=dict)       # topic -> payload last published (retained)
    _down_since: dict[str, float] = field(default_factory=dict)
    _cleared: bool = False

    def voice_devices(self) -> list[str]:
        """The voice devices seen so far (to mark them unlinked while the voice engine doesn't answer)."""
        return [n for n, d in self._known.items() if d.voice]

    async def _put(self, topic: str, payload: str) -> None:
        if self._sent.get(topic) == payload:
            return
        await self.publish(topic, payload, True)
        self._sent[topic] = payload

    def _merge(self, devices: list[Device]) -> list[Device]:
        """Keep what a device said while it was linked (firmware, Wi-Fi, last restart) once it drops: the voice
        engine forgets it with the link, but HA should keep showing the last values."""
        out = []
        for d in devices:
            old = self._known.get(d.name)
            if old is not None:
                d.fw = d.fw or old.fw
                d.board = d.board or old.board
                d.rssi = d.rssi if d.rssi is not None else old.rssi
                d.reset = d.reset or old.reset
            self._known[d.name] = d
            out.append(d)
        return out

    def _available(self, d: Device) -> bool:
        if d.connected:
            self._down_since.pop(d.name, None)
            return True
        since = self._down_since.setdefault(d.name, self.mono())
        # A device never seen up is offline at once; one that just dropped gets the grace period.
        was_up = self._sent.get(f"{ROOT}/{d.id}/availability") == "online"
        return was_up and self.mono() - since < OFFLINE_GRACE_S

    async def connected(self, devices: list[Device]) -> None:
        """The client (re)connected: Homespeak online, the old 1.0 discovery cleared, then everything again."""
        self._sent.clear()
        await self.publish(STATUS_TOPIC, "online", True)
        old = legacy_topics(devices)
        if old:
            for topic in old:
                await self.publish(topic, "", True)
            if self.sleep is not None and not self._cleared:
                await self.sleep(CLEAR_SETTLE_S)
            self._cleared = True
        await self.update(devices)

    async def ha_online(self, devices: list[Device]) -> None:
        """Home Assistant restarted (its birth message): discovery and state again, even what it had."""
        self._sent = {k: v for k, v in self._sent.items() if k == STATUS_TOPIC}
        await self.update(devices)

    async def update(self, devices: list[Device]) -> None:
        for d in self._merge(devices):
            topic, payload = discovery(d)
            await self._put(topic, json.dumps(payload, sort_keys=True, separators=(",", ":")))
            up = self._available(d)     # with the grace period, so Connected doesn't flap on a reconnect either
            await self._put(f"{ROOT}/{d.id}/state", json.dumps(state(d, up), sort_keys=True, separators=(",", ":")))
            await self._put(f"{ROOT}/{d.id}/availability", "online" if up else "offline")
