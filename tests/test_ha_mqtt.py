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


def screens(online=True, protocol="2", wanted="2", enabled=True, page="home", legacy="voice_dev"):
    return {"screens": [{"name": "voice_dev", "enabled": enabled, "topic": "voice_dev", "online": online,
                         "page": page, "firmware": "0.9.0", "board": "sunton-4.3", "protocol": protocol,
                         "wanted_protocol": wanted, "ha_legacy_panel": legacy}]}


def bedroom(legacy="nightstand_dev"):
    """A screen paired as nightstand-6cafc0 that was panel nightstand_dev on protocol 1.0 (the live case)."""
    return {"screens": [{"name": "nightstand-6cafc0", "enabled": True, "topic": "nightstand-6cafc0",
                         "online": True, "page": "home", "firmware": "fw-28", "board": "sunton-4.3",
                         "protocol": "2", "wanted_protocol": "2", "ha_legacy_panel": legacy}]}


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


def test_only_what_is_published_is_taken_over_and_only_on_protocol_2():
    # voice_dev is a voice device too, so it has a last restart; the bedroom screen only has its firmware
    assert legacy_topics(devices_from(VOICE, screens())) == ["homeassistant/sensor/voice_dev_firmware/config",
                                                            "homeassistant/sensor/voice_dev_last_reset/config"]
    assert legacy_topics(devices_from(None, bedroom())) == ["homeassistant/sensor/nightstand_dev_firmware/config"]
    assert legacy_topics(devices_from(VOICE, screens(wanted="1.0", protocol="1.0"))) == []
    assert legacy_topics(devices_from(None, bedroom(legacy=""))) == []     # no old panel named: nothing


# ---------------------------------------------------------------- discovery
def test_discovery_keys_on_the_device_name():
    d = devices_from(VOICE, screens(legacy=""))[0]
    topic, p = discovery(d)
    assert topic == "homeassistant/device/homespeak_voice_dev/config"
    assert p["dev"]["ids"] == ["homespeak_voice_dev"] and p["dev"]["sw"] == "0.9.0"
    assert p["o"]["name"] == "Homespeak"
    c = p["cmps"]
    assert set(c) == {"connected", "firmware", "wifi_signal", "last_restart", "page"}
    assert c["firmware"]["default_entity_id"] == "sensor.voice_dev_firmware"
    assert c["last_restart"]["default_entity_id"] == "sensor.voice_dev_last_reset"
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
    cmps = discovery(Device(name="Lab-Wall", screen=True))[1]["cmps"]
    assert "wifi_signal" not in cmps and "last_restart" not in cmps
    assert cmps["page"]["default_entity_id"] == "sensor.lab_wall_page"


def test_a_screen_takes_over_its_old_panel_entity_with_the_old_ids():
    # what HA's registry holds for the bedroom panel (read 2026-12-23): unique ID nightstand_dev_firmware,
    # entity sensor.nightstand_dev_firmware, from the firmware's homeassistant/sensor/nightstand_dev_firmware/config
    topic, p = discovery(devices_from(None, bedroom())[0])
    assert topic == "homeassistant/device/homespeak_nightstand_6cafc0/config"     # the new device
    c = p["cmps"]
    old = c["nightstand_dev_firmware"]
    assert (old["unique_id"], old["default_entity_id"]) == ("nightstand_dev_firmware", "sensor.nightstand_dev_firmware")
    assert old["state_topic"] == "homespeak/nightstand_6cafc0/state" and old["name"] == "Firmware"
    assert c["firmware"] == {"p": "sensor"}          # the duplicate sensor.nightstand_6cafc0_firmware goes
    # the rest keep the device's own ids
    assert c["page"]["unique_id"] == "homespeak_nightstand_6cafc0_page"
    assert c["connected"]["default_entity_id"] == "binary_sensor.nightstand_6cafc0_connected"


def test_the_old_ids_for_every_kind_match_what_1_0_firmware_and_ha_used():
    # unique IDs from homespeak-hardware board/net.cpp; entity IDs as HA named them (registry, 2026-12-23)
    d = Device(name="voice_dev", voice=True, screen=True, p2=True, panel="voice_dev")
    c = discovery(d)[1]["cmps"]
    assert c["voice_dev_last_reset"]["default_entity_id"] == "sensor.voice_dev_last_restart"
    assert c["last_restart"] == {"p": "sensor"}
    assert ha_mqtt.LEGACY["illuminance"] == ("lux", "illuminance")        # sensor.<panel>_illuminance (#163)
    assert ha_mqtt.LEGACY["backlight"] == ("brightness", "backlight")     # sensor.<panel>_backlight (#163)


# ---------------------------------------------------------------- the publisher
async def test_connect_migrates_the_old_entities_then_publishes_everything_retained():
    broker, slept = Broker(), []

    async def sleep(s):
        slept.append(s)

    pub = HAPublisher(broker.publish, sleep=sleep)
    await pub.connected(devices_from(VOICE, screens()))
    topics = broker.topics()
    assert topics[0] == "homespeak/status" and broker.out[0][1] == "online"
    old = legacy_topics(devices_from(VOICE, screens()))
    migrate = [t for t, p, _r in broker.out if p == '{"migrate_discovery": true}']
    cleared = [t for t, p, _r in broker.out if p == ""]
    assert migrate == old and cleared == old
    dev = topics.index("homeassistant/device/homespeak_voice_dev/config")
    assert topics.index(old[-1]) < dev < len(topics) - len(old)          # migrate, the device, then clear
    assert topics[-len(old):] == old
    assert slept == [ha_mqtt.CLEAR_SETTLE_S, ha_mqtt.MIGRATE_SETTLE_S]
    assert all(r for _t, _p, r in broker.out)
    assert json.loads(broker.last("homespeak/voice_dev/state")) == \
        {"connected": True, "fw": "0.9.0", "rssi": -61, "reset": "software", "page": "home"}
    assert broker.last("homespeak/voice_dev/availability") == "online"
    assert broker.last("homespeak/kitchen_a1b2c3/availability") == "offline"
    # a reconnect doesn't migrate again
    n = len(broker.out)
    await pub.connected(devices_from(VOICE, screens()))
    assert not set(old) & set(broker.topics()[n:])
    assert slept == [ha_mqtt.CLEAR_SETTLE_S, ha_mqtt.MIGRATE_SETTLE_S]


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

        async def subscribe(self, topic, **kw):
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
        assert record["subs"] == ["homeassistant/status", "homespeak/alert", "homespeak/alert/clear"]  # no tele/+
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
        # an alert and a clear from Home Assistant go to their handlers (D141)
        got = []

        async def on_alert(payload, retain):
            got.append(("alert", payload, retain))

        async def on_clear(payload, retain):
            got.append(("clear", payload, retain))
        control._on_mqtt_alert, control._on_mqtt_clear = on_alert, on_clear
        await record["client"].queue.put(FakeMessage("homespeak/alert", b"{}"))
        await record["client"].queue.put(FakeMessage("homespeak/alert/clear", b"nws-wind"))
        for _ in range(100):
            if len(got) == 2:
                break
            await asyncio.sleep(0.01)
        assert got == [("alert", b"{}", False), ("clear", b"nws-wind", False)]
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


# ---------------------------------------------------------------- the screen file's ha_legacy_panel (D127)
def test_ha_legacy_panel_is_checked_kept_and_reaches_the_engines_status(tmp_path):
    import pytest

    from homespeak.screens.model import ScreenError, validate
    doc = {**sample(protocol="2"), "ha_legacy_panel": "nightstand_dev"}
    assert validate("nightstand-6cafc0", doc)["ha_legacy_panel"] == "nightstand_dev"
    assert "ha_legacy_panel" not in validate("nightstand-6cafc0", sample(protocol="2"))
    with pytest.raises(ScreenError, match="ha_legacy_panel"):
        validate("x", {**sample(), "ha_legacy_panel": "Nightstand-Dev"})
    eng, _bus = engine(tmp_path, doc)
    assert eng.status()["screens"][0]["ha_legacy_panel"] == "nightstand_dev"


def test_ha_legacy_panel_is_a_screen_setting(tmp_path):
    from test_screens import HOUSE, LIVE_ENV, write_screen

    from homespeak.core.store import Store
    from homespeak.importer import import_voice
    cfg = tmp_path / "config"
    import_voice(HOUSE, cfg, env=LIVE_ENV)
    write_screen(cfg, sample(protocol="2"))
    store = Store(cfg)
    store.save_screen_settings("voice_dev", {"ha_legacy_panel": "voice_dev"}, "test")
    assert store.screen("voice_dev")["ha_legacy_panel"] == "voice_dev"


# ---------------------------------------------------------------- readings (#163)
def with_sensors(doc, **sensors):
    doc["screens"][0]["sensors"] = sensors
    return doc


def test_a_screens_readings_become_illuminance_and_backlight_entities():
    d = devices_from(None, with_sensors(bedroom(legacy=""), lux=12.35, backlight=40, rssi=-58))[0]
    assert (d.lux, d.backlight, d.rssi) == (12.35, 40, -58)
    c = discovery(d)[1]["cmps"]
    assert c["illuminance"]["default_entity_id"] == "sensor.nightstand_6cafc0_illuminance"
    assert (c["illuminance"]["device_class"], c["illuminance"]["unit_of_measurement"],
            c["illuminance"]["state_class"]) == ("illuminance", "lx", "measurement")
    # a state without the key (after a restart, before the first reading) renders as None, not a template error
    assert c["illuminance"]["value_template"] == "{{ value_json.get('lux') }}"
    assert c["backlight"]["default_entity_id"] == "sensor.nightstand_6cafc0_backlight"
    assert c["backlight"]["unit_of_measurement"] == "%"
    # a screen that isn't a voice device gets Wi-Fi signal once it sends one, but still no Last restart
    assert c["wifi_signal"]["unit_of_measurement"] == "dBm"
    assert "last_restart" not in c
    assert ha_mqtt.state(d)["lux"] == 12.35 and ha_mqtt.state(d)["backlight"] == 40
    # none sent: no entity, nothing in the state
    bare = devices_from(None, bedroom(legacy=""))[0]
    c = discovery(bare)[1]["cmps"]
    assert not {"illuminance", "backlight", "wifi_signal"} & set(c)
    assert "lux" not in ha_mqtt.state(bare) and "backlight" not in ha_mqtt.state(bare)


def test_the_screens_live_rssi_wins_over_the_voice_hellos():
    d = devices_from(VOICE, with_sensors(screens(), rssi=-70))[0]
    assert d.rssi == -70


def test_the_readings_take_over_the_old_panels_entities():
    # unique IDs nightstand_dev_lux / nightstand_dev_brightness, entities sensor.nightstand_dev_illuminance and
    # sensor.nightstand_dev_backlight (D127)
    devs = devices_from(None, with_sensors(bedroom(), lux=3.5, backlight=20, rssi=-60))
    assert legacy_topics(devs) == ["homeassistant/sensor/nightstand_dev_firmware/config",
                                   "homeassistant/sensor/nightstand_dev_lux/config",
                                   "homeassistant/sensor/nightstand_dev_brightness/config"]
    c = discovery(devs[0])[1]["cmps"]
    assert (c["nightstand_dev_lux"]["unique_id"], c["nightstand_dev_lux"]["default_entity_id"]) == \
        ("nightstand_dev_lux", "sensor.nightstand_dev_illuminance")
    assert (c["nightstand_dev_brightness"]["unique_id"], c["nightstand_dev_brightness"]["default_entity_id"]) == \
        ("nightstand_dev_brightness", "sensor.nightstand_dev_backlight")
    assert c["illuminance"] == {"p": "sensor"} and c["backlight"] == {"p": "sensor"}


async def test_a_reading_arriving_later_is_migrated_then():
    broker = Broker()

    async def sleep(s):
        pass

    pub = HAPublisher(broker.publish, sleep=sleep)
    await pub.connected(devices_from(None, bedroom()))
    n = len(broker.out)
    await pub.update(devices_from(None, with_sensors(bedroom(), lux=3.5)))
    later = [(t, p) for t, p, _r in broker.out[n:] if t.startswith("homeassistant/")]
    assert [t for t, _p in later] == ["homeassistant/sensor/nightstand_dev_lux/config",
                                      "homeassistant/device/homespeak_nightstand_6cafc0/config",
                                      "homeassistant/sensor/nightstand_dev_lux/config"]
    assert later[0][1] == '{"migrate_discovery": true}' and later[2][1] == ""
    assert "nightstand_dev_lux" in json.loads(later[1][1])["cmps"]       # migrate, the device with it, then clear
    assert json.loads(broker.last("homespeak/nightstand_6cafc0/state"))["lux"] == 3.5


async def test_the_dead_band_holds_small_and_quick_changes():
    broker, clock = Broker(), Clock()
    pub = HAPublisher(broker.publish, mono=clock)

    async def at(dt, **sensors):
        clock.t += dt
        await pub.update(devices_from(None, with_sensors(bedroom(legacy=""), **sensors)))
        return json.loads(broker.last("homespeak/nightstand_6cafc0/state"))

    s = await at(0, lux=100.0, backlight=40, rssi=-60)
    assert (s["lux"], s["backlight"], s["rssi"]) == (100.0, 40, -60)            # the first goes at once
    s = await at(10, lux=150.0, backlight=80, rssi=-70)
    assert (s["lux"], s["backlight"], s["rssi"]) == (100.0, 40, -60)            # big, but within 30 s
    s = await at(25, lux=150.0, backlight=80, rssi=-70)
    assert (s["lux"], s["backlight"], s["rssi"]) == (150.0, 80, -70)            # 35 s on: they go
    s = await at(60, lux=160.0, backlight=80, rssi=-72)
    assert (s["lux"], s["rssi"]) == (150.0, -70)                                # under 10 %, under 3 dB: held
    s = await at(ha_mqtt.DAMP_REFRESH_S, lux=160.0, backlight=80, rssi=-72)
    assert (s["lux"], s["rssi"]) == (160.0, -72)                                # 5 min on, any change goes
    s = await at(40, lux=0.0, backlight=0)
    assert (s["lux"], s["backlight"]) == (0.0, 0)                               # going dark
    s = await at(40, lux=0.05, backlight=1, rssi=-75)
    assert (s["lux"], s["backlight"], s["rssi"]) == (0.0, 1, -75)               # under 0.1 lx held; a point, 3 dB go
    s = await at(40, lux=0.1)
    assert s["lux"] == 0.1
    s = await at(40, lux=0.2)
    s = await at(40, lux=0.3)
    assert s["lux"] == 0.3                                                      # 0.3 - 0.2 is a whole 0.1 lx
    # the screen drops: its last readings stay
    clock.t += 1
    await pub.update(devices_from(None, bedroom(legacy="")))
    s = json.loads(broker.last("homespeak/nightstand_6cafc0/state"))
    assert (s["lux"], s["backlight"], s["rssi"]) == (0.3, 1, -75)


async def test_a_screen_switched_back_to_1_0_keeps_no_readings():
    broker = Broker()
    pub = HAPublisher(broker.publish)
    await pub.connected(devices_from(None, with_sensors(bedroom(legacy=""), lux=5.0, backlight=30)))
    doc = with_sensors(bedroom(legacy=""), lux=5.0, backlight=30)     # what the engine still had
    doc["screens"][0].update(protocol="1.0", wanted_protocol="1.0")
    await pub.update(devices_from(None, doc))
    state = json.loads(broker.last("homespeak/nightstand_6cafc0/state"))
    assert "lux" not in state and "backlight" not in state
    cmps = json.loads(broker.last("homeassistant/device/homespeak_nightstand_6cafc0/config"))["cmps"]
    assert "illuminance" not in cmps and "backlight" not in cmps


def test_readings_count_only_while_protocol_2_is_wanted():
    doc = with_sensors(screens(protocol="1.0", wanted="1.0"), lux=5.0, backlight=30, rssi=-80)
    d = devices_from(VOICE, doc)[0]
    assert (d.lux, d.backlight, d.rssi) == (None, None, -61)       # the voice hello's RSSI, not a stale one
