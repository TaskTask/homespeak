# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Homespeak's devices to Home Assistant by MQTT discovery (#75, screens/ha_mqtt.py) and its switch (D124)."""
import asyncio
import json
import sys
import types

from test_screens import engine, sample  # noqa: F401
from test_screens_p2 import Link, hello

from homespeak.screens import engine as engine_mod
from homespeak.screens import ha_mqtt
from homespeak.screens.engine import MemoryBus
from homespeak.screens.ha_mqtt import Device, HAPublisher, devices_from, discovery, legacy_topics
from homespeak.screens.service import Control

VOICE = {"devices": {
    "voice_dev": {"connected": True, "fw": "0.9.0", "board": "sunton-4.3",
                  "diag": {"rssi": -61, "reset": "software", "uptime_s": 42, "at": 1.0}},
    "kitchen-a1b2c3": {"connected": False, "fw": "", "board": "", "diag": {}},
}}


def screens(online=True, protocol="2", wanted="2", enabled=True, page="home"):
    return {"screens": [{"name": "voice_dev", "enabled": enabled, "topic": "voice_dev", "online": online,
                         "page": page, "firmware": "0.9.0", "board": "sunton-4.3", "protocol": protocol,
                         "wanted_protocol": wanted}]}


class Broker:
    def __init__(self):
        self.out: list[tuple[str, str, bool]] = []

    async def publish(self, topic, payload, retain):
        self.out.append((topic, payload, retain))

    def topics(self):
        return [t for t, _p, _r in self.out]

    def last(self, topic):
        return [p for t, p, _r in self.out if t == topic][-1]


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


# ---------------------------------------------------------------- devices
def test_a_voice_device_and_its_screen_are_one_device():
    devs = {d.name: d for d in devices_from(VOICE, screens())}
    assert set(devs) == {"voice_dev", "kitchen-a1b2c3"}
    d = devs["voice_dev"]
    assert (d.voice, d.screen, d.connected, d.rssi, d.reset, d.page, d.panel, d.p2) == \
        (True, True, True, -61, "software", "home", "voice_dev", True)
    assert devs["kitchen-a1b2c3"].id == "kitchen_a1b2c3"
    assert not devs["kitchen-a1b2c3"].connected


def test_a_protocol_2_screen_is_connected_only_while_its_link_drives_it():
    # the engine falls back to driving 1.0 when the link is down; its old `online` from the hello is stale then
    d = devices_from(None, screens(online=True, protocol="1.0", wanted="2"))[0]
    assert (d.screen, d.voice, d.connected) == (True, False, False)
    assert devices_from(None, screens(protocol="2"))[0].connected
    # a 1.0 screen is up when it announced itself
    assert devices_from(None, screens(online=True, protocol="1.0", wanted="1.0"))[0].connected


def test_a_disabled_screen_is_left_out():
    assert devices_from(None, screens(enabled=False)) == []


def test_only_protocol_2_screens_get_their_old_discovery_cleared():
    devs = devices_from(VOICE, screens())
    assert legacy_topics(devs) == [f"homeassistant/sensor/voice_dev_{s}/config"
                                   for s in ("firmware", "last_reset", "ota", "lux", "brightness")]
    assert legacy_topics(devices_from(VOICE, screens(wanted="1.0", protocol="1.0"))) == []


# ---------------------------------------------------------------- discovery
def test_discovery_keeps_the_panels_entity_ids_and_keys_on_the_device_name():
    d = devices_from(VOICE, screens())[0]
    topic, p = discovery(d)
    assert topic == "homeassistant/device/homespeak_voice_dev/config"
    assert p["dev"]["ids"] == ["homespeak_voice_dev"] and p["dev"]["sw"] == "0.9.0"
    assert p["o"]["name"] == "Homespeak"
    c = p["cmps"]
    assert set(c) == {"connected", "firmware", "wifi_signal", "last_restart", "page"}
    assert c["firmware"]["default_entity_id"] == "sensor.voice_dev_firmware"
    assert c["last_restart"]["default_entity_id"] == "sensor.voice_dev_last_reset"      # the 1.0 name
    assert c["wifi_signal"]["unit_of_measurement"] == "dBm"
    assert all(x["unique_id"].startswith("homespeak_voice_dev_") for x in c.values())
    assert all(x["state_topic"] == "homespeak/voice_dev/state" for x in c.values())
    # Connected reads only Homespeak's status, so an unlinked device is "off", not unavailable
    assert c["connected"]["availability"] == [{"topic": "homespeak/status"}]
    assert c["firmware"]["availability"] == [{"topic": "homespeak/status"},
                                             {"topic": "homespeak/voice_dev/availability"}]
    assert c["firmware"]["availability_mode"] == "all"


def test_a_voice_only_device_has_no_page_and_a_screen_only_one_no_wifi():
    assert "page" not in discovery(Device(name="sat", voice=True))[1]["cmps"]
    cmps = discovery(Device(name="wall", screen=True, panel="Lab-Wall"))[1]["cmps"]
    assert "wifi_signal" not in cmps and "last_restart" not in cmps
    assert cmps["page"]["default_entity_id"] == "sensor.lab_wall_page"


# ---------------------------------------------------------------- the publisher
async def test_connect_clears_old_discovery_then_publishes_everything_retained():
    broker, slept = Broker(), []

    async def sleep(s):
        slept.append(s)

    pub = HAPublisher(broker.publish, sleep=sleep)
    await pub.connected(devices_from(VOICE, screens()))
    topics = broker.topics()
    assert topics[0] == "homespeak/status" and broker.out[0][1] == "online"
    cleared = [t for t, p, _r in broker.out if p == ""]
    assert cleared == legacy_topics(devices_from(VOICE, screens()))
    assert topics.index("homeassistant/device/homespeak_voice_dev/config") > topics.index(cleared[-1])
    assert slept == [ha_mqtt.CLEAR_SETTLE_S]
    assert all(r for _t, _p, r in broker.out)
    assert json.loads(broker.last("homespeak/voice_dev/state")) == \
        {"connected": True, "fw": "0.9.0", "rssi": -61, "reset": "software", "page": "home"}
    assert broker.last("homespeak/voice_dev/availability") == "online"
    assert broker.last("homespeak/kitchen_a1b2c3/availability") == "offline"
    # a reconnect clears again (harmless) but doesn't wait again
    await pub.connected(devices_from(VOICE, screens()))
    assert slept == [ha_mqtt.CLEAR_SETTLE_S]


async def test_only_changes_are_published():
    broker = Broker()
    pub = HAPublisher(broker.publish)
    await pub.connected(devices_from(VOICE, screens()))
    n = len(broker.out)
    await pub.update(devices_from(VOICE, screens()))
    assert len(broker.out) == n
    await pub.update(devices_from(VOICE, screens(page="climate")))
    assert broker.topics()[n:] == ["homespeak/voice_dev/state"]


async def test_a_quick_reconnect_does_not_flap_but_a_long_drop_goes_offline():
    broker, clock = Broker(), Clock()
    pub = HAPublisher(broker.publish, mono=clock)
    await pub.connected(devices_from(VOICE, screens()))
    down = {"devices": {**VOICE["devices"], "voice_dev": {"connected": False, "diag": {}}}}
    clock.t += 5
    await pub.update(devices_from(down, screens(protocol="1.0")))
    assert broker.last("homespeak/voice_dev/availability") == "online"
    assert json.loads(broker.last("homespeak/voice_dev/state"))["connected"] is True
    clock.t += ha_mqtt.OFFLINE_GRACE_S
    await pub.update(devices_from(down, screens(protocol="1.0")))
    assert broker.last("homespeak/voice_dev/availability") == "offline"
    state = json.loads(broker.last("homespeak/voice_dev/state"))
    # what it said while linked stays
    assert state == {"connected": False, "fw": "0.9.0", "rssi": -61, "reset": "software", "page": "home"}
    clock.t += 1
    await pub.update(devices_from(VOICE, screens()))
    assert broker.last("homespeak/voice_dev/availability") == "online"


async def test_home_assistant_coming_online_gets_everything_again():
    broker = Broker()
    pub = HAPublisher(broker.publish)
    await pub.connected(devices_from(VOICE, screens()))
    n = len(broker.out)
    await pub.ha_online(devices_from(VOICE, screens()))
    again = broker.topics()[n:]
    assert "homeassistant/device/homespeak_voice_dev/config" in again
    assert "homespeak/voice_dev/state" in again and "homespeak/status" not in again


# ---------------------------------------------------------------- the switches (D124)
def test_the_broker_alone_turns_on_neither_use(monkeypatch):
    monkeypatch.setenv("MQTT_HOST", "broker.example")
    monkeypatch.delenv("SCREENS_MQTT", raising=False)
    monkeypatch.delenv("HA_MQTT", raising=False)
    assert engine_mod.mqtt_configured()
    assert not engine_mod.screens_mqtt_enabled() and not engine_mod.ha_mqtt_enabled()
    monkeypatch.setenv("HA_MQTT", "on")
    assert engine_mod.ha_mqtt_enabled() and not engine_mod.screens_mqtt_enabled()
    monkeypatch.setenv("SCREENS_MQTT", "1")
    assert engine_mod.screens_mqtt_enabled()
    monkeypatch.delenv("MQTT_HOST")
    assert not engine_mod.screens_mqtt_enabled() and not engine_mod.ha_mqtt_enabled()


class FakeMessage:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = payload


def fake_aiomqtt(record):
    mod = types.ModuleType("aiomqtt")

    class Will:
        def __init__(self, topic, payload=None, qos=0, retain=False):
            self.topic, self.payload, self.qos, self.retain = topic, payload, qos, retain

    class Client:
        def __init__(self, **kw):
            record["kw"] = kw
            self.queue: asyncio.Queue = asyncio.Queue()
            record["client"] = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def subscribe(self, topic):
            record.setdefault("subs", []).append(topic)

        async def publish(self, topic, payload, qos=0, retain=False):
            record.setdefault("pub", []).append((topic, payload, retain))

        @property
        def messages(self):
            async def gen():
                while True:
                    yield await self.queue.get()
            return gen()

    mod.Will, mod.Client = Will, Client
    return mod


async def test_the_ha_publisher_alone_never_drives_a_1_0_screen(tmp_path, monkeypatch):
    record = {}
    monkeypatch.setitem(sys.modules, "aiomqtt", fake_aiomqtt(record))
    monkeypatch.setenv("MQTT_HOST", "broker.example")
    monkeypatch.setattr(ha_mqtt, "CLEAR_SETTLE_S", 0)
    eng, bus = engine(tmp_path, sample(protocol="2"))
    link = Link()
    eng.p2_attach("voice_dev", link.send)
    await eng.p2_message("voice_dev", hello())
    control = Control(eng, token="tok")

    async def voice_status():
        return VOICE

    control._voice_status = voice_status
    task = asyncio.create_task(control._mqtt_loop(screens=False, ha=True))
    try:
        for _ in range(100):
            if any(t == "homespeak/voice_dev/state" for t, _p, _r in record.get("pub", [])):
                break
            await asyncio.sleep(0.01)
        assert eng.bus is bus and isinstance(bus, MemoryBus)       # the 1.0 driver kept its own (here, test) bus
        assert record["subs"] == ["homeassistant/status"]          # not tele/+/RESULT
        will = record["kw"]["will"]
        assert (will.topic, will.payload, will.retain) == ("homespeak/status", "offline", True)
        pub = record["pub"]
        assert pub[0] == ("homespeak/status", "online", True)
        state = json.loads([p for t, p, _r in pub if t == "homespeak/voice_dev/state"][-1])
        assert state["connected"] is True and state["rssi"] == -61
        n = len(pub)
        await record["client"].queue.put(FakeMessage("homeassistant/status", b"online"))
        for _ in range(100):
            if len(record["pub"]) > n:
                break
            await asyncio.sleep(0.01)
        assert "homeassistant/device/homespeak_voice_dev/config" in [t for t, _p, _r in record["pub"][n:]]
        assert not bus.out                                          # nothing for a 1.0 screen
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def test_start_with_only_the_broker_set_does_not_connect(tmp_path, monkeypatch):
    from test_screens import _free_port
    monkeypatch.setenv("HOMESPEAK_SCREENS_PORT", str(_free_port()))
    monkeypatch.setenv("MQTT_HOST", "broker.example")
    monkeypatch.delenv("SCREENS_MQTT", raising=False)
    monkeypatch.delenv("HA_MQTT", raising=False)
    eng, _bus = engine(tmp_path, sample())
    runner = await Control(eng, token="tok").start(connect_ha=False)
    try:
        assert [t.get_name() for t in runner.tasks] == ["screens-clock"]
    finally:
        await runner.cleanup()
