# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Phase 2: the screen engine, the panels importer, and the screen API. No broker and no Home Assistant."""
import json
import shutil
import socket
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml
from aiohttp import web

from homespeak.cli import main
from homespeak.core.auth import Sessions
from homespeak.core.secretstore import Secrets
from homespeak.core.store import Store, StoreError
from homespeak.core.web import Core
from homespeak.importer import import_voice
from homespeak.screens.engine import MemoryBus, ScreenEngine
from homespeak.screens.importer import ImportError as ScreenImportError
from homespeak.screens.importer import import_panels
from homespeak.screens.model import ScreenError, dump_screen, validate
from homespeak.screens.protocol import split_tilde
from homespeak.screens.render import driver_for, in_quiet_hours, render
from homespeak.screens.service import Control
from homespeak.voice.auth import hash_token

ROOT = Path(__file__).parent.parent
HOUSE = ROOT / "evals" / "house"
LIVE_ENV = {"HA_URL": "http://x:8123", "VOICE_SCREEN": "voice_dev", "VOICE_DEVICE_AGENTS": "voice-jordan=rocky"}
H = {"X-Homespeak": "1"}
WHEN = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
NIGHT = datetime(2026, 12, 14, 23, 30, tzinfo=timezone.utc)


def sample(enabled=True, protocol="1.0"):
    return {
        "enabled": enabled, "topic": "voice_dev", "time_zone": "UTC", "protocol": protocol,
        "screensaver": {"enabled": False}, "default_page": "home", "board": "sunton-4.3",
        "paired_voice": "voice-left", "pages": [
            {"id": "home", "type": "grid", "title": "Home", "items": [
                {"entity": "light.lamp", "name": "Lamp"},
                {"entity": "switch.mic", "name": "Mute", "action": "mute"}]},
            {"id": "climate", "type": "thermo", "title": "Climate", "entity": "climate.bed",
             "modes": ["off", "heat", "cool"]},
            {"id": "door", "type": "doorbell", "title": "Door", "doorbell": "binary_sensor.doorbell",
             "camera": "camera.front", "timeout": 25, "popup": "quietHours",
             "quiet_start": "22:00", "quiet_end": "07:00"},
            {"id": "lab", "type": "data", "title": "Lab", "layout": "full", "sections": [
                {"type": "status", "title": "Status", "entities": [{"entity": "binary_sensor.leak", "name": "Leak"}]}]},
        ],
    }


def write_screen(root: Path, doc: dict, name="voice_dev") -> dict:
    checked = validate(name, doc)
    path = root / "screens"
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{name}.yaml").write_text(dump_screen(checked))
    return checked


def upd(messages):
    """The entityUpd field list (the keyword itself is not a field)."""
    line = next(m for m in messages if m.startswith("entityUpd~"))
    return split_tilde(line)[1:]


class HA:
    def __init__(self, states):
        self.states = states
        self.calls = []
        self.connected = True

    def state(self, entity):
        return self.states.get(entity)

    async def call_service(self, domain, service, data, target):
        self.calls.append((domain, service, data, target))


def engine(root, doc=None, now=WHEN, ha=None):
    if doc is not None:
        write_screen(root, doc)
    bus = MemoryBus()
    eng = ScreenEngine(root, ha=ha, bus=bus, now=lambda: now)
    eng.load()
    return eng, bus


# ---------------------------------------------------------------- protocol and render
def test_driver_is_1_0_until_a_protocol_2_screen_says_hello():
    doc = validate("voice_dev", sample(protocol="2"))
    assert driver_for(doc) == "1.0"
    assert driver_for(doc, linked=True) == "2"
    assert driver_for(validate("voice_dev", sample()), linked=True) == "1.0"
    frame = render(doc, "home", lambda _e: None, WHEN)
    assert frame.note == ""
    assert frame.protocol == "1.0"
    assert any(m.startswith("pageType~cardGrid") for m in frame.messages)
    assert all(not m.startswith("json") for m in frame.messages)


def test_page_payloads_match_the_firmware_field_counts():
    doc = validate("voice_dev", sample())
    home = render(doc, "home", lambda _e: None, WHEN)
    fields = upd(home.messages)
    assert fields[0] == "Home"
    assert len(fields[1:13]) == 12
    assert "navigate.climate" in fields[1:13]
    assert home.messages[0].startswith("dimmode~")

    thermo = upd(render(doc, "climate", lambda _e: None, WHEN).messages)
    assert len(thermo) == 58

    data = upd(render(doc, "lab", lambda _e: None, WHEN).messages)
    assert len(data) >= 21
    assert any(m.startswith("sectionUpd~") for m in render(doc, "lab", lambda _e: None, WHEN).messages)

    door = upd(render(doc, "door", lambda _e: None, WHEN).messages)
    assert door[13] == "25"
    assert len(door) == 14


def test_quiet_hours_cross_midnight():
    page = {"popup": "quietHours", "quiet_start": "22:00", "quiet_end": "07:00"}
    def at(hour, minute):
        return datetime(2026, 12, 14, hour, minute, tzinfo=timezone.utc)
    assert in_quiet_hours(page, at(22, 0)) and in_quiet_hours(page, at(23, 30)) and in_quiet_hours(page, at(6, 59))
    assert not in_quiet_hours(page, at(7, 0)) and not in_quiet_hours(page, at(12, 0))
    day = {"popup": "quietHours", "quiet_start": "09:00", "quiet_end": "17:00"}
    assert in_quiet_hours(day, at(9, 0)) and not in_quiet_hours(day, at(17, 0))


def test_a_bare_off_mode_in_yaml_is_the_mode_off():
    raw = yaml.safe_load("pages:\n  - {id: bed, type: thermo, title: Bed, entity: climate.bed, modes: [off, heat]}\n")
    doc = validate("t", {**sample(), "pages": raw["pages"], "default_page": "bed"})
    assert doc["pages"][0]["modes"] == ["off", "heat"]


def test_a_bad_page_names_the_field():
    with pytest.raises(ScreenError, match="entity"):
        validate("voice_dev", {"pages": [{"id": "home", "type": "grid", "items": [{"entity": "nope"}]}]})


def test_a_save_refuses_a_page_with_another_types_fields_but_a_file_on_disk_still_loads():
    stale = sample()
    stale["pages"][1]["items"] = [{"entity": "light.lamp"}]          # a thermostat that still has its grid tiles
    with pytest.raises(ScreenError, match=r"pages\[1\] \(climate\) is a thermo page, which has no items"):
        validate("voice_dev", stale, strict=True)
    stale["pages"][3]["entity"] = "climate.bed"
    with pytest.raises(ScreenError, match="has no items"):
        validate("voice_dev", stale, strict=True)
    loaded = validate("voice_dev", stale)                           # an old hand edit never stops the screen
    assert "items" not in loaded["pages"][1] and "entity" not in loaded["pages"][3]
    # the page from changing a grid to a data page, with nothing of the grid left, is fine; empty leftovers too
    changed = sample()
    changed["pages"][0] = {"id": "home", "type": "data", "title": "Home", "hidden": False, "layout": "full",
                           "items": [], "sections": [{"type": "status", "entities": [{"entity": "light.lamp"}]}]}
    assert validate("voice_dev", changed, strict=True)["pages"][0]["type"] == "data"
    changed["pages"][0]["camera"] = "camera.front"
    with pytest.raises(ScreenError, match="data page, which has no camera"):
        validate("voice_dev", changed, strict=True)


def test_density_and_home_layout_default_and_refuse_other_values():
    doc = validate("voice_dev", sample())
    assert doc["density"] == "comfortable" and doc["home_layout"] == "classic"
    doc = validate("voice_dev", {**sample(), "density": "compact", "home_layout": "split"})
    assert doc["density"] == "compact" and doc["home_layout"] == "split"
    assert yaml.safe_load(dump_screen(doc))["home_layout"] == "split"
    with pytest.raises(ScreenError, match="density must be comfortable or compact"):
        validate("voice_dev", {**sample(), "density": "cozy"})
    with pytest.raises(ScreenError, match="home_layout must be classic or split"):
        validate("voice_dev", {**sample(), "home_layout": "left"})


def test_screen_settings_take_density_and_home_layout(tmp_path):
    cfg = tmp_path / "config"
    import_voice(HOUSE, cfg, env=LIVE_ENV)
    write_screen(cfg, sample())
    store = Store(cfg)
    store.save_screen_settings("voice_dev", {"density": "compact", "home_layout": "split"}, "test")
    saved = yaml.safe_load((cfg / "screens" / "voice_dev.yaml").read_text())
    assert saved["density"] == "compact" and saved["home_layout"] == "split"
    with pytest.raises(StoreError, match="home_layout must be classic or split"):
        store.save_screen_settings("voice_dev", {"home_layout": "sideways"}, "test")
    with pytest.raises(StoreError, match="unknown setting"):
        store.save_screen_settings("voice_dev", {"layout": "split"}, "test")


def _home_only(n_tiles, n_sensors, home_layout="split", protocol="2"):
    """A screen whose only page is its home: a grid with no prev/next buttons."""
    items = ([{"entity": f"light.l{i}"} for i in range(n_tiles)]
             + [{"entity": f"sensor.s{i}"} for i in range(n_sensors)])
    return {**sample(protocol=protocol), "home_layout": home_layout,
            "pages": [{"id": "home", "type": "grid", "title": "Home", "items": items}]}


def test_a_split_home_of_up_to_6_tiles_and_4_sensors_stays_a_cardgrid():
    def card(doc, **kw):
        return render(validate("voice_dev", doc), "home", lambda _e: None, WHEN, **kw).wire_page

    assert card(_home_only(6, 4)) == "cardGrid"     # the firmware takes only a cardGrid as its home page
    assert card(_home_only(6, 4), split_home=False) == "cardGrid2"   # firmware without `layout`: as before
    for tiles, sensors in ((7, 0), (3, 5)):          # more than the split home holds: an ordinary grid
        assert card(_home_only(tiles, sensors)) == "cardGrid2"
    assert card(_home_only(6, 4, "classic")) == "cardGrid2"
    carousel = _home_only(6, 4)                      # a page with prev/next buttons is never the home page
    carousel["pages"].append({"id": "more", "type": "grid", "title": "More", "items": [{"entity": "light.x"}]})
    assert card(carousel) == "cardGrid2"


# ---------------------------------------------------------------- engine
async def test_disabled_screen_announces_and_is_not_driven(tmp_path):
    eng, bus = engine(tmp_path, sample(enabled=False))
    payload = json.dumps({"CustomRecv": "event,startup,55,eu,device=sunton,fw=1,screen=800x480,board=sunton-4.3,caps=doorbell"})
    await eng.on_result("voice_dev", payload)
    assert bus.out == []
    assert eng.live["voice_dev"]["online"] is True
    status = eng.status()
    assert status["screens"][0]["enabled"] is False
    with pytest.raises(ScreenError, match="disabled"):
        await eng.show("voice_dev", "home")


async def test_startup_renders_and_a_repeat_is_not_sent_again(tmp_path):
    eng, bus = engine(tmp_path, sample())
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1,caps=cardData+touch")
    first = len(bus.out)
    assert first > 0 and bus.out[0][0] == "cmnd/voice_dev/CustomSend"
    assert any(p.startswith("pageType~cardGrid") for _, p in bus.out)
    await eng.show("voice_dev", "home")
    assert len(bus.out) == first


async def test_taps_call_home_assistant_and_the_doorbell_respects_quiet_hours(tmp_path):
    ha = HA({"light.lamp": {"state": "on", "attributes": {}},
             "climate.bed": {"state": "heat", "attributes": {"temperature": 20, "current_temperature": 19}}})
    eng, bus = engine(tmp_path, sample(), ha=ha)
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    await eng.on_result("voice_dev", "event,buttonPress2,light.lamp,button")
    assert ha.calls[-1][0:2] == ("light", "turn_off")

    bus.out.clear()
    eng._now = lambda: NIGHT
    await eng.consider_doorbell("binary_sensor.doorbell", "off", "on")
    assert bus.out == []
    await eng.ring("voice_dev")
    assert any("cardDoorbell" in str(p) for _, p in bus.out)

    bus.out.clear()
    eng._now = lambda: WHEN
    await eng.consider_doorbell("binary_sensor.doorbell", "off", "on")
    assert any("cardDoorbell" in str(p) for _, p in bus.out)
    await eng.on_result("voice_dev", "event,buttonPress2,bExit,bExit")
    assert eng.live["voice_dev"]["page"] == "home"


async def test_a_nightstand_stays_dark_for_the_doorbell_at_night_and_keeps_a_chip_for_the_morning(tmp_path):
    """D105 (#93): `quiet: always` (devices.yaml) at night (voice.yaml night:): no doorbell page, an info chip on
    that screen alone; by day, and on other screens at night, the doorbell shows as before."""
    from homespeak.events import parse_event
    (tmp_path / "voice").mkdir()
    (tmp_path / "voice" / "voice.yaml").write_text("night: { start: '22:30', end: '06:30' }\n")
    (tmp_path / "devices.yaml").write_text(yaml.safe_dump({"devices": {
        "voice-left": {"capabilities": ["voice"], "screen": "voice_dev", "quiet": "always"},
        "kitchen": {"capabilities": ["display"]}}}))
    doc = sample()
    doc["pages"][2]["popup"] = "always"
    write_screen(tmp_path, {**doc, "topic": "kitchen", "paired_voice": ""}, name="kitchen")
    eng, bus = engine(tmp_path, doc, now=NIGHT)          # 23:30 UTC, the screens' time zone
    posted = []

    async def post(ev, reach=None):
        posted.append(ev)
    eng.post_event = post
    for n in ("voice_dev", "kitchen"):
        await eng.on_result(n, "event,startup,55,eu,device=sunton,fw=1")
    await eng.consider_doorbell("binary_sensor.doorbell", "off", "on")
    assert eng.live["voice_dev"]["page"] != "door"            # the nightstand stays as it was
    assert eng.live["kitchen"]["page"] == "door"                          # the kitchen shows it
    assert len(posted) == 1
    ev = parse_event(posted[0], "", NIGHT.timestamp())
    assert ev.severity == "info" and ev.to == ["voice_dev"] and ev.title == "Door rang 11:30 PM"
    assert ev.expires_at == datetime(2026, 12, 15, 10, 30, tzinfo=timezone.utc).timestamp()   # 06:30 + 4 h
    assert ev.dedupe == "doorbell-night:voice_dev" and ev.source == "Doorbell"
    # the night changed in Settings (voice.yaml saved) applies at the next ring, with no reload
    (tmp_path / "voice" / "voice.yaml").write_text("night: { start: '23:45', end: '06:30' }\n")
    await eng.consider_doorbell("binary_sensor.doorbell", "off", "on")
    assert eng.live["voice_dev"]["page"] == "door" and len(posted) == 1
    await eng.on_result("voice_dev", "event,buttonPress2,bExit,bExit")
    (tmp_path / "voice" / "voice.yaml").write_text("night: { start: '22:30', end: '06:30' }\n")
    # by day the nightstand shows it as before
    eng._now = lambda: WHEN
    await eng.consider_doorbell("binary_sensor.doorbell", "off", "on")
    assert eng.live["voice_dev"]["page"] == "door" and len(posted) == 1
    # a test ring is deliberate: it shows at night too
    eng._now = lambda: NIGHT
    await eng.on_result("voice_dev", "event,buttonPress2,bExit,bExit")
    await eng.ring("voice_dev")
    assert eng.live["voice_dev"]["page"] == "door"


async def test_a_ring_tells_the_voice_devices_once_and_skips_quiet_ones_at_night(tmp_path):
    """#95: the voice devices' LED rings show the doorbell (a chime and one sweep); a `quiet: always` device's
    names are skipped at night only. Once a ring, however many screens show it."""
    import asyncio
    (tmp_path / "voice").mkdir()
    (tmp_path / "voice" / "voice.yaml").write_text("night: { start: '22:30', end: '06:30' }\n")
    (tmp_path / "devices.yaml").write_text(yaml.safe_dump({"devices": {
        "voice-left": {"capabilities": ["voice"], "screen": "voice_dev", "quiet": "always"},
        "kitchen": {"capabilities": ["display"]}}}))
    doc = sample()
    write_screen(tmp_path, {**doc, "topic": "kitchen", "paired_voice": ""}, name="kitchen")
    eng, bus = engine(tmp_path, doc, now=NIGHT)
    rang = []

    async def voice(skip):
        rang.append(skip)
    eng.voice_doorbell = voice
    for n in ("voice_dev", "kitchen"):
        await eng.on_result(n, "event,startup,55,eu,device=sunton,fw=1")
    await eng.consider_doorbell("binary_sensor.doorbell", "off", "on")
    await asyncio.sleep(0)
    assert rang == [["voice-left", "voice_dev"]]
    eng._now = lambda: WHEN                                   # by day nobody is skipped
    await eng.consider_doorbell("binary_sensor.doorbell", "off", "on")
    await asyncio.sleep(0)
    assert rang[1] == []
    await eng.consider_doorbell("binary_sensor.doorbell", "on", "on")      # no ring: nothing
    await asyncio.sleep(0)
    assert len(rang) == 2


def test_the_house_night_and_quiet_devices_come_from_the_voice_config(tmp_path):
    from homespeak.screens.engine import _house
    assert _house(tmp_path) == {"night": ("21:00", "07:00"), "night_min": (1260, 420), "quiet": set(), "tz": "UTC"}
    (tmp_path / "voice").mkdir()
    (tmp_path / "voice" / "voice.yaml").write_text("night: { start: 22:30, end: '06:45' }\n")   # YAML's 1350
    assert _house(tmp_path)["night"] == ("22:30", "06:45")
    (tmp_path / "voice" / "voice.yaml").write_text("night: { start: 'late', end: '07:00' }\n")
    (tmp_path / "devices.yaml").write_text(yaml.safe_dump({"devices": {
        "screen-left": {"capabilities": ["display"], "quiet": "always"}, "voice-mac": {"quiet": "silent"},
        "bedside": {"capabilities": ["voice", "display"], "voice_id": "nightstand-123456", "quiet": "always"}}}))
    assert _house(tmp_path) == {"night": ("21:00", "07:00"), "night_min": (1260, 420), "tz": "UTC",
                                "quiet": {"screen-left", "bedside", "nightstand-123456"}}


def test_the_house_timezone_expands_env_like_the_voice_engine(tmp_path, monkeypatch):
    from homespeak.screens.engine import _house
    (tmp_path / "voice").mkdir()
    (tmp_path / "voice" / "voice.yaml").write_text("timezone: ${TZ:-America/Los_Angeles}\n")
    monkeypatch.delenv("TZ", raising=False)
    assert _house(tmp_path)["tz"] == "America/Los_Angeles"               # the default, not UTC (#109's regression)
    monkeypatch.setenv("TZ", "Europe/Paris")
    assert _house(tmp_path)["tz"] == "Europe/Paris"


def test_the_night_chip_key_fits_the_api_and_equal_night_ends_are_no_night(tmp_path):
    from homespeak.events import parse_event
    from homespeak.screens.engine import _night_key
    assert _night_key("voice_dev") == "doorbell-night:voice_dev"
    long = "n" * 64
    key = _night_key(long)
    assert len(key) <= 64 and key != _night_key("m" * 64)
    assert parse_event({"title": "x", "dedupe": key}, "", 0).dedupe == key
    # night: 07:00 to 07:00 is no night for the voice engine (sounds/wake.py is_night), so none here either
    (tmp_path / "voice").mkdir()
    (tmp_path / "voice" / "voice.yaml").write_text("night: { start: '07:00', end: '07:00' }\n")
    (tmp_path / "devices.yaml").write_text(yaml.safe_dump({"devices": {
        "voice-left": {"capabilities": ["voice"], "screen": "voice_dev", "quiet": "always"}}}))
    eng, _ = engine(tmp_path, sample(), now=NIGHT)
    assert not eng.quiet_now("voice_dev", eng.docs["voice_dev"])


async def test_the_doorbell_night_is_the_houses_time_zone_not_the_screens(tmp_path):
    """voice.yaml's timezone decides the night; a screen left on UTC doesn't move it."""
    (tmp_path / "voice").mkdir()
    (tmp_path / "voice" / "voice.yaml").write_text("timezone: America/Los_Angeles\n")      # night 21:00 to 07:00
    (tmp_path / "devices.yaml").write_text(yaml.safe_dump({"devices": {
        "voice-left": {"capabilities": ["voice"], "screen": "voice_dev", "quiet": "always"}}}))
    doc = sample()                                      # time_zone UTC
    doc["pages"][2]["popup"] = "always"
    eleven_pm_la = datetime(2026, 12, 15, 7, 0, tzinfo=timezone.utc)   # 07:00 UTC is 23:00 the night before in LA
    eng, _ = engine(tmp_path, doc, now=eleven_pm_la)
    posted = []

    async def post(ev, reach=None):
        posted.append(ev)
    eng.post_event = post
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    await eng.consider_doorbell("binary_sensor.doorbell", "off", "on")
    assert eng.live["voice_dev"]["page"] != "door" and len(posted) == 1
    # the chip stays until 4 h after 07:00 in LA (15:00 UTC); the ring time is the screen's (UTC)
    assert posted[0]["expires_at"].startswith("2026-12-15T11:00:00-08:00")
    assert posted[0]["title"] == "Door rang 7:00 AM"


async def test_navigation_opens_the_thermostat(tmp_path):
    eng, bus = engine(tmp_path, sample())
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    bus.out.clear()
    await eng.on_result("voice_dev", "event,buttonPress2,navigate.climate,button")
    assert any(str(p).startswith("pageType~cardThermo") for _, p in bus.out)
    assert eng.status()["screens"][0]["note"] == ""


async def test_mute_tile_asks_the_voice_engine_to_toggle(tmp_path):
    seen = []

    async def voice_mute(satellite, on):
        seen.append((satellite, on))

    eng, _bus = engine(tmp_path, sample())
    eng.voice_mute = voice_mute
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    await eng.on_result("voice_dev", "event,buttonPress2,switch.mic,button")
    assert seen == [("voice-left", None)]


# ---------------------------------------------------------------- importer
PANELS = """
nspanels:
  voice_dev:
    model: custom
    locale: en_US
    timeZone: America/Los_Angeles
    sleepTimeout: 15
    defaultCard: navigate.home
    defaultBackgroundColor: ha-dark
    cards:
      - key: home
        type: cardGrid
        title: Home
        entities:
          - {entity: light.lamp, name: Lamp}
          - {entity: switch.mic, name: Mute, icon: mdi:microphone-off}
      - key: climate
        type: cardThermo
        title: Climate
        entity: climate.bed
        supported_modes: [off, heat, cool]
      - key: door
        type: cardDoorbell
        title: Door
        doorbell: binary_sensor.doorbell
        camera: camera.front
        timeout: 30
        popup: quietHours
        quietStart: "22:00"
        quietEnd: "07:00"
      - key: lab
        type: cardData
        title: Lab
        layout: full
        sections:
          - {type: status, title: Status, entities: [{entity: binary_sensor.leak, name: Leak}]}
    hiddenCards: []
  porch:
    model: eu
    cards:
      - key: porch
        type: cardDoorbell
        title: Porch
        doorbell: event.porch_bell
        camera: camera.porch
        popup: never
  kitchen:
    model: eu
    cards:
      - key: kitchen
        type: cardGrid
        title: Kitchen
        entities: [{entity: light.kitchen, name: Kitchen}]
"""


def _panels(tmp_path, text=PANELS):
    path = tmp_path / "panels.yaml"
    path.write_text(text)
    devices = tmp_path / "panel_devices.yaml"
    devices.write_text("voice_dev: {host: 192.0.2.10, password: panel-admin-secret-xyz, board: sunton-4.3}\n"
                       "extra: kept\n")
    return path, devices


def test_import_keeps_custom_pages_and_drops_the_password_and_nspanel(tmp_path):
    panels, devices = _panels(tmp_path)
    out = tmp_path / "config"
    out.mkdir()
    (out / "devices.yaml").write_text("default_agent: default\nextra: kept\ndevices: {}\n")
    result = import_panels(panels, out, devices)
    assert result["imported"] == ["voice_dev", "porch"]
    assert any("kitchen" in line and "NSPanel" in line for line in result["skipped"])
    assert any("password" in line for line in result["warnings"])
    blob = "\n".join(p.read_text() for p in out.rglob("*") if p.is_file())
    assert "panel-admin-secret-xyz" not in blob
    doc = yaml.safe_load((out / "screens" / "voice_dev.yaml").read_text())
    assert doc["enabled"] is False and doc["default_page"] == "home" and doc["board"] == "sunton-4.3"
    assert doc["time_zone"] == "America/Los_Angeles" and doc["sleep_timeout"] == 15
    home = next(p for p in doc["pages"] if p["id"] == "home")
    assert home["items"][1]["action"] == "mute"
    door = next(p for p in doc["pages"] if p["type"] == "doorbell")
    assert door["popup"] == "quietHours" and door["quiet_start"] == "22:00" and door["quiet_end"] == "07:00"
    devs = yaml.safe_load((out / "devices.yaml").read_text())
    assert "display" in devs["devices"]["voice_dev"]["capabilities"]
    assert devs["extra"] == "kept"


def test_include_imports_an_nspanel_and_media_is_rejected(tmp_path):
    panels, devices = _panels(tmp_path)
    out = tmp_path / "with-kitchen"
    result = import_panels(panels, out, devices, include=["kitchen"])
    assert "kitchen" in result["imported"]
    assert (out / "screens" / "kitchen.yaml").read_text()
    media = tmp_path / "media.yaml"
    media.write_text("nspanels:\n  media:\n    model: custom\n    cards:\n      - {type: cardMedia, title: Media, key: media}\n")
    with pytest.raises(ScreenImportError, match="media"):
        import_panels(media, tmp_path / "media-out")


def test_cli_import_screens_and_check(tmp_path, monkeypatch, capsys):
    panels, devices = _panels(tmp_path)
    out = tmp_path / "config"
    shutil.copytree(ROOT / "config.example", out)
    main(["import-screens", "--panels", str(panels), "--devices", str(devices), "--out", str(out)])
    text = capsys.readouterr().out
    assert "voice_dev" in text and "enabled: false" in text and "panel-admin-secret-xyz" not in text
    monkeypatch.setenv("HOMESPEAK_CONFIG", str(out))
    monkeypatch.setenv("HA_URL", "http://x")
    main(["check"])
    assert "voice_dev" in capsys.readouterr().out
    (out / "screens" / "voice_dev.yaml").write_text("enabled: false\npages: [{id: home, type: grid, items: []}]\n")
    with pytest.raises(SystemExit, match="screens:"):
        main(["check"])


# ---------------------------------------------------------------- web API
def _free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@pytest.fixture
async def screen_api(tmp_path, aiohttp_client, monkeypatch):
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path / "data"))
    cfg = tmp_path / "config"
    import_voice(HOUSE, cfg, env=LIVE_ENV)
    port = _free_port()
    monkeypatch.setenv("HOMESPEAK_SCREENS_PORT", str(port))
    monkeypatch.setattr("homespeak.core.web.read_token", lambda: "tok")
    eng = ScreenEngine(cfg, bus=MemoryBus(), now=lambda: WHEN)
    eng.load()
    control = Control(eng, token="tok")
    runner = await control.start(connect_mqtt=False, connect_ha=False)
    screens_token = "screens-token-for-tests-0123456789"
    agents_token = "agents-token-for-tests-0123456789"
    full_token = "agent-token-for-tests-0123456789"
    secrets = Secrets(tmp_path / "data" / "secrets.yaml", env={
        "ADMIN_PASSWORD": "pw",
        "API_TOKENS": ",".join([
            f"bot={hash_token(full_token)}",
            f"viewer={hash_token(screens_token)}:screens",
            f"editor={hash_token(agents_token)}:agents",
        ]),
    })
    core = Core(Store(cfg), secrets, Sessions(tmp_path / "data" / "key", lambda: secrets.get("ADMIN_PASSWORD")),
                screens_url=f"http://127.0.0.1:{port}")
    client = await aiohttp_client(core.app())
    client.cfg = cfg
    client.eng = eng
    client.bus = eng.bus
    client.runner = runner
    client.screens_token = screens_token
    client.agents_token = agents_token
    client.full_token = full_token
    try:
        yield client
    finally:
        await runner.cleanup()


async def signin(client):
    r = await client.post("/api/login", json={"password": "pw"}, headers=H)
    assert r.status == 200
    return {**H, "X-CSRF-Token": (await r.json())["csrf"]}


async def test_screen_api_save_is_checked_backed_up_and_can_dry_run(screen_api):
    c = screen_api
    headers = await signin(c)
    assert (await c.get("/api/screens", headers=headers)).status == 200
    doc = sample(enabled=False)
    r = await c.put("/api/screens/voice_dev", json={"doc": doc}, headers=headers)
    body = await r.json()
    assert r.status == 200 and body["saved"]["files"] == ["screens/voice_dev.yaml"]
    assert "reload" not in body and body["screens"]["ok"] is True
    assert c.eng.docs["voice_dev"]["enabled"] is False

    before = (c.cfg / "screens" / "voice_dev.yaml").read_text()
    history_before = list((c.cfg / ".history").glob("*.json"))
    bad = json.loads(json.dumps(doc))
    bad["pages"][0]["items"][0]["entity"] = "not an entity"
    r = await c.post("/api/screens/voice_dev/validate", json={"doc": bad}, headers=headers)
    assert r.status == 422 and "entity" in (await r.json())["error"]
    r = await c.put("/api/screens/voice_dev?dry_run=1", json={"doc": bad, "dry_run": True}, headers=headers)
    assert r.status == 422
    assert (c.cfg / "screens" / "voice_dev.yaml").read_text() == before
    assert list((c.cfg / ".history").glob("*.json")) == history_before

    good = json.loads(json.dumps(doc))
    good["pages"][0]["title"] = "Hall"
    r = await c.put("/api/screens/voice_dev/pages", json={"pages": good["pages"], "dry_run": True}, headers=headers)
    assert r.status == 200 and (await r.json())["dry_run"] is True
    assert (c.cfg / "screens" / "voice_dev.yaml").read_text() == before

    r = await c.put("/api/screens/voice_dev/pages", json={"pages": good["pages"]}, headers=headers)
    assert r.status == 200
    saved = (c.cfg / "screens" / "voice_dev.yaml").read_text()
    assert "Hall" in saved and saved != before
    saved_versions = sorted((c.cfg / ".history").glob("*.json"))
    hist = json.loads(saved_versions[-1].read_text())
    assert "Hall" in hist["after"]["screens/voice_dev.yaml"]
    assert "Home" in hist["before"]["screens/voice_dev.yaml"]
    first = json.loads(saved_versions[0].read_text())
    r = await c.post(f"/api/history/{first['id']}/restore", headers=headers)
    assert r.status == 200 and "reload" not in await r.json()
    assert "Hall" not in (c.cfg / "screens" / "voice_dev.yaml").read_text()

    r = await c.put("/api/screens/voice_dev/settings", json={"settings": {"sleep_timeout": 40, "paired_voice": "voice-left"}}, headers=headers)
    assert r.status == 200
    assert yaml.safe_load((c.cfg / "screens" / "voice_dev.yaml").read_text())["sleep_timeout"] == 40

    r = await c.post("/api/screens/voice_dev/preview", json={"page": "home", "doc": doc}, headers=headers)
    preview = await r.json()
    assert r.status == 200 and any(m.startswith("entityUpd~") for m in preview["messages"])
    assert upd(preview["messages"])[0] == "Home"

    # a page whose type changed keeps its id; it saves only in the new type's shape
    retyped = json.loads(json.dumps(doc))
    retyped["pages"][1] = {"id": "climate", "type": "grid", "title": "Climate", "items": [{"entity": "climate.bed"}],
                           "entity": "climate.bed", "modes": ["off"]}
    for path, body in (("/api/screens/voice_dev", {"doc": retyped}),
                       ("/api/screens/voice_dev/pages", {"pages": retyped["pages"]})):
        r = await c.put(path, json=body, headers=headers)
        assert r.status == 422 and "grid page, which has no entity, modes" in (await r.json())["error"]
    r = await c.post("/api/screens/voice_dev/preview", json={"page": "climate", "doc": retyped}, headers=headers)
    assert r.status == 422
    del retyped["pages"][1]["entity"], retyped["pages"][1]["modes"]
    r = await c.put("/api/screens/voice_dev/pages", json={"pages": retyped["pages"]}, headers=headers)
    assert r.status == 200
    saved_pages = yaml.safe_load((c.cfg / "screens" / "voice_dev.yaml").read_text())["pages"]
    assert saved_pages[1] == {"id": "climate", "type": "grid", "title": "Climate", "hidden": False,
                              "items": [{"entity": "climate.bed"}]}
    r = await c.put("/api/screens/voice_dev/pages", json={"pages": doc["pages"]}, headers=headers)
    assert r.status == 200

    r = await c.post("/api/screens/voice_dev/show", json={"page": "home"}, headers=headers)
    assert r.status == 422 and "disabled" in (await r.json())["error"]
    r = await c.put("/api/screens/voice_dev/settings", json={"settings": {"enabled": True}}, headers=headers)
    assert r.status == 200
    c.bus.out.clear()
    r = await c.post("/api/screens/voice_dev/show", json={"page": "home"}, headers=headers)
    assert r.status == 200 and c.bus.out
    r = await c.post("/api/screens/voice_dev/ring", headers=headers)
    assert r.status == 200 and any("cardDoorbell" in str(p) for _, p in c.bus.out)


async def test_screen_token_scope_and_the_page_assets(screen_api):
    c = screen_api
    doc = sample(enabled=False)
    headers = await signin(c)
    assert (await c.put("/api/screens/voice_dev", json={"doc": doc}, headers=headers)).status == 200
    viewer = {"Authorization": f"Bearer {c.screens_token}"}
    editor = {"Authorization": f"Bearer {c.agents_token}"}
    full = {"Authorization": f"Bearer {c.full_token}"}
    assert (await c.get("/api/screens", headers=viewer)).status == 200
    assert (await c.get("/api/screens/voice_dev/pages", headers=viewer)).status == 200
    assert (await c.get("/api/devices", headers=viewer)).status == 200
    assert (await c.put("/api/devices/voice-jordan/agent", json={"agent": "default"}, headers=viewer)).status == 403
    assert (await c.get("/api/settings/secrets", headers=viewer)).status == 403
    assert (await c.get("/api/agents", headers=viewer)).status == 403
    assert (await c.get("/api/screens", headers=editor)).status == 403
    assert (await c.get("/api/agents", headers=editor)).status == 200
    assert (await c.get("/api/screens", headers=full)).status == 200
    assert (await c.get("/api/agents", headers=full)).status == 200

    r = await c.get("/signin")
    assert "wasm-unsafe-eval" in r.headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    index = await (await c.get("/", headers=headers, allow_redirects=False)).text()
    assert "Devices" in index and 'data-tab="screens"' not in index
    assert "devices.js" in await (await c.get("/ui/app.js")).text()
    script = await (await c.get("/ui/screens.js")).text()
    assert "mountScreenDesigner" in script and "mountScreens" in script and "doorbell" in script and "nightstand-ui.js" in script
    wasm = await c.get("/ui/preview/nightstand-ui-800x480.wasm")
    assert wasm.status == 200 and len(await wasm.read()) > 1000
    assert (await c.get("/ui/preview/nightstand-ui.js")).status == 200
    assert (await c.get("/ui/preview/fonts/roboto_regular.ttf")).status == 200


# ---------------------------------------------------------------- expanded protocol 1.0 rendering
def test_card_entities_switches_shutters_buttons_and_popups():
    from homespeak.screens.protocol import glyph
    from homespeak.screens.render import light_detail, shutter_detail

    doc = validate("voice_dev", {
        "enabled": True, "topic": "voice_dev", "time_zone": "UTC", "default_page": "controls",
        "pages": [
            {"id": "controls", "type": "entities", "title": "Controls", "items": [
                {"entity": "light.lamp", "name": "Lamp"},
                {"entity": "switch.fan_plug", "name": "Plug"},
                {"entity": "cover.blinds", "name": "Blinds"},
                {"entity": "script.goodnight", "name": "Goodnight"},
            ]},
            {"id": "other", "type": "grid", "title": "Other", "items": [
                {"entity": "sensor.temp", "name": "Temp"},
                {"entity": "delete"},
                {"entity": "navigate.controls", "name": "Back"},
            ]},
        ],
    })
    states = {
        "light.lamp": {"state": "on", "attributes": {"brightness": 128}},
        "switch.fan_plug": {"state": "off", "attributes": {}},
        "cover.blinds": {"state": "open", "attributes": {"current_position": 60, "supported_features": 1 | 2 | 8}},
        "sensor.temp": {"state": "72", "attributes": {"unit_of_measurement": "°F"}},
    }
    frame = render(doc, "controls", states.get, WHEN)
    fields = upd(frame.messages)
    # Prev and next nav buttons carry clean-room PUA chevron glyphs (not blank).
    assert fields[3] == glyph("chevron-left") and fields[3] != ""
    assert fields[9] == glyph("chevron-right") and fields[9] != ""
    items = [fields[13 + i * 6:13 + (i + 1) * 6] for i in range(4)]
    assert items[0][0] == "light" and items[0][5] == "1" and items[0][2] == glyph("lightbulb")
    assert items[1][0] == "switch" and items[1][5] == "0" and items[1][2] == glyph("light-switch")
    shutter_parts = items[2][5].split("|")
    assert len(shutter_parts) == 6
    assert all(p != "" for p in shutter_parts[:3])
    assert shutter_parts[3:] == ["enable", "enable", "enable"]
    assert items[3][0] == "button" and items[3][4] == "Goodnight" and items[3][5] == "Goodnight"

    # cardGrid places sensor value in the icon text slot when no icon is set, and keeps delete blank.
    grid_fields = upd(render(doc, "other", states.get, WHEN).messages)
    grid_items = [grid_fields[13 + i * 6:13 + (i + 1) * 6] for i in range(3)]
    assert grid_items[0][0] == "text" and grid_items[0][2] == "72 °F"
    assert grid_items[1] == ["delete", "", "", "", "", ""]
    assert grid_items[2][0] == "button" and grid_items[2][1] == "navigate.controls" and grid_items[2][4] == "Back"

    # cardGrid2 when > 6 items.
    big = validate("voice_dev", {"pages": [{"id": "g", "type": "grid", "title": "G", "items": [
        {"entity": f"light.l{i}", "name": f"L{i}"} for i in range(7)
    ]}]})
    assert any(m == "pageType~cardGrid2" for m in render(big, "g", lambda _e: None, WHEN).messages)

    # popupLight and popupShutter details carry non-empty glyphs and field counts.
    ld = light_detail("light.lamp", states.get)
    assert len(ld) == 11 and ld[3] == "1" and ld[4] == "50"
    sd = shutter_detail("cover.blinds", states.get)
    assert len(sd) == 19 and sd[1] == "60" and sd[2] == "60%"
    assert all(sd[k] != "" for k in (4, 5, 6, 7))
    assert sd[8:11] == ["enable", "enable", "enable"]


def test_thermo_fahrenheit_dual_setpoint_and_unit_system_fallback():
    doc = validate("voice_dev", sample())
    # Explicit "°F" attribute (starts with "°", not "F") + dual setpoint.
    f_states = {"climate.bed": {"state": "heat_cool", "attributes": {
        "temperature_unit": "°F", "current_temperature": 71,
        "target_temp_low": 68, "target_temp_high": 74, "hvac_action": "idle",
    }}}
    fields = upd(render(doc, "climate", f_states.get, WHEN).messages)
    assert len(fields) == 58
    assert fields[14] == "71 °F"
    assert fields[15] == "740"       # target high * 10
    assert fields[17] == "500"       # min 50°F
    assert fields[18] == "900"       # max 90°F
    assert fields[56] == "680"       # target2 low * 10
    # Mode icons are non-empty PUA glyphs.
    assert fields[20] != "" and fields[24] != "" and fields[28] != ""

    # HA unit_system fallback when entity omits temperature_unit.
    no_unit = {"climate.bed": {"state": "heat", "attributes": {"current_temperature": 70, "temperature": 72}}}
    fields_sys = upd(render(doc, "climate", no_unit.get, WHEN, unit_system="°F").messages)
    assert fields_sys[14] == "70 °F" and fields_sys[15] == "720" and fields_sys[17] == "500" and fields_sys[18] == "900"


def test_card_data_all_five_sections_templates_and_trend_index():
    doc = validate("voice_dev", {
        "pages": [{
            "id": "dash", "type": "data", "title": "Dash", "layout": "grid",
            "sections": [
                {"type": "stats", "title": "Stats", "summary": "{{ states('sensor.note') }} {{ ignored }}", "entities": [
                    {"entity": "sensor.cpu", "name": "CPU", "thresholds": {"warning": 70, "critical": 90}},
                    {"entity": "sensor.mem", "name": "RAM", "trend": True, "sub": "of {{ states('sensor.ram_max') }}"},
                ]},
                {"type": "gauge", "title": "Power", "entities": [
                    {"entity": "sensor.watts", "name": "Load", "min": 0, "max": 1000, "unit": "W"},
                ]},
                {"type": "alerts", "title": "Alerts", "rules": [
                    {"entity": "binary_sensor.leak", "state": "on", "severity": "critical", "title": "Leak"},
                    {"entity": "binary_sensor.ok", "state": "on", "severity": "warning", "title": "Quiet"},
                ], "footer": ["Checked {{ states('sensor.note') }}"]},
                {"type": "trend", "title": "Net", "entity": "sensor.net", "name": "Mbps"},
            ],
        }],
    })
    states = {
        "sensor.note": {"state": "ok", "attributes": {}},
        "sensor.cpu": {"state": "92", "attributes": {"unit_of_measurement": "%"}},
        "sensor.mem": {"state": "64", "attributes": {"unit_of_measurement": "%"}},
        "sensor.ram_max": {"state": "32G", "attributes": {}},
        "sensor.watts": {"state": "250", "attributes": {}},
        "binary_sensor.leak": {"state": "on", "attributes": {}},
        "binary_sensor.ok": {"state": "off", "attributes": {}},
        "sensor.net": {"state": "120", "attributes": {"unit_of_measurement": "Mbps"}},
    }
    frame = render(doc, "dash", states.get, WHEN)
    header = upd(frame.messages)
    assert header[16] == "1" and header[17] == "3"  # 1 active critical alert in problem badge
    secs = [split_tilde(m) for m in frame.messages if m.startswith("sectionUpd~")]
    assert len(secs) == 4
    assert secs[0][3] == "Stats" and secs[0][4] == "ok"  # template replaced, other Jinja stripped
    assert "of 32G" in secs[0]
    assert "250" in secs[1]             # gauge permille 250/1000 = 250
    assert "critical" in secs[2] and "Quiet" not in secs[2] and "Checked ok" in secs[2]
    assert secs[3][2] == "trend" and "120" in secs[3]
    trends = [split_tilde(m) for m in frame.messages if m.startswith("trendUpd~")]
    # Stats section trend is on item index 1 (sensor.mem), not 0!
    assert any(t[1] == "0" and t[2] == "1" and t[4] == "64" for t in trends)
    assert any(t[1] == "3" and t[2] == "0" and t[4] == "120" for t in trends)
    assert {"sensor.note", "sensor.ram_max", "sensor.net", "binary_sensor.leak"} <= frame.entities


def test_screensaver_no_duplicate_clock_unordered_brightness_and_now_utc():
    from zoneinfo import ZoneInfo

    doc = validate("voice_dev", {
        "time_zone": "America/Los_Angeles",
        "screensaver": {"enabled": True},
        "sleep_brightness": [{"time": "22:00", "value": 5}, {"time": "07:00", "value": 80}],
        "screen_brightness": "input_number.day_bri",
        "pages": [{"id": "home", "type": "grid", "title": "Home", "items": [{"entity": "light.a"}]}],
    })
    # At 03:00 PST (11:00 UTC), unordered schedule [22:00->5, 07:00->80] must pick 5 (latest wall-clock).
    at_3am_pst = datetime(2026, 12, 14, 11, 0, tzinfo=timezone.utc)
    frame = render(doc, "screensaver", lambda e: {"state": "75"} if e == "input_number.day_bri" else None, at_3am_pst)
    assert sum(1 for m in frame.messages if m.startswith("time~")) == 1
    assert sum(1 for m in frame.messages if m.startswith("date~")) == 1
    assert frame.messages[0].startswith("dimmode~5~75~")
    assert "input_number.day_bri" in frame.entities
    assert "light.a" not in frame.entities

    # now=None uses UTC before converting to screen TZ (not double-shifted).
    live_frame = render(doc, "screensaver", lambda _e: None)
    expected_hm = datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%H:%M")
    time_line = next(m for m in live_frame.messages if m.startswith("time~"))
    assert expected_hm in time_line


# ---------------------------------------------------------------- expanded engine, streaming, lifecycle
async def test_screensaver_wake_with_empty_default_page_and_doorbell_return_cleared(tmp_path):
    doc = sample()
    doc["screensaver"] = {"enabled": True}
    doc["default_page"] = ""
    eng, bus = engine(tmp_path, doc)
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    assert eng.live["voice_dev"]["page"] == "screensaver"
    await eng.on_result("voice_dev", "event,buttonPress2,screensaver,bExit,1")
    assert eng.live["voice_dev"]["page"] == "home"

    # Navigate to climate, ring doorbell, exit back to climate (clears doorbell_from), sleep, wake -> home.
    await eng.on_result("voice_dev", "event,buttonPress2,navigate.climate,button")
    assert eng.live["voice_dev"]["page"] == "climate"
    await eng.ring("voice_dev")
    assert eng.live["voice_dev"]["page"] == "door"
    assert eng.live["voice_dev"]["doorbell_from"] == "climate"
    await eng.on_result("voice_dev", "event,buttonPress2,cardDoorbell,bExit")
    assert eng.live["voice_dev"]["page"] == "climate"
    assert eng.live["voice_dev"]["doorbell_from"] == ""
    await eng.on_result("voice_dev", "event,sleepReached,climate")
    assert eng.live["voice_dev"]["page"] == "screensaver"
    await eng.on_result("voice_dev", "event,buttonPress2,screensaver,bExit,1")
    assert eng.live["voice_dev"]["page"] == "home"


async def test_frame_dedup_bypass_on_reboot_render_current_reload_and_dropped_bus(tmp_path):
    from homespeak.screens.engine import NullBus

    eng, bus = engine(tmp_path, sample())
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    first = len(bus.out)
    # Panel reboots within same minute -> must resend!
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    assert len(bus.out) == first * 2
    # Closing popup sends renderCurrentPage -> must resend!
    await eng.on_result("voice_dev", "event,renderCurrentPage")
    assert len(bus.out) == first * 3
    # Reload -> must resend!
    await eng.reload()
    assert len(bus.out) == first * 4

    # Dropped publish (NullBus / disconnected MqttBus) must NEVER populate _last cache.
    eng.bus = NullBus()
    eng._last.clear()
    await eng.show("voice_dev", "climate")
    assert "voice_dev" not in eng._last
    eng.bus = bus
    bus.out.clear()
    await eng.show("voice_dev", "climate")
    assert len(bus.out) > 0


async def test_tick_clock_and_screensaver_ignores_unrelated_ha_events(tmp_path):
    doc = sample()
    doc["screensaver"] = {"enabled": True}
    doc["sleep_brightness"] = "input_number.night_dim"
    ha = HA({"input_number.night_dim": {"state": "10", "attributes": {}},
             "light.lamp": {"state": "off", "attributes": {}}})
    clock = [WHEN]
    write_screen(tmp_path, doc)
    bus = MemoryBus()
    eng = ScreenEngine(tmp_path, ha=ha, bus=bus, now=lambda: clock[0])
    eng.load()
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    assert eng.live["voice_dev"]["page"] == "screensaver"
    bus.out.clear()

    # Unrelated light event does not re-render screensaver.
    ha.states["light.lamp"]["state"] = "on"
    await eng.on_ha("light.lamp", "off", "on")
    assert bus.out == []

    # Brightness entity change DOES update screensaver.
    ha.states["input_number.night_dim"]["state"] = "25"
    await eng.on_ha("input_number.night_dim", "10", "25")
    assert any(str(p).startswith("dimmode~25~") for _, p in bus.out)
    bus.out.clear()

    # Same minute tick publishes nothing; next minute tick publishes new clock.
    await eng.tick()
    assert bus.out == []
    clock[0] = datetime(2026, 12, 14, 12, 1, tzinfo=timezone.utc)
    await eng.tick()
    assert any(str(p) == "time~12:01~" for _, p in bus.out)


async def test_reload_handles_deleted_page_and_enables_online_screen(tmp_path):
    eng, bus = engine(tmp_path, sample(enabled=False))
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    assert bus.out == [] and eng.live["voice_dev"]["online"] is True

    # Enable screen and reload -> pushes startup page automatically!
    write_screen(tmp_path, sample(enabled=True))
    await eng.reload()
    assert eng.live["voice_dev"]["page"] == "home"
    assert any("cardGrid" in str(p) for _, p in bus.out)

    # Navigate to climate, then delete climate page and reload -> falls back cleanly, no KeyError.
    await eng.on_result("voice_dev", "event,buttonPress2,navigate.climate,button")
    assert eng.live["voice_dev"]["page"] == "climate"
    shrunk = sample(enabled=True)
    shrunk["pages"] = [p for p in shrunk["pages"] if p["id"] != "climate"]
    write_screen(tmp_path, shrunk)
    bus.out.clear()
    await eng.reload()
    assert eng.live["voice_dev"]["page"] == "home"
    assert any("cardGrid" in str(p) for _, p in bus.out)


async def test_an_open_light_detail_follows_its_light_on_1_0(tmp_path):
    ha = HA({"light.lamp": {"state": "off", "attributes": {}}})
    eng, bus = engine(tmp_path, sample(), ha=ha)
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    await eng.on_result("voice_dev", "event,pageOpenDetail,popupLight,light.lamp")
    details = [p for _, p in bus.out if p.startswith("entityUpdateDetail~light.lamp~")]
    assert split_tilde(details[-1])[4:6] == ["0", "disable"]

    bus.out.clear()
    ha.states["light.lamp"] = {"state": "on", "attributes": {"brightness": 255}}
    await eng.on_ha("light.lamp", "off", "on")
    details = [p for _, p in bus.out if p.startswith("entityUpdateDetail~light.lamp~")]
    assert len(details) == 1 and split_tilde(details[0])[4:6] == ["1", "100"]

    # Closed (renderCurrentPage, or bExit and a page): no more details for it.
    await eng.on_result("voice_dev", "event,renderCurrentPage")
    bus.out.clear()
    ha.states["light.lamp"] = {"state": "off", "attributes": {}}
    await eng.on_ha("light.lamp", "on", "off")
    assert not any(p.startswith("entityUpdateDetail") for _, p in bus.out)


async def test_disabled_screen_isolation_across_all_events(tmp_path):
    ha = HA({"light.lamp": {"state": "on", "attributes": {}}})
    eng, bus = engine(tmp_path, sample(enabled=False), ha=ha)
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    for ev in (
        "event,buttonPress2,light.lamp,button",
        "event,pageOpenDetail,popupLight,light.lamp",
        "event,sleepReached,home",
        "event,renderCurrentPage",
    ):
        await eng.on_result("voice_dev", ev)
    await eng.on_ha("binary_sensor.doorbell", "off", "on")
    await eng.consider_doorbell("binary_sensor.doorbell", "off", "on")
    await eng.reload()
    await eng.tick()
    assert bus.out == [] and ha.calls == []
    with pytest.raises(ScreenError, match="disabled"):
        await eng.ring("voice_dev")


async def test_event_doorbell_popup_never_and_all_service_calls(tmp_path):
    doc = sample()
    doc["pages"][2]["doorbell"] = "event.porch"
    doc["pages"][2]["popup"] = "always"
    ha = HA({
        "light.lamp": {"state": "off", "attributes": {}},
        "switch.plug": {"state": "on", "attributes": {}},
        "input_boolean.flag": {"state": "off", "attributes": {}},
        "cover.shade": {"state": "open", "attributes": {}},
    })
    eng, bus = engine(tmp_path, doc, ha=ha)
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    bus.out.clear()
    # Stale event (>120s old) does not ring.
    await eng.consider_doorbell("event.porch", None, "2026-12-14T11:55:00Z")
    assert bus.out == []
    # Recent event rings.
    await eng.consider_doorbell("event.porch", "2026-12-14T11:55:00Z", "2026-12-14T11:59:30Z")
    assert any("cardDoorbell" in str(p) for _, p in bus.out)

    # popup: never suppresses ring.
    doc["pages"][2]["popup"] = "never"
    write_screen(tmp_path, doc)
    eng.load()
    bus.out.clear()
    await eng.consider_doorbell("event.porch", "2026-12-14T11:59:30Z", "2026-12-14T11:59:50Z")
    assert bus.out == []

    # Exercise all _service_call paths.
    events = [
        ("event,buttonPress2,light.lamp,OnOff,1", ("light", "turn_on", {})),
        ("event,buttonPress2,light.lamp,brightnessSlider,80", ("light", "turn_on", {"brightness_pct": 80})),
        ("event,buttonPress2,switch.plug,OnOff,0", ("switch", "turn_off", {})),
        ("event,buttonPress2,input_boolean.flag,button", ("input_boolean", "turn_on", {})),
        ("event,buttonPress2,cover.shade,up", ("cover", "open_cover", {})),
        ("event,buttonPress2,cover.shade,stop", ("cover", "stop_cover", {})),
        ("event,buttonPress2,cover.shade,down", ("cover", "close_cover", {})),
        ("event,buttonPress2,cover.shade,button", ("cover", "close_cover", {})),
        ("event,buttonPress2,cover.shade,positionSlider,45", ("cover", "set_cover_position", {"position": 45})),
        ("event,buttonPress2,climate.bed,hvac_action,cool", ("climate", "set_hvac_mode", {"hvac_mode": "cool"})),
        ("event,buttonPress2,climate.bed,tempUpd,725", ("climate", "set_temperature", {"temperature": 72.5})),
        ("event,buttonPress2,climate.bed,tempUpdHighLow,740|680",
         ("climate", "set_temperature", {"target_temp_high": 74.0, "target_temp_low": 68.0})),
        ("event,buttonPress2,button.ping,button", ("button", "press", {})),
        ("event,buttonPress2,input_button.ping,button", ("input_button", "press", {})),
        ("event,buttonPress2,scene.movie,button", ("scene", "turn_on", {})),
        ("event,buttonPress2,script.night,button", ("script", "turn_on", {})),
    ]
    for ev, expected in events:
        await eng.on_result("voice_dev", ev)
        dom, svc, data, _target = ha.calls[-1]
        assert (dom, svc, data) == expected


async def test_doorbell_camera_streaming_and_frame_ack(tmp_path):
    import asyncio

    # Minimal valid baseline JPEG SOI + SOF0 + EOI (< 60 KB).
    fake_jpeg = b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00\xff\xd9"
    sent_ready = asyncio.Event()
    calls = []

    class CamHA(HA):
        async def camera_jpeg(self, entity_id):
            calls.append(entity_id)
            if len(calls) >= 2:
                sent_ready.set()
            return fake_jpeg

    eng, bus = engine(tmp_path, sample(), ha=CamHA({}))
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    bus.out.clear()
    await eng.ring("voice_dev")
    for _ in range(20):
        if any(t == "cmnd/voice_dev/Image" for t, _ in bus.out):
            break
        await asyncio.sleep(0.01)
    imgs = [p for t, p in bus.out if t == "cmnd/voice_dev/Image"]
    assert len(imgs) == 1 and imgs[0] == b"1\n" + fake_jpeg

    # Matching frameAck releases frame 2 immediately.
    await eng.on_result("voice_dev", "event,frameAck,1")
    await asyncio.wait_for(sent_ready.wait(), 1.0)
    await asyncio.sleep(0.02)
    imgs = [p for t, p in bus.out if t == "cmnd/voice_dev/Image"]
    assert len(imgs) >= 2 and imgs[1] == b"2\n" + fake_jpeg

    # Leaving doorbell page stops streaming cleanly.
    await eng.on_result("voice_dev", "event,buttonPress2,cardDoorbell,bExit")
    assert "voice_dev" not in eng._camera_tasks
    for task in eng.stop():
        try:
            await task
        except asyncio.CancelledError:
            pass


async def test_on_mqtt_survives_exceptions_and_ha_watch_filters_unwatched(tmp_path):
    import asyncio
    from types import SimpleNamespace

    class FailingHA(HA):
        async def call_service(self, domain, service, data, target):
            raise RuntimeError("HA down")

    doc = sample()
    doc["topic"] = "panel_topic"  # intentionally differs from screen name "voice_dev"
    eng, bus = engine(tmp_path, doc, ha=FailingHA({}))
    control = Control(eng, token="tok")

    # _by_topic ignores screen name when topic differs.
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    assert bus.out == []
    await eng.on_result("panel_topic", "event,startup,55,eu,device=sunton,fw=1")
    assert len(bus.out) > 0

    # _on_mqtt catches HA exceptions instead of crashing the MQTT loop.
    msg = SimpleNamespace(topic="tele/panel_topic/RESULT", payload=b"event,buttonPress2,light.lamp,button")
    await control._on_mqtt(msg)

    # _bind_ha watches only screen entities on a real HAClient and ignores unwatched HA events.
    from homespeak.voice.ha.client import HAClient

    seen = []

    async def spy_on_ha(entity, prev, cur):
        seen.append((entity, prev, cur))

    eng.on_ha = spy_on_ha
    real_ha = HAClient("http://ha.local:8123", "tok")
    control._ha_jobs = set()
    control._bind_ha(real_ha)
    assert real_ha._watch is not None
    assert "light.lamp" in real_ha._watch and "sensor.unrelated" not in real_ha._watch
    real_ha._handle({"type": "event", "event": {"event_type": "state_changed", "data": {
        "entity_id": "sensor.unrelated", "old_state": {"state": "1"}, "new_state": {"state": "2"},
    }}})
    real_ha._handle({"type": "event", "event": {"event_type": "state_changed", "data": {
        "entity_id": "light.lamp", "old_state": {"state": "off"}, "new_state": {"state": "on"},
    }}})
    # an entity registry change (a precision set in HA) is not a state change: no doorbell, no redraw from it
    real_ha._handle({"type": "event", "event": {"event_type": "entity_registry_updated", "data": {
        "action": "update", "entity_id": "light.lamp", "changes": {"options": {}}}}})
    await asyncio.sleep(0.02)
    assert seen == [("light.lamp", "off", "on")]


async def test_screen_mute_endpoint_calls_hub_apply_screen_mute(tmp_path, aiohttp_client):
    from types import SimpleNamespace
    from homespeak.voice.control import control_app

    calls = []

    class FakeHub:
        def __init__(self):
            self._screen_mute = {}

        async def apply_screen_mute(self, satellite, on):
            self._screen_mute[satellite] = on
            calls.append((satellite, on))

    server = SimpleNamespace(hub=FakeHub(), reload=None, status=lambda: {})
    app = control_app(server, lambda: None, "ctrl-tok")
    client = await aiohttp_client(app)
    r = await client.post("/screen-mute", json={"satellite": "voice-left", "state": True},
                          headers={"Authorization": "Bearer ctrl-tok"})
    assert r.status == 200 and calls == [("voice-left", True)]
    # state: None toggles off.
    r2 = await client.post("/screen-mute", json={"satellite": "voice-left", "state": None},
                           headers={"Authorization": "Bearer ctrl-tok"})
    assert r2.status == 200 and calls[-1] == ("voice-left", False)


# ---------------------------------------------------------------- expanded importer
def test_importer_edge_cases_idempotency_and_atomicity(tmp_path):
    panels = tmp_path / "panels.yaml"
    panels.write_text("""
nspanels:
  dev_one:
    model: custom
    defaultCard: navigate.HomePage
    defaultBackgroundColor: purple
    sleepBrightness:
      - {time: "22:00:00", value: 5}
      - {time: "07:00:00", value: 80}
    screensaver: {disable: true}
    cards:
      - key: HomePage
        type: cardEntities
        title: Main
        entities:
          - {entity: switch.tv_mute, name: TV Mute, icon: mdi:volume-off}
          - {entity: switch.voice_mic_mute, name: Mic Mute}
          - {entity: navigate.ExtraPage, name: Extra}
      - type: cardGrid
        title: Main
        entities: [{entity: light.a, name: A}]
      - key: bell
        type: cardDoorbell
        title: Bell
        doorbell: binary_sensor.bell
        camera: camera.bell
        popup: quietHours
        quietStart: 22:00
        quietEnd: 00:00
    hiddenCards:
      - key: ExtraPage
        type: cardGrid
        title: Main
        entities: [{entity: light.b, name: B}]
""")
    out = tmp_path / "cfg"
    res = import_panels(panels, out)
    assert res["imported"] == ["dev_one"]
    assert any("purple" in w for w in res["warnings"])
    doc = yaml.safe_load((out / "screens" / "dev_one.yaml").read_text())
    assert doc["default_page"] == "homepage"
    assert doc["screensaver"]["enabled"] is False
    assert doc["sleep_brightness"] == [{"time": "22:00", "value": 5}, {"time": "07:00", "value": 80}]
    # Duplicate titles/keys across cards + hiddenCards are unique and navigate. is slugified.
    ids = [p["id"] for p in doc["pages"]]
    assert len(ids) == len(set(ids))
    home = next(p for p in doc["pages"] if p["id"] == "homepage")
    assert "action" not in home["items"][0]           # TV mute is NOT hijacked as voice mute
    assert home["items"][1]["action"] == "mute"       # mic mute IS
    assert home["items"][2]["entity"] == "navigate.extrapage"
    bell = next(p for p in doc["pages"] if p["type"] == "doorbell")
    assert bell["quiet_start"] == "22:00" and bell["quiet_end"] == "00:00"

    # Idempotent re-run on disabled screen keeps identical file.
    first_text = (out / "screens" / "dev_one.yaml").read_text()
    import_panels(panels, out)
    assert (out / "screens" / "dev_one.yaml").read_text() == first_text

    # Re-run preserves an already-enabled screen without clobbering it back to enabled: false.
    doc["enabled"] = True
    doc["pages"][0]["title"] = "Edited"
    (out / "screens" / "dev_one.yaml").write_text(dump_screen(validate("dev_one", doc)))
    res2 = import_panels(panels, out)
    assert res2["imported"] == [] and any("already enabled" in w for w in res2["warnings"])
    after = yaml.safe_load((out / "screens" / "dev_one.yaml").read_text())
    assert after["enabled"] is True and after["pages"][0]["title"] == "Edited"

    # Atomicity: if panel #2 fails, panel #1 is not left on disk.
    bad_panels = tmp_path / "bad.yaml"
    bad_panels.write_text("""
nspanels:
  good_one:
    model: custom
    cards: [{key: h, type: cardGrid, title: H, entities: [{entity: light.a}]}]
  bad_two:
    model: custom
    cards: [{key: m, type: cardMedia, title: M}]
""")
    atomic_out = tmp_path / "atomic"
    with pytest.raises(ScreenImportError, match="bad_two"):
        import_panels(bad_panels, atomic_out)
    assert not (atomic_out / "screens" / "good_one.yaml").exists()


# ---------------------------------------------------------------- expanded API auth, validation, store, CLI
async def test_scope_isolation_history_restore_unchanged_save_and_errors(screen_api, monkeypatch):
    from homespeak.core.web import split_token_scope

    c = screen_api
    headers = await signin(c)
    doc = sample(enabled=False)

    # Create a screen save AND an agent save so both are in .history/.
    assert (await c.put("/api/screens/voice_dev", json={"doc": doc}, headers=headers)).status == 200
    a_resp = await c.get("/api/agents/default", headers=headers)
    a_doc = (await a_resp.json())["agent"]
    assert (await c.put("/api/agents/default", json={
        "settings": {**a_doc["settings"], "description": "updated desc"}, "persona": a_doc["persona"],
    }, headers=headers)).status == 200

    viewer = {"Authorization": f"Bearer {c.screens_token}"}
    editor = {"Authorization": f"Bearer {c.agents_token}"}

    # :agents token cannot read screen history (either with ?path=screens/, ?path=screens, or unfiltered).
    assert (await c.get("/api/history?path=screens/", headers=editor)).status == 403
    assert (await c.get("/api/history?path=screens", headers=editor)).status == 403
    ed_hist = (await (await c.get("/api/history", headers=editor)).json())["history"]
    assert ed_hist and all(not f.startswith("screens/") for row in ed_hist for f in row["files"])

    # :screens token cannot read agent history or /api/chat.
    assert (await c.get("/api/history?path=agents/", headers=viewer)).status == 403
    assert (await c.post("/api/chat", json={"text": "hi"}, headers=viewer)).status == 403
    vw_hist = (await (await c.get("/api/history", headers=viewer)).json())["history"]
    assert vw_hist and all(f.startswith("screens/") for row in vw_hist for f in row["files"])

    # Cross-scope restore is blocked in both directions.
    screen_hid = vw_hist[0]["id"]
    agent_hid = ed_hist[0]["id"]
    assert (await c.post(f"/api/history/{screen_hid}/restore", headers=editor)).status == 422
    assert (await c.post(f"/api/history/{agent_hid}/restore", headers=viewer)).status == 422

    # Unchanged screen save never calls reload_voice().
    voice_reloads = []
    # Reach the Core instance through router handler __self__.
    core_inst = next(r.handler.__self__ for r in c.app.router.routes() if hasattr(r.handler, "__self__"))

    async def spy_reload_voice():
        voice_reloads.append(1)
        return {"ok": True}

    monkeypatch.setattr(core_inst, "reload_voice", spy_reload_voice)
    r = await c.put("/api/screens/voice_dev", json={"doc": doc}, headers=headers)
    body = await r.json()
    assert r.status == 200 and body["saved"]["unchanged"] is True and "reload" not in body
    assert voice_reloads == []

    # Unauthenticated and missing-CSRF checks.
    assert (await c.put("/api/screens/voice_dev", json={"doc": doc}, headers=H)).status in (401, 403)
    assert (await c.post("/api/screens/voice_dev/ring", headers=H)).status == 403

    # Malformed JSON / non-object bodies return 400 (never 500).
    for path in ("/api/screens/voice_dev", "/api/screens/voice_dev/pages", "/api/screens/voice_dev/settings"):
        r = await c.put(path, data="not-json", headers={**headers, "Content-Type": "application/json"})
        assert r.status == 400
        r = await c.put(path, json=["not", "a", "dict"], headers=headers)
        assert r.status == 400
    assert (await c.post("/api/screens/voice_dev/preview", data="null",
                         headers={**headers, "Content-Type": "application/json"})).status == 400

    # Non-int timeouts, bools, malformed cardData rows return 422 (never 500).
    bad_timeout = json.loads(json.dumps(doc))
    bad_timeout["sleep_timeout"] = True
    assert (await c.put("/api/screens/voice_dev", json={"doc": bad_timeout}, headers=headers)).status == 422
    bad_db = json.loads(json.dumps(doc))
    bad_db["pages"][2]["timeout"] = "thirty"
    assert (await c.put("/api/screens/voice_dev", json={"doc": bad_db}, headers=headers)).status == 422
    bad_sec = json.loads(json.dumps(doc))
    bad_sec["pages"][3]["sections"][0]["entities"] = ["not-a-dict"]
    assert (await c.post("/api/screens/voice_dev/preview", json={"page": "lab", "doc": bad_sec}, headers=headers)).status == 422

    # Missing screen returns 404; invalid/traversal name returns 422 without reading files.
    assert (await c.get("/api/screens/missing_panel", headers=headers)).status == 404
    assert (await c.get("/api/screens/..%2Fdevices", headers=headers)).status in (400, 404, 422)
    with pytest.raises(ValueError, match="lowercase"):
        core_inst.store.screen("../devices")

    # Broken YAML file doesn't break GET /api/screens for valid screens.
    (c.cfg / "screens" / "broken.yaml").write_text(":::bad: [yaml")
    listing = await (await c.get("/api/screens", headers=headers)).json()
    assert any(row["name"] == "voice_dev" and "error" not in row for row in listing["screens"])
    assert any(row["name"] == "broken" and row.get("error") for row in listing["screens"])
    (c.cfg / "screens" / "broken.yaml").unlink()

    # Live preview proxies live HA state from screen engine when reachable.
    c.eng.ha = HA({"light.lamp": {"state": "on", "attributes": {}}})
    prev = await (await c.post("/api/screens/voice_dev/preview", json={"page": "home"}, headers=headers)).json()
    assert any("light~light.lamp~" in m and "~65504~" in m for m in prev["messages"])

    # Secret note distinguishes screen vs voice secrets.
    r_mqtt = await c.put("/api/settings/secrets/MQTT_HOST", json={"value": "mqtt.local"}, headers=headers)
    assert "screen engine" in (await r_mqtt.json())["note"]
    r_ha = await c.put("/api/settings/secrets/HA_TOKEN", json={"value": "tok"}, headers=headers)
    assert "voice engine" in (await r_ha.json())["note"]

    # Fail-closed split_token_scope + CLI --scope validation.
    h64 = "a" * 64
    assert split_token_scope(h64) == (h64, {"*"})
    assert split_token_scope(f"{h64}:screens") == (h64, {"screens"})
    assert split_token_scope(f"{h64}:") == (h64, set())
    assert split_token_scope(f"{h64}:screens+") == (h64, set())
    assert split_token_scope(f"{h64}:unknown") == (h64, set())
    for bad_scope in ("screen", "+", "screens+", "agents+bogus"):
        with pytest.raises(SystemExit, match="scope"):
            main(["api-token", "bot", "--scope", bad_scope])


def test_history_pruning_and_monotonic_ids(tmp_path, monkeypatch):
    import homespeak.core.store as store_mod

    cfg = tmp_path / "cfg"
    import_voice(HOUSE, cfg, env=LIVE_ENV)
    monkeypatch.setattr(store_mod, "HISTORY_KEEP", 5)
    st = Store(cfg)
    ids = []
    for i in range(8):
        entry = st.save_screen("voice_dev", sample(enabled=(i % 2 == 0)), "admin")
        ids.append(entry["id"])
    assert ids == sorted(ids) and len(set(ids)) == 8
    kept = sorted((cfg / ".history").glob("*.json"))
    assert len(kept) == 5



# ---------------------------------------------------------------- parity with the add-on's pages
def test_any_mdi_name_the_firmware_font_has_is_drawn():
    from homespeak.screens.protocol import glyph
    # MDI code point U+F0001+i is sent as U+E000+i
    assert glyph("mdi:lightbulb-group") == chr(0xF1253 - 0xF0001 + 0xE000)
    assert glyph("ceiling-light") == chr(0xF0769 - 0xF0001 + 0xE000)
    assert glyph("chevron-left") == chr(0xF0141 - 0xF0001 + 0xE000)
    assert glyph("mdi:not-an-icon") == ""


def test_add_on_date_patterns_become_strftime():
    from homespeak.screens.render import strftime_pattern
    assert strftime_pattern("EEEE, MMM dd") == "%A, %b %d"
    assert strftime_pattern("d MMMM yyyy") == "%-d %B %Y"
    assert strftime_pattern("%a %-d %b") == "%a %-d %b"
    assert strftime_pattern("EEE 'at' h:mm a") == "%a at %-I:%M %p"
    doc = validate("voice_dev", {**sample(), "date_format": "EEEE, MMM dd"})
    assert "date~Monday, Dec 14" in render(doc, "home", lambda _e: None, WHEN).messages


def test_hidden_pages_get_an_up_button_to_home_and_import_keeps_its_icon():
    from homespeak.screens.importer import panel_to_screen
    from homespeak.screens.protocol import glyph
    panel = {"cards": [{"type": "cardGrid", "title": "Office", "key": "home",
                        "entities": [{"entity": "navigate.lights", "name": "Lights"}]}],
             "hiddenCards": [{"type": "cardGrid", "title": "Lights", "key": "lights",
                              "entities": [{"entity": "light.a", "name": "A"}], "navItem1": {"icon": "mdi:home"}},
                             {"type": "cardEntities", "title": "Plain", "key": "plain",
                              "entities": [{"entity": "sensor.t", "name": "T"}]}],
             "defaultCard": "navigate.home"}
    doc = panel_to_screen("voice_dev", panel, {})
    assert doc["pages"][1]["up_icon"] == "mdi:home" and "up_icon" not in doc["pages"][2]
    f = upd(render(doc, "lights", lambda _e: None, WHEN).messages)
    assert f[1:7] == ["button", "navigate.home", glyph("home"), "65535", "", ""]
    assert f[7] == "delete"
    f = upd(render(doc, "plain", lambda _e: None, WHEN).messages)
    assert f[2:4] == ["navigate.home", glyph("arrow-up-bold")]
    # the home page itself: one page in the carousel, no arrows
    assert upd(render(doc, "home", lambda _e: None, WHEN).messages)[1] == "delete"


def test_hidden_data_page_gets_a_back_button_and_no_page_dots():
    """A dashboard page hidden from the carousel: its left nav goes back home, its right one is blank (the
    firmware draws that as a back tile), and it has no page dots: it is not one of the carousel's pages."""
    from homespeak.screens.protocol import glyph
    base = sample()
    lab = next(p for p in base["pages"] if p["id"] == "lab")
    pages = [*base["pages"], {**lab, "id": "lab2", "title": "Lab 2"},
             {**lab, "id": "closet", "title": "Closet", "hidden": True}]
    doc = validate("voice_dev", {**base, "pages": pages})
    f = upd(render(doc, "closet", lambda _e: None, WHEN).messages)
    assert f[1:4] == ["button", "navigate.home", glyph("arrow-up-bold")]
    assert f[7] == "delete"
    assert f[13:16] == ["full", "0", "0"]  # layout, index, pages: no dots
    # the carousel's dashboard pages keep their prev/next and their dots
    f = upd(render(doc, "lab2", lambda _e: None, WHEN).messages)
    assert f[1] == "button" and f[7] == "button"
    assert f[13:16] == ["full", "1", "2"]


def test_binary_sensors_read_as_home_assistant_shows_them():
    from homespeak.screens.protocol import glyph
    doc = validate("voice_dev", {**sample(), "pages": [{"id": "w", "type": "entities", "title": "W", "items": [
        {"entity": "binary_sensor.left", "name": "Left"}, {"entity": "binary_sensor.right", "name": "Right"},
        {"entity": "binary_sensor.plain", "name": "Plain"}, {"entity": "binary_sensor.gone", "name": "Gone"}]}],
        "default_page": "w"})
    states = {"binary_sensor.left": {"state": "off", "attributes": {"device_class": "window"}},
              "binary_sensor.right": {"state": "on", "attributes": {"device_class": "window"}},
              "binary_sensor.plain": {"state": "on", "attributes": {}},
              "binary_sensor.gone": {"state": "unavailable", "attributes": {"device_class": "door"}}}
    f = upd(render(doc, "w", states.get, WHEN).messages)
    items = [f[i:i + 6] for i in range(13, len(f), 6)]
    assert items[0][2:] == [glyph("window-closed"), "65535", "Left", "Closed"]
    assert items[1][2:] == [glyph("window-open"), "65504", "Right", "Open"]
    assert items[2][5] == "On" and items[3][5] == "—"


def test_sensor_numbers_follow_home_assistant_display_precision(tmp_path):
    """65.138 °F shows as 65 °F when Home Assistant shows the sensor with no decimals, as the add-on did; a
    sensor without a display precision shows as Home Assistant's frontend does: at most three decimals, no
    trailing zeros."""
    doc = validate("voice_dev", {"pages": [
        {"id": "climate", "type": "entities", "title": "Climate", "items": [
            {"entity": "sensor.office_temp", "name": "Office"},
            {"entity": "sensor.office_humidity", "name": "Humidity"},
            {"entity": "sensor.eco2", "name": "CO2"},
            {"entity": "sensor.cold", "name": "Cold"},
        ]},
        {"id": "dash", "type": "data", "title": "Dash", "layout": "grid", "sections": [
            {"type": "stats", "title": "Stats", "entities": [{"entity": "sensor.office_temp", "name": "Temp"}]},
            {"type": "gauge", "title": "Gauges", "entities": [{"entity": "sensor.office_humidity", "name": "RH"}]},
            {"type": "trend", "title": "Net", "entity": "sensor.cold", "name": "Cold"},
        ]},
    ]})

    class PrecisionHA(HA):
        def display_precision(self, entity):
            return {"sensor.office_temp": 0, "sensor.office_humidity": 0, "sensor.cold": 1}.get(entity)

    ha = PrecisionHA({
        "sensor.office_temp": {"state": "65.138", "attributes": {"unit_of_measurement": "°F"}},
        "sensor.office_humidity": {"state": "56.29", "attributes": {"unit_of_measurement": "%"}},
        "sensor.eco2": {"state": "497.00", "attributes": {"unit_of_measurement": "ppm"}},
        "sensor.cold": {"state": "-0.04", "attributes": {"unit_of_measurement": "°C"}},
    })
    eng, _bus = engine(tmp_path, doc, ha=ha)
    assert eng.state_of("sensor.office_temp")["display_precision"] == 0
    assert "display_precision" not in eng.state_of("sensor.eco2")
    assert ha.states["sensor.office_temp"].get("display_precision") is None    # HA's state is not changed

    fields = upd(render(doc, "climate", eng.state_of, WHEN).messages)
    values = [fields[13 + i * 6 + 5] for i in range(4)]
    assert values == ["65 °F", "56 %", "497 ppm", "0.0 °C"]       # no precision: as HA's frontend, 497.00 is 497

    dash = "~".join(render(doc, "dash", eng.state_of, WHEN).messages)
    assert "~65~°F~" in dash and "~56~%~" in dash and "~0.0~°C~" in dash
    assert "65.138" not in dash and "56.29" not in dash


def test_number_without_precision_reads_as_home_assistant_frontend():
    from homespeak.screens.render import _rounded, _shown
    assert _shown({"state": "65.138"}) == "65.138"
    assert _shown({"state": "1.23456"}) == "1.235"
    assert _shown({"state": "497.00"}) == "497"
    assert _shown({"state": "-0.0001"}) == "0"
    assert _shown({"state": "on"}) == "on" and _shown({"state": "nan"}) == "nan"
    assert _rounded({"display_precision": 2}, 3.0) == "3.00"


async def test_sleep_without_a_screensaver_goes_to_the_default_page(tmp_path):
    """Screensaver off: `sleepReached` on another page shows the default page (the add-on's `defaultCard`);
    on the default page itself it sends nothing. With no default page, the first page is home."""
    eng, bus = engine(tmp_path, sample())
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    await eng.on_result("voice_dev", "event,buttonPress2,navigate.climate,button")
    assert eng.live["voice_dev"]["page"] == "climate"
    await eng.on_result("voice_dev", "event,sleepReached,climate")
    assert eng.live["voice_dev"]["page"] == "home"
    bus.out.clear()
    await eng.on_result("voice_dev", "event,sleepReached,home")
    assert bus.out == []

    doc = sample()
    doc["default_page"] = "lab"
    eng, bus = engine(tmp_path, doc)
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    await eng.on_result("voice_dev", "event,buttonPress2,navigate.climate,button")
    await eng.on_result("voice_dev", "event,sleepReached,climate")
    assert eng.live["voice_dev"]["page"] == "lab"


def _floors_doc(**climate):
    """The bedroom's shape: a home page linking a hidden AC page, whose own button opens a hidden floors page."""
    base = sample()
    home = {**base["pages"][0], "items": [{"entity": "navigate.climate", "name": "Climate"}]}
    ac = {"id": "climate", "type": "thermo", "title": "Bedroom AC", "hidden": True, "up_icon": "mdi:home",
          "entity": "climate.bed", "modes": [], **climate}
    floors = {"id": "floors", "type": "thermo", "title": "Heated Floors", "hidden": True, "entity": "climate.floor"}
    return {**base, "pages": [home, ac, floors]}


def test_a_thermo_page_keeps_its_nav_button_and_refuses_a_bad_one():
    doc = validate("voice_dev", _floors_doc(nav={"entity": "navigate.floors", "icon": "mdi:heating-coil",
                                                 "name": "Floors", "color": "red"}), strict=True)
    assert doc["pages"][1]["nav"] == {"entity": "navigate.floors", "icon": "mdi:heating-coil", "name": "Floors"}
    assert "nav" not in doc["pages"][2]
    # none is the same as not set, and it survives a save and a reload
    assert "nav" not in validate("voice_dev", _floors_doc(nav={}), strict=True)["pages"][1]
    assert "nav" not in validate("voice_dev", _floors_doc(nav=None), strict=True)["pages"][1]
    assert yaml.safe_load(dump_screen(doc))["pages"][1]["nav"]["entity"] == "navigate.floors"
    for bad in ({"entity": "light.lamp"}, {"icon": "mdi:home"}, "navigate.floors", ["navigate.floors"]):
        with pytest.raises(ScreenError, match=r"pages\[1\]\.nav"):
            validate("voice_dev", _floors_doc(nav=bad))
    # another page type has no nav: a save refuses it, a file on disk loads with it dropped
    grid = _floors_doc()
    grid["pages"][0] = {**grid["pages"][0], "nav": {"entity": "navigate.floors"}}
    with pytest.raises(ScreenError, match=r"is a grid page, which has no nav"):
        validate("voice_dev", grid, strict=True)
    assert "nav" not in validate("voice_dev", grid)["pages"][0]


def test_a_hidden_thermo_page_draws_its_nav_as_the_right_button():
    from homespeak.screens.protocol import THERMO_FIELDS, glyph
    doc = validate("voice_dev", _floors_doc(nav={"entity": "navigate.floors", "icon": "mdi:heating-coil"}))
    f = upd(render(doc, "climate", lambda _e: None, WHEN).messages)
    assert len(f) == THERMO_FIELDS
    assert f[1:7] == ["button", "navigate.home", glyph("home"), "65535", "", ""]
    assert f[7:13] == ["button", "navigate.floors", glyph("heating-coil"), "65535", "", ""]
    # no icon: a right arrow
    doc = validate("voice_dev", _floors_doc(nav={"entity": "navigate.floors"}))
    assert upd(render(doc, "climate", lambda _e: None, WHEN).messages)[7:10] == [
        "button", "navigate.floors", glyph("arrow-right-bold")]
    # a target that is not a page here, or the page itself, draws nothing
    for target in ("navigate.gone", "navigate.climate"):
        doc = validate("voice_dev", _floors_doc(nav={"entity": target}))
        assert upd(render(doc, "climate", lambda _e: None, WHEN).messages)[7] == "delete"
    # a page in the swipe keeps its prev/next arrows
    doc = _floors_doc(nav={"entity": "navigate.floors"})
    doc["pages"][1]["hidden"] = False
    doc = validate("voice_dev", doc)
    f = upd(render(doc, "climate", lambda _e: None, WHEN).messages)
    assert f[7:10] == ["button", "navigate.home", glyph("chevron-right")]


def test_import_maps_a_hidden_thermo_cards_second_nav_button():
    from homespeak.screens.importer import panel_to_screen
    panel = {"cards": [{"type": "cardGrid", "title": "Home", "key": "home",
                        "entities": [{"entity": "navigate.climate", "name": "Climate"}]}],
             "hiddenCards": [
                 {"type": "cardThermo", "title": "Bedroom AC", "key": "climate", "entity": "climate.ac",
                  "navItem1": {"icon": "mdi:home"},
                  "navItem2": {"entity": "navigate.Heated Floors", "icon": "mdi:heating-coil", "name": "Floors"}},
                 {"type": "cardThermo", "title": "Heated Floors", "key": "Heated Floors", "entity": "climate.floor",
                  "navItem2": {"entity": "light.lamp", "icon": "mdi:lamp"}}],
             "defaultCard": "navigate.home"}
    doc = panel_to_screen("voice_dev", panel, {})
    ac, floors = doc["pages"][1], doc["pages"][2]
    assert floors["id"] == "heated-floors"
    assert ac["nav"] == {"entity": "navigate.heated-floors", "icon": "mdi:heating-coil", "name": "Floors"}
    # a navItem2 that toggles an entity is not a page link: dropped
    assert "nav" not in floors
    # the import passes a strict save as it is
    validate("voice_dev", doc, strict=True)


def _group_doc(groups, n=2):
    """A home page and n hidden thermostat pages (t0, t1, ...), in a page group as given."""
    base = sample()
    home = {**base["pages"][0], "items": [{"entity": "navigate.t0", "name": "Climate"}]}
    pages = [home] + [{"id": f"t{i}", "type": "thermo", "title": f"T{i}", "hidden": True, "up_icon": "mdi:home",
                       "entity": f"climate.t{i}"} for i in range(n)]
    return {**base, "pages": pages, "page_groups": groups}


def test_page_groups_are_loops_of_hidden_pages():
    doc = validate("voice_dev", _group_doc([["t0", "t1", "t2"]], 3), strict=True)
    assert doc["page_groups"] == [["t0", "t1", "t2"]]
    assert yaml.safe_load(dump_screen(doc))["page_groups"] == [["t0", "t1", "t2"]]
    assert "page_groups" not in validate("voice_dev", _group_doc([]), strict=True)
    bad = {
        "not a page of this screen": [["t0", "gone"]],
        "is not hidden": [["t0", "home"]],
        "is in another page group": [["t0", "t1"], ["t1", "t2"]],
        "needs at least two pages": [["t0"]],
    }
    for msg, groups in bad.items():
        with pytest.raises(ScreenError, match=msg):
            validate("voice_dev", _group_doc(groups, 3), strict=True)
        # a file on disk loads with what is wrong left out
        validate("voice_dev", _group_doc(groups, 3))
    assert validate("voice_dev", _group_doc([["t0", "gone", "t1"]], 3))["page_groups"] == [["t0", "t1"]]
    assert "page_groups" not in validate("voice_dev", _group_doc([["t0", "home"]], 3))
    with pytest.raises(ScreenError, match="page_groups must be a list"):
        validate("voice_dev", _group_doc("t0,t1"))
    # a grouped page's right button is the group's: a save refuses a nav of its own
    nav = _group_doc([["t0", "t1"]])
    nav["pages"][1]["nav"] = {"entity": "navigate.home"}
    with pytest.raises(ScreenError, match="t0 is in a page group.*remove its nav"):
        validate("voice_dev", nav, strict=True)


def test_a_grouped_page_keeps_home_on_the_left_and_loops_on_the_right():
    from homespeak.screens.protocol import glyph
    doc = validate("voice_dev", _group_doc([["t0", "t1", "t2"]], 3))
    right = {}
    for pid in ("t0", "t1", "t2"):
        f = upd(render(doc, pid, lambda _e: None, WHEN).messages)
        assert f[1:4] == ["button", "navigate.home", glyph("home")]
        assert f[9] == glyph("arrow-right-bold")
        right[pid] = f[8]
    assert right == {"t0": "navigate.t1", "t1": "navigate.t2", "t2": "navigate.t0"}


async def test_a_swipe_moves_through_the_group_either_way_and_never_goes_home(tmp_path):
    eng, _bus = engine(tmp_path, _group_doc([["t0", "t1", "t2"]], 3))
    await eng.show("voice_dev", "t0")
    live = eng.live["voice_dev"]
    # the firmware presses that side's nav button and says it was a swipe; left is Home, right is the next page
    await eng._press("voice_dev", "navigate.home", "button", "swipe_prev")
    assert live["page"] == "t2"
    await eng._press("voice_dev", "navigate.t0", "button", "swipe_next")
    assert live["page"] == "t0"
    await eng._press("voice_dev", "navigate.t1", "button", "swipe_next")
    assert live["page"] == "t1"
    # a tap is a tap: Home is Home
    await eng._press("voice_dev", "navigate.home", "button", "")
    assert live["page"] == "home"
    # off a group a swipe is that side's button, as before
    await eng.show("voice_dev", "t0")
    eng.docs["voice_dev"]["page_groups"] = []
    await eng._press("voice_dev", "navigate.home", "button", "swipe_prev")
    assert live["page"] == "home"


def test_import_makes_a_group_of_hidden_cards_whose_second_buttons_go_round():
    from homespeak.screens.importer import panel_to_screen

    def thermo(key, to=None):
        card = {"type": "cardThermo", "title": key.title(), "key": key, "entity": f"climate.{key}"}
        if to:
            card["navItem2"] = {"entity": f"navigate.{to}", "icon": "mdi:arrow-right"}
        return card
    panel = {"cards": [{"type": "cardGrid", "title": "Home", "key": "home",
                        "entities": [{"entity": "navigate.ac", "name": "AC"}]}],
             "hiddenCards": [thermo("ac", "floors"), thermo("floors", "ac"), thermo("spare", "ac")],
             "defaultCard": "navigate.home"}
    doc = panel_to_screen("voice_dev", panel, {})
    assert doc["page_groups"] == [["ac", "floors"]]
    by_id = {p["id"]: p for p in doc["pages"]}
    assert "nav" not in by_id["ac"] and "nav" not in by_id["floors"]
    assert by_id["spare"]["nav"]["entity"] == "navigate.ac"  # a chain into the loop stays a button
    validate("voice_dev", doc, strict=True)
    # a circle through a doorbell is no group: the thermostat keeps its button
    bell = {"type": "cardDoorbell", "key": "bell", "title": "Bell", "doorbell": "binary_sensor.bell",
            "camera": "camera.door", "navItem2": {"entity": "navigate.ac"}}
    panel["hiddenCards"] = [thermo("ac", "bell"), bell]
    doc = panel_to_screen("voice_dev", panel, {})
    assert "page_groups" not in doc and doc["pages"][1]["nav"]["entity"] == "navigate.bell"
    # one way only (the bedroom's AC -> Floors, Floors back by its up arrow): no group
    panel["hiddenCards"] = [thermo("ac", "floors"), thermo("floors")]
    assert "page_groups" not in panel_to_screen("voice_dev", panel, {})


def test_a_screen_file_may_name_the_raspberry_pi_board():
    from homespeak.screens.model import ScreenError, validate
    doc = {**sample(), "board": "rpi-hdmi-1024x600"}
    assert validate("pi-60fbc6", doc, strict=True)["board"] == "rpi-hdmi-1024x600"
    with pytest.raises(ScreenError, match="board must be one of"):
        validate("pi-60fbc6", {**sample(), "board": "rpi"})
