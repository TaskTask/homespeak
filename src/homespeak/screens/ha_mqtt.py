# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Homespeak's devices as Home Assistant entities, by MQTT discovery from the server (#75, D124).

The devices themselves no longer talk to the broker: a screen on protocol 2 talks only to Homespeak. This process
holds the one MQTT client (the login `home-mqtt-homespeak`) and publishes, for every Homespeak device:

- `homeassistant/device/homespeak_<id>/config` (retained): device-based discovery, one HA device with its entities:
  Connected (connectivity), Wi-Fi signal (dBm, from the device's `hello` diag, or live from a protocol 2 screen's
  `sensor` message), Firmware, Last restart, and for a screen its Page, and Illuminance (lx) and Backlight (%) once
  the screen has sent them (#163). The ids are the device's Homespeak name, so renaming a panel's MQTT name changes
  nothing.
- `homespeak/<id>/state` (retained): one JSON object the entities read.
- `homespeak/<id>/availability` (retained): `online` while its link is up. A link that drops for less than
  OFFLINE_GRACE_S (a reconnect) doesn't flap it.
- `homespeak/status` (retained): `online`, and the client's last will `offline`, so every entity shows unavailable
  when Homespeak is gone rather than an old value. Connected reads only this one, so it says "off", not unavailable.

On every connect, and whenever Home Assistant says `online` on `homeassistant/status` (its birth message), the whole
set is published again.

**The panels' old entities (D127).** Protocol 1.0 firmware published its own single-component discovery under its
panel name (`homeassistant/sensor/<panel>_<what>/config`, unique IDs `<panel>_firmware`, `_last_reset`, `_lux`,
`_brightness`, `_ota`; HA named them `sensor.<panel>_firmware`, `_last_restart`, `_illuminance`, `_backlight`,
`_firmware_update`). A protocol 2 screen whose file names that panel (`ha_legacy_panel:`) gets those entities, with
their history, under its new device, by HA's discovery migration: `{"migrate_discovery": true}` on the old topic
(HA unloads the entity and keeps its registry entry), then the device discovery with the same unique ID, then an
empty payload on the old topic (which, after a migration, removes nothing). Only the entities this process has a
value for are taken over (Firmware, and Illuminance and Backlight once the screen has sent them); the rest stay as
they were. The device's own entity of that kind is removed (a `{"p": ...}` stub), so there is no duplicate.

**Readings (#163).** A protocol 2 screen sends its light sensor, backlight and Wi-Fi signal in `sensor` messages
(`[40, kind, value]`, screens/p2.py), on change within its own dead bands. The publisher holds them in a dead band
of its own too (DAMP), so a flickering room doesn't fill HA's recorder: a value goes out at once the first time,
then at most every DAMP_MIN_S, and only when it moved by its step (lux 10 %, backlight a point, RSSI 3 dB) or
DAMP_REFRESH_S have passed.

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
MIGRATE_SETTLE_S = 30.0      # after the new discovery, before clearing the old topics: HA finishes the migration
MIGRATE = json.dumps({"migrate_discovery": True})
DAMP_MIN_S = 30.0            # a reading changes in HA at most this often
DAMP_REFRESH_S = 300.0       # and after this long any change goes, however small
# The readings held by the dead band: (relative step, absolute step); a change smaller than either is held.
DAMP = {"lux": (0.10, 0.1), "backlight": (0.0, 1), "rssi": (0.0, 3)}
# The entities protocol 1.0 firmware published for itself (homespeak-hardware board/net.cpp), by our component key:
# (its unique ID and discovery topic suffix after `<panel>_`, the entity ID suffix HA gave it from its name).
LEGACY = {
    "firmware": ("firmware", "firmware"),
    "last_restart": ("last_reset", "last_restart"),
    "illuminance": ("lux", "illuminance"),          # #163
    "backlight": ("brightness", "backlight"),       # #163
    "firmware_update": ("ota", "firmware_update"),
}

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
    lux: float | None = None     # a screen's light sensor (lx), once it has sent one
    backlight: int | None = None  # a screen's backlight (%), once it has sent one
    panel: str = ""              # a screen's old panel name (`ha_legacy_panel:`), whose 1.0 entities it takes over
    p2: bool = False             # a screen whose file asks for protocol 2

    @property
    def id(self) -> str:
        return slug(self.name)

    @property
    def legacy(self) -> str:
        """The panel whose old entities this device takes over: only a protocol 2 screen (on 1.0 the firmware
        still publishes its own)."""
        return self.panel if self.screen and self.p2 else ""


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
        dev.panel = str(s.get("ha_legacy_panel") or "")
        dev.page = str(s.get("page") or "")
        dev.connected = dev.connected or up
        # readings only while protocol 2 is wanted: on 1.0 the firmware publishes its own
        sensors = s.get("sensors") if p2 and isinstance(s.get("sensors"), dict) else {}
        lux, backlight, srssi = sensors.get("lux"), sensors.get("backlight"), sensors.get("rssi")
        if isinstance(lux, (int, float)) and not isinstance(lux, bool):
            dev.lux = float(lux)
        if isinstance(backlight, int) and not isinstance(backlight, bool):
            dev.backlight = backlight
        if isinstance(srssi, int) and not isinstance(srssi, bool):
            dev.rssi = srssi             # live, newer than the voice hello's
        dev.fw = dev.fw or str(s.get("firmware") or "")
        dev.board = dev.board or str(s.get("board") or "")
        out[name] = dev
    return list(out.values())


def legacy_topics(devices: list[Device]) -> list[str]:
    """The old single-component discovery topics the devices take over: those of the components they publish."""
    out = []
    for d in devices:
        if d.legacy:
            cmps = _components(d)
            out += [f"homeassistant/sensor/{d.legacy}_{LEGACY[k][0]}/config" for k in cmps if k in LEGACY]
    return out


def _components(d: Device) -> dict[str, Any]:
    """The device's components by our key, before any old entity is taken over."""
    base, uid = d.id, f"homespeak_{d.id}"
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
    if d.voice or d.rssi is not None:
        cmps["wifi_signal"] = entity("sensor", "wifi_signal", "Wi-Fi signal", "{{ value_json.rssi }}",
                                     f"sensor.{base}_wifi_signal", device_class="signal_strength",
                                     unit_of_measurement="dBm", state_class="measurement",
                                     entity_category="diagnostic")
    if d.voice:
        cmps["last_restart"] = entity("sensor", "last_restart", "Last restart", "{{ value_json.reset }}",
                                      f"sensor.{base}_last_reset", icon="mdi:restart-alert",
                                      entity_category="diagnostic")
    if d.screen:
        cmps["page"] = entity("sensor", "page", "Page", "{{ value_json.page }}", f"sensor.{base}_page",
                              icon="mdi:page-layout-body")
    if d.lux is not None:
        cmps["illuminance"] = entity("sensor", "illuminance", "Illuminance", "{{ value_json.get('lux') }}",
                                     f"sensor.{base}_illuminance", device_class="illuminance",
                                     unit_of_measurement="lx", state_class="measurement")
    if d.backlight is not None:
        cmps["backlight"] = entity("sensor", "backlight", "Backlight", "{{ value_json.get('backlight') }}",
                                   f"sensor.{base}_backlight", unit_of_measurement="%", state_class="measurement",
                                   icon="mdi:brightness-percent")
    return cmps


def discovery(d: Device) -> tuple[str, dict[str, Any]]:
    """The device-based discovery topic and payload for `d`. A component with an old panel entity (`d.legacy`)
    goes under the old object ID with the old unique ID and entity ID, and its own key stays as a removal stub."""
    uid = f"homespeak_{d.id}"
    cmps = _components(d)
    if d.legacy:
        for key in [k for k in cmps if k in LEGACY]:
            old_uid, old_entity = LEGACY[key]
            c = cmps[key]
            cmps[f"{d.legacy}_{old_uid}"] = {**c, "unique_id": f"{d.legacy}_{old_uid}",
                                             "default_entity_id": f"{c['p']}.{d.legacy}_{old_entity}"}
            cmps[key] = {"p": c["p"]}        # removes the device's own entity of that kind (a duplicate)
    dev: dict[str, Any] = {"ids": [uid], "name": d.name, "mf": "Homespeak",
                           "mdl": d.board or ("screen" if d.screen else "voice device")}
    if d.fw:
        dev["sw"] = d.fw
    payload = {"dev": dev, "o": {"name": "Homespeak", "sw": __version__,
                                 "url": "https://github.com/TaskTask/homespeak"}, "cmps": cmps}
    return f"homeassistant/device/{uid}/config", payload


def state(d: Device, connected: bool | None = None) -> dict[str, Any]:
    out = {"connected": d.connected if connected is None else connected, "fw": d.fw or None, "rssi": d.rssi,
           "reset": d.reset or None, "page": d.page or None}
    # the readings only once there is one (their entities come with them)
    out.update({k: v for k, v in (("lux", d.lux), ("backlight", d.backlight)) if v is not None})
    return out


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
    _migrated: set[str] = field(default_factory=set)            # old topics taken over by this process
    _held: dict[tuple[str, str], tuple[Any, float]] = field(default_factory=dict)  # (device, reading): value, when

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
                if d.p2 or not d.screen:     # a screen back on 1.0: its protocol 2 readings are gone
                    d.lux = d.lux if d.lux is not None else old.lux
                    d.backlight = d.backlight if d.backlight is not None else old.backlight
            for key in DAMP:
                setattr(d, key, self._damp(d.name, key, getattr(d, key)))
            self._known[d.name] = d
            out.append(d)
        return out

    def _damp(self, name: str, key: str, value: Any) -> Any:
        """The reading to publish: `value`, or the one HA has while the change is inside the dead band (DAMP)."""
        if value is None:
            return None
        now = self.mono()
        held = self._held.get((name, key))
        if held is None:
            self._held[(name, key)] = (value, now)
            return value
        old, since = held[0], now - held[1]
        if value == old:
            return old
        rel, step = DAMP[key]
        moved = abs(value - old) >= max(rel * abs(old), step) - 1e-9     # 0.3 - 0.2 is a whole 0.1 lx
        if since >= DAMP_MIN_S and (moved or since >= DAMP_REFRESH_S):
            self._held[(name, key)] = (value, now)
            return value
        return old

    def _available(self, d: Device) -> bool:
        if d.connected:
            self._down_since.pop(d.name, None)
            return True
        since = self._down_since.setdefault(d.name, self.mono())
        # A device never seen up is offline at once; one that just dropped gets the grace period.
        was_up = self._sent.get(f"{ROOT}/{d.id}/availability") == "online"
        return was_up and self.mono() - since < OFFLINE_GRACE_S

    async def connected(self, devices: list[Device]) -> None:
        """The client (re)connected: Homespeak online, then everything again."""
        self._sent.clear()
        await self.publish(STATUS_TOPIC, "online", True)
        await self.update(devices)

    async def ha_online(self, devices: list[Device]) -> None:
        """Home Assistant restarted (its birth message): discovery and state again, even what it had."""
        self._sent = {k: v for k, v in self._sent.items() if k == STATUS_TOPIC}
        await self.update(devices)

    async def update(self, devices: list[Device]) -> None:
        devices = self._merge(devices)
        old = [t for t in legacy_topics(devices) if t not in self._migrated]
        for topic in old:            # HA unloads the old entity and keeps it for the device discovery below
            await self.publish(topic, MIGRATE, True)
        if old and self.sleep is not None:
            await self.sleep(CLEAR_SETTLE_S)
        await self._publish_devices(devices)
        if old:
            if self.sleep is not None:
                await self.sleep(MIGRATE_SETTLE_S)
            for topic in old:        # the retained old discovery gone; the migrated entity stays
                await self.publish(topic, "", True)
            self._migrated.update(old)

    async def _publish_devices(self, devices: list[Device]) -> None:
        for d in devices:
            topic, payload = discovery(d)
            await self._put(topic, json.dumps(payload, sort_keys=True, separators=(",", ":")))
            up = self._available(d)     # with the grace period, so Connected doesn't flap on a reconnect either
            await self._put(f"{ROOT}/{d.id}/state", json.dumps(state(d, up), sort_keys=True, separators=(",", ":")))
            await self._put(f"{ROOT}/{d.id}/availability", "online" if up else "offline")
