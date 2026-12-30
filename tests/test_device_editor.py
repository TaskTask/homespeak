# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Unified Device Editor, Logical Devices (0-or-1 Voice + 0-or-1 Display), HA Area/Entity endpoints,
and Clean-Room MIT Embedded Screen Designer tests (including Node ES-module & WASM preview verification)."""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from aiohttp import web

from homespeak.core.auth import Sessions
from homespeak.core.secretstore import Secrets
from homespeak.core.store import Store, StoreError
from homespeak.core.web import Core
from homespeak.importer import import_voice
from homespeak.screens.engine import MemoryBus, ScreenEngine
from homespeak.screens.model import dump_screen, validate
from homespeak.screens.render import render
from homespeak.screens.service import Control as ScreensControl
from homespeak.voice.auth import hash_token
from homespeak.voice.config import load_home
from homespeak.voice.control import control_app
from homespeak.voice.ha.snapshot import Snapshot

ROOT = Path(__file__).parent.parent
HOUSE = ROOT / "evals" / "house"
ENV = {"HA_URL": "http://x:8123"}
LIVE_ENV = {**ENV, "VOICE_SCREEN": "voice_dev", "VOICE_DEVICE_AGENTS": "voice-jordan=rocky"}
H = {"X-Homespeak": "1"}
WHEN = datetime(2026, 12, 16, 18, 30, tzinfo=timezone.utc)


def _sample_screen(enabled: bool = False, protocol: str = "2", paired_voice: str = "voice-jordan") -> dict:
    return {
        "enabled": enabled,
        "topic": "voice_dev",
        "locale": "en",
        "time_zone": "America/Los_Angeles",
        "time_format": "%-I:%M %p",
        "date_format": "%a %-d %b",
        "sleep_timeout": 30,
        "sleep_brightness": [{"time": "07:00", "value": 30}, {"time": "22:00", "value": 5}],
        "screen_brightness": "input_number.nightstand_brightness",
        "background": "ha-dark",
        "default_page": "home",
        "board": "sunton-4.3",
        "host": "",
        "paired_voice": paired_voice,
        "protocol": protocol,
        "rotation": 0,
        "screensaver": {"enabled": True},
        "pages": [
            {
                "id": "home",
                "type": "grid",
                "title": "Home",
                "hidden": False,
                "items": [
                    {"entity": "light.lamp", "name": "Lamp", "icon": "mdi:lightbulb"},
                    {"entity": "switch.mic", "name": "Mute", "action": "mute"},
                    {"entity": "navigate.climate", "name": "Climate"},
                ],
            },
            {
                "id": "controls",
                "type": "entities",
                "title": "Controls",
                "hidden": False,
                "items": [
                    {"entity": "light.lamp", "name": "Lamp"},
                    {"entity": "cover.blinds", "name": "Blinds"},
                ],
            },
            {
                "id": "climate",
                "type": "thermo",
                "title": "Climate",
                "hidden": False,
                "entity": "climate.bedroom",
                "modes": ["off", "heat", "cool"],
            },
            {
                "id": "dash",
                "type": "data",
                "title": "Dashboard",
                "hidden": False,
                "layout": "grid",
                "sections": [
                    {
                        "type": "stats",
                        "title": "Air",
                        "summary": "Live",
                        "entities": [
                            {
                                "entity": "sensor.temp",
                                "name": "Temp",
                                "unit": "°F",
                                "sub": "Inside",
                                "trend": True,
                                "thresholds": {"warning": 78, "critical": 85},
                                "custom_meta": "keep-me",
                            }
                        ],
                    },
                    {
                        "type": "gauge",
                        "title": "Humidity",
                        "entities": [
                            {
                                "entity": "sensor.humidity",
                                "name": "RH",
                                "min": 0,
                                "max": 100,
                                "unit": "%",
                                "thresholds": {"warning": 65, "below": False},
                            }
                        ],
                    },
                    {
                        "type": "trend",
                        "title": "Power",
                        "entity": "sensor.power",
                        "name": "Watts",
                    },
                    {
                        "type": "alerts",
                        "title": "Alerts",
                        "rules": [
                            {
                                "entity": "binary_sensor.leak",
                                "state": "on",
                                "severity": "critical",
                                "title": "Water Leak",
                                "sub": "Check sensor",
                            }
                        ],
                        "footer": ["All quiet"],
                    },
                ],
            },
            {
                "id": "door",
                "type": "doorbell",
                "title": "Front Door",
                "hidden": False,
                "doorbell": "binary_sensor.doorbell",
                "camera": "camera.front_door",
                "timeout": 25,
                "popup": "quietHours",
                "quiet_start": "22:00",
                "quiet_end": "07:00",
            },
        ],
    }


async def _signin(client) -> dict[str, str]:
    r = await client.post("/api/login", json={"password": "pw"}, headers=H)
    assert r.status == 200
    return {**H, "X-CSRF-Token": (await r.json())["csrf"]}


@pytest.fixture
async def device_api(tmp_path, aiohttp_client, aiohttp_server, monkeypatch):
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path / "data"))
    cfg = tmp_path / "config"
    import_voice(HOUSE, cfg, env=LIVE_ENV)
    (cfg / "screens").mkdir(parents=True, exist_ok=True)
    (cfg / "screens" / "voice_dev.yaml").write_text(dump_screen(validate("voice_dev", _sample_screen())))

    # Fake voice control server with live HA areas & entities support
    reloads: list[int] = []
    ha_state = {
        "online": True,
        "areas": [
            {"area_id": "office", "name": "Office"},
            {"area_id": "bedroom", "name": "Bedroom"},
            {"area_id": "kitchen", "name": "Kitchen"},
        ],
        "states": [
            {
                "entity_id": "light.lamp",
                "state": "on",
                "attributes": {"friendly_name": "Bedside Lamp"},
            },
            {
                "entity_id": "climate.bedroom",
                "state": "heat",
                "attributes": {"friendly_name": "Bedroom Thermostat", "current_temperature": 68, "temperature": 70},
            },
            {
                "entity_id": "camera.front_door",
                "state": "idle",
                "attributes": {"friendly_name": "Front Door Camera"},
            },
            {
                "entity_id": "zone.home",
                "state": "1",
                "attributes": {"friendly_name": "Home", "latitude": 47.12345, "longitude": -122.54321},
            },
        ],
    }

    class FakeHA:
        @property
        def connected(self):
            return ha_state["online"]

        async def command(self, payload, timeout=10.0):
            if not ha_state["online"]:
                raise RuntimeError("HA offline")
            if payload["type"] == "config/area_registry/list":
                return ha_state["areas"]
            if payload["type"] == "get_states":
                return ha_state["states"]
            return []

    class FakeVoiceServer:
        def __init__(self):
            self.cfg = load_home(cfg, env=ENV)
            self.ha_client = FakeHA()
            self.services = SimpleNamespace(ha=self.ha_client, exposure=SimpleNamespace(entities={}))
            self.hub = SimpleNamespace(satellites={}, screens={})

        async def reload(self, new_cfg):
            reloads.append(1)
            self.cfg = new_cfg
            return {"ok": True, "agent": new_cfg.agents.default, "device_agents": new_cfg.agents.devices, "restart_needed_for": []}

        def status(self):
            return {
                "devices": {
                    "voice-jordan": {"connected": True, "secure": True, "fw": "1.2.0", "busy": False},
                    "voice-mac": {"connected": False, "secure": False, "fw": "", "busy": False},
                },
                "screens": ["voice_dev"],
                "ha": ha_state["online"],
                "entities": 12,
                "uptime_s": 600,
            }

    voice_srv = FakeVoiceServer()
    vctl_app = control_app(voice_srv, lambda: load_home(cfg, env=ENV), "tok")
    vctl_srv = await aiohttp_server(vctl_app)

    # Real screen engine control server
    class FakeScreenHA:
        connected = True
        unit_system = "°F"

        def state(self, eid):
            for s in ha_state["states"]:
                if s["entity_id"] == eid:
                    return {"state": s["state"], "attributes": s["attributes"]}
            return None

    bus = MemoryBus()
    eng = ScreenEngine(cfg, ha=FakeScreenHA(), bus=bus, now=lambda: WHEN)
    eng.load()
    sctl = ScreensControl(eng, token="tok")
    sctl_app = web.Application(middlewares=[sctl._guard])
    sctl_app.router.add_get("/status", sctl.status)
    sctl_app.router.add_post("/reload", sctl.reload)
    sctl_app.router.add_post("/show", sctl.show)
    sctl_app.router.add_post("/ring", sctl.ring)
    sctl_app.router.add_post("/preview", sctl.preview)
    sctl_srv = await aiohttp_server(sctl_app)

    monkeypatch.setattr("homespeak.core.web.read_token", lambda: "tok")

    screens_tok = "screens-scoped-token-0123456789"
    agents_tok = "agents-scoped-token-0123456789"
    full_tok = "full-admin-token-0123456789"
    api_tokens = ",".join([
        f"scr={hash_token(screens_tok)}:screens",
        f"agt={hash_token(agents_tok)}:agents",
        f"all={hash_token(full_tok)}",
    ])
    secrets = Secrets(tmp_path / "data" / "secrets.yaml", env={"ADMIN_PASSWORD": "pw", "API_TOKENS": api_tokens})
    sessions = Sessions(tmp_path / "data" / "key", lambda: secrets.get("ADMIN_PASSWORD"))
    core = Core(
        Store(cfg),
        secrets,
        sessions,
        control_url=str(vctl_srv.make_url("")).rstrip("/"),
        screens_url=str(sctl_srv.make_url("")).rstrip("/"),
    )
    client = await aiohttp_client(core.app())
    client.cfg = cfg
    client.data_dir = tmp_path / "data"
    client.reloads = reloads
    client.ha_state = ha_state
    client.eng = eng
    client.bus = bus
    client.screens_token = screens_tok
    client.agents_token = agents_tok
    client.full_token = full_tok
    return client


# ---------------------------------------------------------------- logical devices & backwards compatibility
async def test_legacy_split_devices_pair_cleanly_into_logical_devices(device_api):
    c = device_api
    headers = await _signin(c)

    # An older devices.yaml still has a bedside `side:` on voice-jordan: it loads, is never shown, and the next save drops it
    doc = yaml.safe_load((c.cfg / "devices.yaml").read_text())
    doc["devices"]["voice-jordan"]["side"] = "north"
    (c.cfg / "devices.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    assert load_home(c.cfg, env=ENV).devices["voice-jordan"].room == "bedroom"

    # Legacy devices.yaml has split records voice-jordan + voice_dev, plus voice-mac
    res = await (await c.get("/api/devices", headers=headers)).json()
    assert "voice-jordan" in res["devices"] and "voice_dev" in res["devices"]
    logical = {d["id"]: d for d in res["logical_devices"]}

    # voice-jordan and voice_dev fold into ONE logical device; no duplicate voice_dev row!
    assert sorted(logical) == ["voice-jordan", "voice-mac", "wall-panel"]   # wall-panel: a screen alone (#159)
    jordan = logical["voice-jordan"]
    assert jordan["voice"]["enabled"] is True and jordan["voice"]["id"] == "voice-jordan"
    assert jordan["voice"]["connected"] is True and jordan["voice"]["effective_agent"] == "rocky"
    assert jordan["display"]["enabled"] is True and jordan["display"]["screen_id"] == "voice_dev"
    assert jordan["display"]["protocol"] == "2" and jordan["display"]["board"] == "sunton-4.3"
    assert jordan["area"] == "bedroom" and "side" not in jordan   # a leftover side: in devices.yaml is ignored

    mac = logical["voice-mac"]
    assert mac["voice"]["enabled"] is True and mac["display"]["enabled"] is False
    assert mac["area"] == "bedroom"

    # Full detail endpoint includes full validated screen doc
    detail = await (await c.get("/api/devices/voice-jordan", headers=headers)).json()
    assert detail["device"]["display"]["doc"]["protocol"] == "2"
    assert len(detail["device"]["display"]["doc"]["pages"]) == 5


async def test_logical_device_crud_voice_display_combinations_and_backwards_compat(device_api):
    c = device_api
    headers = await _signin(c)

    # 1. Create a combined Voice + Display logical device with auto-slug ID and custom satellite/screen IDs
    r = await c.post(
        "/api/devices",
        json={
            "name": "Dev Bench Assistant",
            "area": "Office",
            "note": "Lab desk unit",
            "voice": {"enabled": True, "id": "voice-bench", "agent": "rocky"},
            "display": {"enabled": True, "screen_id": "bench_screen", "board": "waveshare-7b"},
        },
        headers=headers,
    )
    assert r.status == 201
    created = await r.json()
    assert created["id"] == "dev-bench-assistant"
    assert (c.cfg / "screens" / "bench_screen.yaml").exists()

    # Verify voice engine config loader maps voice_id and screen_id with 100% compatibility
    loaded = load_home(c.cfg, env=ENV)
    assert "voice-bench" in loaded.devices
    assert loaded.devices["voice-bench"].room == "Office"
    assert loaded.devices["voice-bench"].screen == "bench_screen"
    assert loaded.devices["voice-bench"].agent == "rocky"
    assert loaded.screens["bench_screen"] == "voice-bench"

    # Existing PUT /api/devices/<voice_id>/agent resolves by voice_id too!
    r_ag = await c.put("/api/devices/voice-bench/agent", json={"agent": "default"}, headers=headers)
    assert r_ag.status == 200
    assert load_home(c.cfg, env=ENV).devices["voice-bench"].agent is None

    # 2. Create a Display-only logical device (0 voice, 1 display)
    r2 = await c.post(
        "/api/devices",
        json={
            "name": "Kitchen Wall",
            "area": "Kitchen",
            "voice": {"enabled": False},
            "display": {"enabled": True, "screen_id": "kitchen_panel", "board": "crowpanel-7"},
        },
        headers=headers,
    )
    assert r2.status == 201
    loaded2 = load_home(c.cfg, env=ENV)
    assert "kitchen-wall" not in loaded2.devices
    assert "kitchen_panel" in loaded2.screens and loaded2.screens["kitchen_panel"] == ""

    # 3. Create a Voice-only logical device (1 voice, 0 display)
    r3 = await c.post(
        "/api/devices",
        json={
            "id": "garage-mic",
            "name": "Garage Mic",
            "area": "Garage",
            "voice": {"enabled": True, "agent": ""},
            "display": {"enabled": False},
        },
        headers=headers,
    )
    assert r3.status == 201
    assert not (c.cfg / "screens" / "garage-mic.yaml").exists()

    # 4. Create a 0-voice, 0-display logical device (both disabled)
    r4 = await c.post(
        "/api/devices",
        json={"id": "spare-box", "name": "Spare Box", "area": "Office", "voice": {"enabled": False}, "display": {"enabled": False}},
        headers=headers,
    )
    assert r4.status == 201
    assert "spare-box" not in load_home(c.cfg, env=ENV).devices

    # 5. Reject duplicate device id, duplicate voice_id, and duplicate screen_id
    assert (await c.post("/api/devices", json={"id": "spare-box", "name": "Dup"}, headers=headers)).status == 422
    assert (
        await c.post(
            "/api/devices",
            json={"id": "dup-voice", "name": "Dup Voice", "voice": {"enabled": True, "id": "voice-bench"}},
            headers=headers,
        )
    ).status == 422
    assert (
        await c.post(
            "/api/devices",
            json={"id": "dup-screen", "name": "Dup Screen", "display": {"enabled": True, "screen_id": "bench_screen"}},
            headers=headers,
        )
    ).status == 422

    # 6. Toggle Display OFF preserves screen pages without spawning a ghost device; toggling back ON restores them
    bench_doc = (await (await c.get("/api/devices/dev-bench-assistant", headers=headers)).json())["device"]["display"]["doc"]
    bench_doc["enabled"] = True
    bench_doc["pages"][0]["title"] = "Saved Title"
    assert (
        await c.put(
            "/api/devices/dev-bench-assistant",
            json={"display": {"enabled": True, "screen_id": "bench_screen", "doc": bench_doc}},
            headers=headers,
        )
    ).status == 200
    assert (
        await c.put("/api/devices/dev-bench-assistant", json={"display": {"enabled": False}}, headers=headers)
    ).status == 200
    listing = await (await c.get("/api/devices", headers=headers)).json()
    ids = [d["id"] for d in listing["logical_devices"]]
    assert "bench_screen" not in ids  # no ghost orphan row!
    assert yaml.safe_load((c.cfg / "screens" / "bench_screen.yaml").read_text())["enabled"] is False

    # Re-enable Display: saved page title is still intact!
    assert (
        await c.put("/api/devices/dev-bench-assistant", json={"display": {"enabled": True}}, headers=headers)
    ).status == 200
    re_enabled = await (await c.get("/api/devices/dev-bench-assistant", headers=headers)).json()
    assert re_enabled["device"]["display"]["doc"]["pages"][0]["title"] == "Saved Title"

    # 7. Delete device removes both devices.yaml entry & owned screen file atomically, and history restore brings them back
    r_del = await c.delete("/api/devices/dev-bench-assistant", headers=headers)
    assert r_del.status == 200
    assert not (c.cfg / "screens" / "bench_screen.yaml").exists()
    assert (await c.get("/api/devices/dev-bench-assistant", headers=headers)).status == 404

    hist = (await (await c.get("/api/history?path=devices.yaml", headers=headers)).json())["history"]
    # Second entry is right before delete (or restore the previous commit)
    before_del = hist[1]["id"]
    assert (await c.post(f"/api/history/{before_del}/restore", headers=headers)).status == 200
    assert (await c.get("/api/devices/dev-bench-assistant", headers=headers)).status == 200


async def test_editing_legacy_paired_device_folds_shadow_and_preserves_data_and_brightness(device_api):
    c = device_api
    headers = await _signin(c)

    detail = (await (await c.get("/api/devices/voice-jordan", headers=headers)).json())["device"]
    sdoc = detail["display"]["doc"]
    sdoc["rotation"] = 90
    sdoc["sleep_timeout"] = 45
    sdoc["sleep_brightness"] = [{"time": "06:30", "value": 25}, {"time": "22:30", "value": 5}]
    sdoc["screen_brightness"] = "input_number.nightstand_brightness"

    # Dry run validates without writing
    r_dry = await c.put(
        "/api/devices/voice-jordan?dry_run=1",
        json={"name": "Bedroom Nightstand", "area": "Bedroom", "display": {"enabled": True, "screen_id": "voice_dev", "doc": sdoc}},
        headers=headers,
    )
    assert r_dry.status == 200 and (await r_dry.json())["dry_run"] is True
    assert yaml.safe_load((c.cfg / "screens" / "voice_dev.yaml").read_text())["sleep_timeout"] != 45

    # Real save folds legacy shadow voice_dev record in devices.yaml while preserving voice-jordan & voice_dev IDs; the leftover side is dropped
    r_save = await c.put(
        "/api/devices/voice-jordan",
        json={"name": "Bedroom Nightstand", "area": "Bedroom", "display": {"enabled": True, "screen_id": "voice_dev", "doc": sdoc}},
        headers=headers,
    )
    assert r_save.status == 200

    raw_devs = yaml.safe_load((c.cfg / "devices.yaml").read_text())["devices"]
    assert "voice_dev" not in raw_devs  # shadow record cleanly folded
    assert raw_devs["voice-jordan"]["name"] == "Bedroom Nightstand"
    assert "side" not in raw_devs["voice-jordan"]  # area is the only place a device has
    assert raw_devs["voice-jordan"]["screen"] == "voice_dev"
    assert raw_devs["voice-jordan"]["capabilities"] == ["voice", "display"]

    # Voice engine still loads voice-jordan and protocol 2 screen voice_dev cleanly!
    cfg = load_home(c.cfg, env=ENV)
    assert cfg.devices["voice-jordan"].room == "Bedroom"
    assert cfg.screens["voice_dev"] == "voice-jordan"

    # Brightness schedules, entity ID, and Data Dashboard sections round-trip with ZERO data loss
    saved_screen = yaml.safe_load((c.cfg / "screens" / "voice_dev.yaml").read_text())
    assert "rotation" not in saved_screen  # ignored and dropped: nothing reads it (UX pass)
    assert saved_screen["sleep_timeout"] == 45
    assert saved_screen["sleep_brightness"] == [{"time": "06:30", "value": 25}, {"time": "22:30", "value": 5}]
    assert saved_screen["screen_brightness"] == "input_number.nightstand_brightness"
    dash = next(p for p in saved_screen["pages"] if p["id"] == "dash")
    assert dash["sections"][0]["entities"][0]["custom_meta"] == "keep-me"
    assert dash["sections"][0]["entities"][0]["trend"] is True
    assert dash["sections"][1]["entities"][0]["thresholds"] == {"warning": 65, "below": False}
    assert dash["sections"][3]["footer"] == ["All quiet"]


async def test_ha_areas_and_entities_online_and_offline_fallbacks(device_api):
    c = device_api
    headers = await _signin(c)

    # 1. Online HA: sorted Area Registry list + entities without coordinates
    areas_res = await (await c.get("/api/ha/areas", headers=headers)).json()
    assert areas_res["ok"] is True and areas_res["online"] is True and areas_res["source"] == "ha"
    assert [a["name"] for a in areas_res["areas"]] == ["Bedroom", "Kitchen", "Office"]

    ents_res = await (await c.get("/api/ha/entities", headers=headers)).json()
    assert ents_res["ok"] is True and ents_res["online"] is True
    assert any(e["entity_id"] == "light.lamp" and e["name"] == "Bedside Lamp" for e in ents_res["entities"])
    # Coordinates MUST NEVER appear in /api/ha/entities
    raw_text = json.dumps(ents_res)
    assert "47.12345" not in raw_text and "-122.54321" not in raw_text and "latitude" not in raw_text

    # Domain filter works
    clim = await (await c.get("/api/ha/entities?domain=climate", headers=headers)).json()
    assert [e["entity_id"] for e in clim["entities"]] == ["climate.bedroom"]

    # 2. HA offline with no snapshot: graceful empty fallback
    c.ha_state["online"] = False
    off_areas = await (await c.get("/api/ha/areas", headers=headers)).json()
    assert off_areas == {"ok": True, "online": False, "source": "none", "areas": []}

    # 3. HA offline WITH ha_snapshot.json on disk: falls back to snapshot
    snap_path = c.data_dir / "voice" / "ha_snapshot.json"
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    Snapshot(
        areas={"den": "Den", "attic": "Attic"},
        entities={"light.desk": {"entity_id": "light.desk", "name": "Desk Lamp"}},
        states={"light.desk": {"state": "off", "attributes": {"friendly_name": "Desk Lamp"}}},
    ).save(snap_path)

    snap_areas = await (await c.get("/api/ha/areas", headers=headers)).json()
    assert snap_areas["ok"] is True and snap_areas["online"] is False and snap_areas["source"] == "snapshot"
    assert [a["name"] for a in snap_areas["areas"]] == ["Attic", "Den"]

    snap_ents = await (await c.get("/api/ha/entities", headers=headers)).json()
    assert snap_ents["source"] == "snapshot"
    assert any(e["entity_id"] == "light.desk" for e in snap_ents["entities"])


async def test_device_api_token_scope_isolation(device_api):
    c = device_api
    scr_h = {"Authorization": f"Bearer {c.screens_token}"}
    agt_h = {"Authorization": f"Bearer {c.agents_token}"}
    full_h = {"Authorization": f"Bearer {c.full_token}"}

    # :screens can read devices (including display.doc) & HA registries, but cannot create/modify/delete devices
    assert (await c.get("/api/devices", headers=scr_h)).status == 200
    scr_detail = await (await c.get("/api/devices/voice-jordan", headers=scr_h)).json()
    assert scr_detail["device"]["display"]["doc"] is not None
    assert (await c.get("/api/ha/areas", headers=scr_h)).status == 200
    assert (await c.get("/api/ha/entities", headers=scr_h)).status == 200
    assert (await c.post("/api/devices", json={"id": "x", "name": "X"}, headers=scr_h)).status == 403
    assert (await c.delete("/api/devices/voice-mac", headers=scr_h)).status == 403

    # :agents cannot read display.doc, cannot modify display config/linkage, and cannot delete devices with a display
    agt_detail = await (await c.get("/api/devices/voice-jordan", headers=agt_h)).json()
    assert "doc" not in agt_detail["device"]["display"]

    assert (await c.put("/api/devices/voice-mac", json={"area": "Study"}, headers=agt_h)).status == 200
    assert (
        await c.post(
            "/api/devices",
            json={"id": "bad-disp", "name": "Bad", "display": {"enabled": True}},
            headers=agt_h,
        )
    ).status == 403
    assert (
        await c.put(
            "/api/devices/voice-jordan",
            json={"display": {"enabled": False}},
            headers=agt_h,
        )
    ).status == 403
    assert (
        await c.put(
            "/api/devices/voice-jordan",
            json={"display": {"enabled": True, "screen_id": "other_screen"}},
            headers=agt_h,
        )
    ).status == 403
    assert (
        await c.put(
            "/api/devices/voice-jordan",
            json={"display": {"enabled": True, "screen_id": "voice_dev", "doc": _sample_screen()}},
            headers=agt_h,
        )
    ).status == 403
    assert (await c.delete("/api/devices/voice-jordan", headers=agt_h)).status == 403

    # Verify voice_dev display linkage was NOT mutated by any of the rejected :agents calls
    assert load_home(c.cfg, env=ENV).screens["voice_dev"] == "voice-jordan"

    # Full token can create and remove combined devices
    assert (
        await c.post(
            "/api/devices",
            json={"id": "full-dev", "name": "Full Dev", "voice": {"enabled": True}, "display": {"enabled": True}},
            headers=full_h,
        )
    ).status == 201
    assert (await c.delete("/api/devices/full-dev", headers=full_h)).status == 200


async def test_null_area_non_string_agent_folded_alias_and_ha_error_fallback(device_api):
    c = device_api
    headers = await _signin(c)

    # Must-fix #4: {"area": null} writes empty string "", NEVER literal "None"
    r_null = await c.put("/api/devices/voice-mac", json={"area": None}, headers=headers)
    assert r_null.status == 200
    raw = yaml.safe_load((c.cfg / "devices.yaml").read_text())["devices"]
    assert raw["voice-mac"]["room"] == ""
    assert (await (await c.get("/api/devices/voice-mac", headers=headers)).json())["device"]["area"] == ""

    # Should-fix #1: non-string agent returns 422 (never HTTP 500 TypeError)
    for bad in (123, ["rocky"], {"name": "rocky"}):
        assert (await c.put("/api/devices/voice-mac/agent", json={"agent": bad}, headers=headers)).status == 422
    assert (await c.put("/api/default-agent", json={"agent": 123}, headers=headers)).status == 422

    # Should-fix #4: GET /api/devices/<folded_screen_id> resolves owning logical device (#screens/voice_dev redirect)
    alias_resp = await c.get("/api/devices/voice_dev", headers=headers)
    assert alias_resp.status == 200
    alias_dev = (await alias_resp.json())["device"]
    assert alias_dev["id"] == "voice-jordan" and alias_dev["display"]["screen_id"] == "voice_dev"
    # DELETE on a folded alias does NOT accidentally delete the parent voice device
    assert (await c.delete("/api/devices/voice_dev", headers=headers)).status == 404

    # Nit #5: when HA is marked connected but get_states fails and falls back to snapshot, online must be False
    snap_path = c.data_dir / "voice" / "ha_snapshot.json"
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    Snapshot(
        areas={"lab": "Lab"},
        entities={"sensor.fallback": {"entity_id": "sensor.fallback", "name": "Fallback"}},
        states={"sensor.fallback": {"state": "1", "attributes": {"friendly_name": "Fallback"}}},
    ).save(snap_path)
    c.ha_state["online"] = False
    ents = await (await c.get("/api/ha/entities", headers=headers)).json()
    assert ents["online"] is False and ents["source"] == "snapshot"


def test_screen_importer_preserves_voice_on_legacy_records(tmp_path):
    """Should-fix #6: _ensure_device() must keep 'voice' on legacy kind: voice or implicit-voice records."""
    from homespeak.screens.importer import import_panels

    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "devices.yaml").write_text(yaml.safe_dump({
        "default_agent": "default",
        "devices": {
            "legacy_kind": {"kind": "voice", "room": "bedroom"},
            "implicit_voice": {"room": "office", "screen": "panel_imp"},
        },
    }))
    panels = tmp_path / "panels.yaml"
    panels.write_text("""
nspanels:
  legacy_kind:
    model: custom
    cards: [{key: h, type: cardGrid, title: H, entities: [{entity: light.a}]}]
  panel_imp:
    model: custom
    cards: [{key: h, type: cardGrid, title: H, entities: [{entity: light.b}]}]
""")
    import_panels(panels, cfg)
    devs = yaml.safe_load((cfg / "devices.yaml").read_text())["devices"]
    assert devs["legacy_kind"]["capabilities"] == ["voice", "display"]
    assert devs["implicit_voice"]["capabilities"] == ["voice", "display"]
    assert "panel_imp" not in devs  # reused paired record instead of duplicating


async def test_screen_designer_preview_draft_and_ui_clean_room_checks(device_api):
    c = device_api
    headers = await _signin(c)

    # Preview works for an unsaved draft page and reflects live HA state
    draft = _sample_screen(enabled=False)
    r = await c.post("/api/screens/unsaved_panel/preview", json={"page": "home", "doc": draft}, headers=headers)
    assert r.status == 200
    body = await r.json()
    assert body["ok"] is True and body["page"] == "home"
    assert any("light~light.lamp~" in m and "~65504~" in m for m in body["messages"])

    # Preview works for screensaver
    r_sv = await c.post("/api/screens/unsaved_panel/preview", json={"page": "screensaver", "doc": draft}, headers=headers)
    assert r_sv.status == 200 and any(m == "pageType~screensaver" for m in (await r_sv.json())["messages"])

    # UI checks: no separate top-level Screens nav tab, Area terminology, no cryptic Can column
    index_html = await (await c.get("/", headers=headers, allow_redirects=False)).text()
    assert 'data-tab="devices"' in index_html
    assert 'data-tab="screens"' not in index_html
    # Agents moved under Settings (#141): no tab of its own, Reports has Conversations
    assert 'data-tab="agents"' not in index_html and 'data-tab="conversations"' not in index_html
    assert '<a href="#reports" data-tab="reports">Reports</a>' in index_html
    assert "Voice agent" not in index_html

    devices_js = await (await c.get("/ui/devices.js")).text()
    screens_js = await (await c.get("/ui/screens.js")).text()
    assert '"Area"' in devices_js
    assert '"Can"' not in devices_js
    assert "mountScreenDesigner" in devices_js and "mountScreenDesigner" in screens_js
    assert "nspanel-lovelace-ui" not in devices_js.lower() and "nspanel-lovelace-ui" not in screens_js.lower()


def test_all_ui_js_modules_parse_and_wasm_preview_renders_in_node():
    """Verify every src/homespeak/core/ui/*.js file parses cleanly as an ES module and render
    real Homespeak screen frames through the MIT WASM preview in Node (reusing cached Screen instances)."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    ui_dir = ROOT / "src" / "homespeak" / "core" / "ui"
    js_files = sorted(ui_dir.glob("*.js"))
    assert len(js_files) >= 4
    for js_file in js_files:
        res = subprocess.run(
            [node, "--input-type=module", "--check"],
            input=js_file.read_text(encoding="utf-8"),
            text=True,
            capture_output=True,
        )
        assert res.returncode == 0, f"{js_file.name} syntax error:\n{res.stderr}"

    # Generate real protocol 1.0 frames from Python render() for every supported page type
    doc = validate("voice_dev", _sample_screen())
    states = {
        "light.lamp": {"state": "on", "attributes": {"friendly_name": "Lamp"}},
        "cover.blinds": {"state": "open", "attributes": {"current_position": 60}},
        "climate.bedroom": {"state": "heat", "attributes": {"current_temperature": 68, "temperature": 70, "hvac_action": "heating"}},
        "sensor.temp": {"state": "72.4", "attributes": {"unit_of_measurement": "°F"}},
        "sensor.humidity": {"state": "48", "attributes": {"unit_of_measurement": "%"}},
        "sensor.power": {"state": "312", "attributes": {"unit_of_measurement": "W"}},
        "binary_sensor.leak": {"state": "off", "attributes": {"device_class": "moisture"}},
    }
    frames = {
        pid: render(doc, pid, states.get, WHEN, unit_system="°F").messages
        for pid in ("screensaver", "home", "controls", "climate", "dash", "door")
    }

    script = f"""
import * as screensMod from {json.dumps((ui_dir / "screens.js").as_uri())};
import * as devicesMod from {json.dumps((ui_dir / "devices.js").as_uri())};

if (typeof screensMod.mountScreenDesigner !== "function") throw new Error("missing mountScreenDesigner");
if (typeof screensMod.mountScreens !== "function") throw new Error("missing mountScreens");
if (typeof devicesMod.mountDevicesList !== "function") throw new Error("missing mountDevicesList");
if (typeof devicesMod.mountDeviceEditor !== "function") throw new Error("missing mountDeviceEditor");

const frames = {json.dumps(frames)};
const s1 = await screensMod.getScreen("sunton-4.3");
const s2 = await screensMod.getScreen("sunton-4.3");
if (s1 !== s2) throw new Error("WASM Screen cache failed to reuse instance");

for (const [pageId, messages] of Object.entries(frames)) {{
  s1.reset().feed(messages);
  const px = s1.pixels();
  let lit = 0;
  for (let i = 0; i < px.length; i += 4) {{
    if (px[i] || px[i + 1] || px[i + 2]) lit++;
  }}
  if (lit < 1000) throw new Error("blank WASM preview for " + pageId);
}}

const big = await screensMod.getScreen("waveshare-7b");
if (big.width !== 1024 || big.height !== 600) throw new Error("wrong waveshare-7b dimensions");
big.reset().feed(frames.dash);
const bigPx = big.pixels();
let bigLit = 0;
for (let i = 0; i < bigPx.length; i += 4) {{
  if (bigPx[i] || bigPx[i + 1] || bigPx[i + 2]) bigLit++;
}}
if (bigLit < 1000) throw new Error("blank waveshare-7b frame");
console.log("ok");
"""
    res = subprocess.run([node, "--input-type=module", "-e", script], text=True, capture_output=True)
    assert res.returncode == 0, f"Node WASM preview check failed:\n{res.stderr}\n{res.stdout}"
    assert "ok" in res.stdout


def test_dom_mount_device_editor_and_screen_designer_regressions():
    """Real Node DOM-mount regression test covering:
    - Must-fix #1: mountDeviceEditor attaches Display section before mounting Screen Designer so .designer-root is non-empty and fires live preview.
    - Must-fix #2: validation-errored screen YAML is NEVER replaced with blankScreenDoc or wiped on save.
    - Should-fix #2: invalid sections JSON error clears when switching pages or toggling Display OFF.
    - Should-fix #3: Data Dashboard structured edits sync into Advanced JSON and valid JSON edits re-render structured cards.
    - Should-fix #5: mountDevicesList ignores stale resolves after unmount; mountDeviceEditor returns a working unmount cleanup.
    - Nit #4: clearing a non-default Page ID when default_page is '' never promotes it to default_page.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    ui_dir = ROOT / "src" / "homespeak" / "core" / "ui"
    sample_doc = validate("voice_dev", _sample_screen())

    script = f"""
// Lightweight DOM stub with accurate parentNode / isConnected semantics.
class FakeEl {{
  constructor(tag) {{
    this.tagName = String(tag).toUpperCase();
    this.nodeType = 1;
    this.parentNode = null;
    this.children = [];
    this.attrs = {{}};
    this.listeners = {{}};
    this.className = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.open = false;
    this._text = "";
  }}
  get isConnected() {{
    let p = this;
    while (p) {{
      if (p === globalThis.document.body) return true;
      p = p.parentNode;
    }}
    return false;
  }}
  get textContent() {{
    if (this.children.length === 0) return this._text;
    return this.children.map((c) => (typeof c === "string" ? c : c.textContent)).join("");
  }}
  set textContent(v) {{
    this.children = [];
    this._text = String(v ?? "");
  }}
  setAttribute(k, v) {{
    this.attrs[k] = String(v);
    if (k === "id") this.id = String(v);
    if (k === "class") this.className = String(v);
    if (k === "open") this.open = true;
    if (k === "hidden") this.hidden = true;
  }}
  getAttribute(k) {{ return this.attrs[k] ?? null; }}
  addEventListener(ev, fn) {{ (this.listeners[ev] ||= []).push(fn); }}
  dispatch(ev, extra = {{}}) {{
    const e = {{ target: this, preventDefault() {{}}, ...extra }};
    for (const fn of this.listeners[ev] || []) fn(e);
  }}
  append(...nodes) {{
    for (const n of nodes) {{
      if (n && typeof n === "object") {{
        if (n.parentNode) n.parentNode.children = n.parentNode.children.filter((x) => x !== n);
        n.parentNode = this;
        this.children.push(n);
      }} else {{
        // like the real DOM: append(null) / replaceChildren(undefined) add the text "null" / "undefined"
        this.children.push(String(n));
      }}
    }}
  }}
  appendChild(n) {{ this.append(n); return n; }}
  replaceChildren(...nodes) {{
    for (const c of this.children) if (c && typeof c === "object") c.parentNode = null;
    this.children = [];
    this._text = "";
    this.append(...nodes);
  }}
  matches(sel) {{
    if (sel.startsWith(".")) return this.className.split(/\\s+/).includes(sel.slice(1));
    if (sel.startsWith("#")) return this.id === sel.slice(1);
    const attrM = sel.match(/^\\[([^=\\]]+)(?:="([^"]*)")?\\]$/);
    if (attrM) {{
      const val = this.attrs[attrM[1]];
      return attrM[2] === undefined ? val !== undefined : val === attrM[2];
    }}
    return this.tagName === sel.toUpperCase();
  }}
  closest(sel) {{
    let p = this;
    while (p && p.nodeType === 1) {{
      if (p.matches(sel)) return p;
      p = p.parentNode;
    }}
    return null;
  }}
  querySelector(sel) {{ return this.querySelectorAll(sel)[0] || null; }}
  querySelectorAll(sel) {{
    const out = [];
    const walk = (node) => {{
      for (const c of node.children) {{
        if (c && typeof c === "object") {{
          if (c.matches(sel)) out.push(c);
          walk(c);
        }}
      }}
    }};
    walk(this);
    return out;
  }}
}}

const body = new FakeEl("body");
globalThis.document = {{
  body,
  activeElement: null,
  createElement: (t) => new FakeEl(t),
  createElementNS: (_ns, t) => new FakeEl(t),
  createTextNode: (t) => String(t),
  getElementById: (id) => body.querySelector("#" + id),
}};
globalThis.CSS = {{ escape: (s) => s }};

function h(tag, attrs = {{}}, ...kids) {{
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {{}})) {{
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (k === "value") el.value = v;
    else if (k === "checked") el.checked = !!v;
    else if (k === "disabled") el.disabled = !!v;
    else if (k === "hidden") el.hidden = !!v;
    else if (k === "open") el.open = !!v;
    else el.setAttribute(k, v === true ? "" : v);
  }}
  for (const c of kids.flat()) {{
    if (c !== null && c !== undefined && c !== false) {{
      if (typeof c === "string" && el.tagName === "TEXTAREA") el.value += c;
      el.append(c);
    }}
  }}
  return el;
}}

const {{ mountDeviceEditor, mountDevicesList }} = await import({json.dumps((ui_dir / "devices.js").as_uri())});
const {{ mountScreenDesigner }} = await import({json.dumps((ui_dir / "screens.js").as_uri())});

// --- 1. Must-fix #1: mountDeviceEditor mounts Screen Designer into CONNECTED DOM and fires live preview ---
const main = new FakeEl("main");
body.append(main);
const calls = [];
const sampleDoc = {json.dumps(sample_doc)};

const api1 = async (method, path, payload) => {{
  calls.push({{ method, path, payload }});
  if (path === "api/devices/voice-jordan") {{
    return {{
      device: {{
        id: "voice-jordan", name: "Bedroom Nightstand", area: "Bedroom", note: "",
        voice: {{ enabled: true, id: "voice-jordan", agent: "rocky", connected: true, secure: true, fw: "1.2", busy: false }},
        display: {{ enabled: true, screen_id: "voice_dev", has_config: true, active: true, board: "sunton-4.3", protocol: "2", error: "", doc: JSON.parse(JSON.stringify(sampleDoc)) }},
      }},
      agents: ["default", "rocky"], default_agent: "default",
    }};
  }}
  if (path === "api/ha/areas") return {{ ok: true, online: true, source: "ha", areas: [{{ area_id: "bedroom", name: "Bedroom" }}] }};
  if (path === "api/ha/entities") return {{ ok: true, online: true, source: "ha", entities: [{{ entity_id: "light.lamp", domain: "light", name: "Lamp" }}] }};
  if (path.endsWith("/preview")) return {{ ok: true, page: payload.page, messages: ["pageType~cardGrid", "entityUpd~Home"] }};
  return {{ ok: true, saved: {{ unchanged: false }} }};
}};

// the device page shows the screen's pages as pictures and a way to the designer, not the designer itself
const navs = [];
const unmount0 = await mountDeviceEditor({{
  h, api: api1, toast: () => {{}}, ask: async () => true, main, navigate: (to) => navs.push(to), deviceId: "voice-jordan", loadHistory: () => {{}},
}});
if (main.querySelector(".designer-root")) throw new Error("the device page still embeds the designer");
if (!main.querySelector(".pages-teaser")) throw new Error("the device page has no page pictures");
const editPages = main.querySelectorAll("button").find((b) => b.textContent === "Edit pages");
if (!editPages) throw new Error("no Edit pages button");
editPages.dispatch("click");
if (navs[0] !== "#devices/voice-jordan/screen") throw new Error("Edit pages went to " + navs[0]);
unmount0();

const unmount1 = await mountDeviceEditor({{
  h, api: api1, toast: () => {{}}, ask: async () => true, main, navigate: () => {{}}, deviceId: "voice-jordan", loadHistory: () => {{}},
  view: "screen",
}});
const designerRoot = main.querySelector(".designer-root");
if (!designerRoot || !designerRoot.isConnected) throw new Error("Must-fix #1: designerRoot not connected");
if (designerRoot.children.length === 0) throw new Error("Must-fix #1: Screen Designer rendered blank!");
if (!designerRoot.querySelector(".page-strip")) throw new Error("Must-fix #1: missing .page-strip");
if (!designerRoot.querySelector(".editor-card")) throw new Error("Must-fix #1: missing .editor-card");
if (!designerRoot.querySelector("[data-preview-canvas]")) throw new Error("Must-fix #1: missing preview canvas");
await new Promise((r) => setTimeout(r, 30));
if (!calls.some((c) => c.path.endsWith("/preview"))) throw new Error("Must-fix #1: live preview did not auto-fire");
if (typeof unmount1 !== "function") throw new Error("Should-fix #5: mountDeviceEditor must return unmount fn");
// null/undefined never show as text (the Area picker once printed "null" under its dropdown)
const strayNull = (root) => {{
  const bad = [];
  const walk = (node) => {{
    for (const c of node.children) {{
      if (typeof c === "string") {{ if (/^(null|undefined)$/.test(c.trim())) bad.push(`${{node.tagName}}.${{node.className}}: ${{c}}`); }}
      else walk(c);
    }}
  }};
  walk(root);
  return bad;
}};
if (strayNull(main).length) throw new Error("designer rendered null/undefined as text: " + strayNull(main));
unmount1();
await mountDeviceEditor({{
  h, api: api1, toast: () => {{}}, ask: async () => true, main, navigate: () => {{}}, deviceId: "voice-jordan", loadHistory: () => {{}},
}});
if (strayNull(main).length) throw new Error("editor rendered null/undefined as text: " + strayNull(main));
const areaCtl = main.querySelector(".area-control");
if (!areaCtl || !areaCtl.querySelector("select")) throw new Error("Area picker missing");
if (areaCtl.textContent.includes("null")) throw new Error("Area picker shows 'null'");
// side is gone: area is a device's only place
if (main.querySelector("#dev-side")) throw new Error("side field still rendered");
if (/bed side|sub-area/i.test(main.textContent)) throw new Error("side label still rendered");
// the activation (wake) sound: on by default even when the server sent no options
const wakeSel = main.querySelector("#wake-sound");
const wakeOn = wakeSel && [...wakeSel.children].find((o) => o.getAttribute && o.getAttribute("selected") !== null && o.getAttribute("selected") !== undefined);
if (!wakeSel || !wakeOn || wakeOn.value !== "soft") throw new Error("activation sound picker missing or not the default");
if (!main.querySelector("#wake-volume") || !main.querySelector("#wake-night-volume")) throw new Error("wake sound volumes missing");

// --- 2. Must-fix #2: validation-errored screen YAML is NEVER replaced with blankScreenDoc or wiped on save ---
const putPayloads = [];
const api2 = async (method, path, payload) => {{
  if (method === "PUT") {{ putPayloads.push(payload); return {{ ok: true, saved: {{ unchanged: false }} }}; }}
  if (path === "api/devices/voice-jordan") {{
    return {{
      device: {{
        id: "voice-jordan", name: "Bedroom", area: "Bedroom", note: "",
        voice: {{ enabled: true, id: "voice-jordan", agent: "rocky", connected: false, secure: false, fw: "", busy: false }},
        display: {{ enabled: true, screen_id: "voice_dev", has_config: true, active: false, board: "sunton-4.3", protocol: "2", error: "screens/voice_dev.yaml: bad yaml", doc: null }},
      }},
      agents: ["default", "rocky"], default_agent: "default",
    }};
  }}
  if (path === "api/ha/areas") return {{ ok: true, online: false, source: "none", areas: [] }};
  if (path === "api/ha/entities") return {{ ok: true, online: false, source: "none", entities: [] }};
  return {{ ok: true }};
}};
const unmount2 = await mountDeviceEditor({{
  h, api: api2, toast: () => {{}}, ask: async () => true, main, navigate: () => {{}}, deviceId: "voice-jordan", loadHistory: () => {{}},
}});
if (main.querySelector(".designer-root")) throw new Error("Must-fix #2: errored screen mounted blank designer!");
if (strayNull(main).length) throw new Error("editor (HA offline) rendered null/undefined as text: " + strayNull(main));
const errAlert = main.querySelector(".signin-err");
if (!errAlert || !errAlert.textContent.includes("bad yaml")) throw new Error("Must-fix #2: config error not surfaced!");
const saveBtn = main.querySelector("[data-save-btn]");
saveBtn.dispatch("click");
await new Promise((r) => setTimeout(r, 20));
if (putPayloads.length !== 1) throw new Error("Must-fix #2: expected Save PUT");
if ("doc" in putPayloads[0].display) throw new Error("Must-fix #2: Save tried to overwrite broken screen YAML with doc!");
if ("side" in putPayloads[0]) throw new Error("Save payload still carries side");
unmount2();

// --- 3. Should-fix #2, #3 & Nit #4: JSON sync, error clearing on page switch, and empty default_page guard ---
const container = new FakeEl("div");
body.append(container);
const errorsSeen = [];
const doc3 = JSON.parse(JSON.stringify(sampleDoc));
doc3.default_page = "";
const ctrl3 = mountScreenDesigner({{
  h,
  api: async () => ({{ ok: true, page: "dash", messages: ["pageType~cardData"] }}),
  toast: () => {{}},
  ask: async () => true,
  container,
  screenId: "voice_dev",
  doc: doc3,
  haEntities: [],
  onErrorChange: (e) => errorsSeen.push(e),
}});

// Switch to Data Dashboard page ("dash")
const stripItems = container.querySelectorAll(".page-strip-item");
const dashStrip = stripItems.find((el) => el.textContent.includes("Dashboard"));
if (!dashStrip) throw new Error("Missing Dashboard in page strip");
dashStrip.dispatch("click");

const jsonTa = container.querySelector("[data-sections-json]");
if (!jsonTa) throw new Error("Missing sections JSON textarea");

// Should-fix #3a: valid JSON edit updates structured section cards in .sections-host
const editedSections = [{{ type: "status", title: "Synced Status", entities: [{{ entity: "binary_sensor.door", name: "Door" }}] }}];
jsonTa.value = JSON.stringify(editedSections, null, 2);
jsonTa.dispatch("input");
const host = container.querySelector(".sections-host");
if (!host || !host.textContent.includes("Synced Status")) throw new Error("Should-fix #3: structured cards did not re-render after valid JSON edit");

// Should-fix #3b: structured edit updates JSON textarea
const secTitleInput = host.querySelectorAll("input").find((i) => i.value === "Synced Status");
if (!secTitleInput) throw new Error("Missing section title input");
secTitleInput.value = "Updated Title";
secTitleInput.dispatch("input");
if (!jsonTa.value.includes("Updated Title")) throw new Error("Should-fix #3: JSON textarea did not sync from structured edit");

// Should-fix #2: enter invalid JSON, then switch page -> onErrorChange("") must fire
jsonTa.value = "{{bad json";
jsonTa.dispatch("input");
if (!errorsSeen[errorsSeen.length - 1]) throw new Error("Should-fix #2: invalid JSON should report error");
const homeStrip = container.querySelectorAll(".page-strip-item").find((el) => el.textContent.includes("Home"));
homeStrip.dispatch("click");
if (errorsSeen[errorsSeen.length - 1] !== "") throw new Error("Should-fix #2: switching page did not clear error");

// The Page ID is no longer typed: it is shown, read-only, under Advanced
const doorStrip = container.querySelectorAll(".page-strip-item").find((el) => el.textContent.includes("Front Door"));
doorStrip.dispatch("click");
if (container.querySelectorAll("input").some((i) => i.value === "door")) throw new Error("Page ID is still an input");
if (!container.querySelectorAll("code").some((c) => c.textContent === "door")) throw new Error("Page ID not shown");
if (doc3.default_page !== "") throw new Error("Nit #4: doorbell page was promoted to default_page: " + doc3.default_page);
// the strip groups pages by how the screen reaches them
const groups = container.querySelectorAll(".strip-group").map((g) => g.textContent);
if (groups.join("|") !== "When idle|Swipe order|Pop-ups" && !groups.includes("Opened from a button")) throw new Error("strip groups: " + groups);
ctrl3.destroy();

// --- 3b. Removing a data row: that row goes (not another), its card and Remove button name it, a bar offers Undo,
// and the same entity's alert rule elsewhere on the screen is offered for removal too (it kept "UNAS media share
// not mounted" on the preview).
async function removeUnas(answer) {{
  const doc = {{ ...JSON.parse(JSON.stringify(sampleDoc)), default_page: "srv", pages: [
    {{ id: "srv", type: "data", title: "Servers", hidden: false, layout: "full", sections: [
      {{ type: "status", title: "Services", entities: [
        {{ entity: "binary_sensor.server", name: "Server" }},
        {{ entity: "sensor.frigate_status", name: "Frigate" }},
        {{ entity: "binary_sensor.unas_mounted", name: "UNAS media share" }},
        {{ entity: "sensor.ups", name: "UPS" }},
      ] }},
    ] }},
    {{ id: "probs", type: "data", title: "Problems", hidden: false, layout: "full", sections: [
      {{ type: "alerts", title: "Alerts", rules: [
        {{ entity: "binary_sensor.server", state: "off", severity: "critical", title: "Server down" }},
        {{ entity: "binary_sensor.unas_mounted", state: "off", severity: "serious", title: "UNAS media share not mounted" }},
      ] }},
    ] }},
  ] }};
  const asked = [];
  const box = new FakeEl("div");
  body.append(box);
  const ctrl = mountScreenDesigner({{
    h, api: async () => ({{ ok: true, page: "srv", messages: [] }}), toast: () => {{}},
    ask: async (q) => {{ asked.push(q); return answer; }}, container: box, screenId: "lab", doc, haEntities: [],
  }});
  const heads = box.querySelectorAll(".data-item-head").map((el) => el.textContent);
  if (heads[2] !== "UNAS media sharebinary_sensor.unas_mounted") throw new Error("card heads: " + heads);
  const card = box.querySelectorAll(".data-item-card").find((c) => c.querySelector(".data-item-head").textContent.startsWith("UNAS"));
  const rm = card.querySelectorAll("button").find((b) => b.textContent === "Remove");
  if (rm.getAttribute("aria-label") !== "Remove UNAS media share") throw new Error("Remove does not name its row");
  rm.dispatch("click");
  await new Promise((r) => setTimeout(r, 10));
  return {{ doc, asked, box, ctrl }};
}}
const rowNames = (doc) => doc.pages[0].sections[0].entities.map((e) => e.name).join(",");
{{
  const {{ doc, asked, box, ctrl }} = await removeUnas(true);
  if (rowNames(doc) !== "Server,Frigate,UPS") throw new Error("wrong rows left: " + rowNames(doc));
  if (asked.length !== 1 || !asked[0].items.some((i) => i.includes("UNAS media share not mounted"))) throw new Error("alert rule not offered: " + JSON.stringify(asked));
  const rules = doc.pages[1].sections[0].rules.map((r) => r.title).join(",");
  if (rules !== "Server down") throw new Error("alert rule not removed: " + rules);
  const bar = box.querySelector(".undo-bar");
  if (!bar || !bar.textContent.includes("Removed UNAS media share and 1 more.")) throw new Error("no undo bar: " + (bar && bar.textContent));
  bar.querySelector("button").dispatch("click");
  if (rowNames(doc) !== "Server,Frigate,UNAS media share,UPS") throw new Error("undo did not put the row back in place: " + rowNames(doc));
  if (doc.pages[1].sections[0].rules.length !== 2 || doc.pages[1].sections[0].rules[1].title !== "UNAS media share not mounted") throw new Error("undo did not put the rule back");
  if (box.querySelector(".undo-bar")) throw new Error("undo bar still shown after undo");
  ctrl.destroy();
}}
{{
  const {{ doc, box, ctrl }} = await removeUnas(null);
  if (rowNames(doc) !== "Server,Frigate,UPS") throw new Error("row not removed when the alert is kept");
  if (doc.pages[1].sections[0].rules.length !== 2) throw new Error("alert rule removed although the answer was cancel");
  if (!box.querySelector(".undo-bar").textContent.includes("Removed UNAS media share.")) throw new Error("undo bar missing");
  // any other change ends the undo
  box.querySelectorAll(".data-item-card")[0].querySelectorAll("input")[1].dispatch("input");
  if (!box.querySelector(".undo-bar").hidden) throw new Error("undo bar outlived the next change");
  ctrl.destroy();
}}

// --- 3c. Data sections collapse to their header (name, a short summary), all at once too, and stay so in the
// browser per screen; a collapsed section still shows that it has unsaved changes or the preview's error.
{{
  const store = new Map();
  globalThis.localStorage = {{ getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, String(v)) }};
  const page = () => ({{ id: "srv", type: "data", title: "Servers", hidden: false, layout: "top-bottom", sections: [
    {{ type: "stats", title: "Power", entities: [{{ entity: "sensor.power", name: "Power" }}] }},
    {{ type: "status", title: "Services", entities: [{{ entity: "binary_sensor.a", name: "A" }}, {{ entity: "binary_sensor.b", name: "B" }}] }},
  ] }});
  const saved = {{ ...JSON.parse(JSON.stringify(sampleDoc)), default_page: "srv", pages: [page()] }};
  let failWith = "";
  const mount = (doc, box) => mountScreenDesigner({{
    h, api: async () => {{ if (failWith) throw new Error(failWith); return {{ ok: true, page: "srv", messages: [] }}; }},
    toast: () => {{}}, ask: async () => true, container: box, screenId: "lab", doc, saved, haEntities: [],
  }});
  const doc = JSON.parse(JSON.stringify(saved));
  const box = new FakeEl("div");
  body.append(box);
  let ctrl = mount(doc, box);
  const card = (name) => box.querySelectorAll(".section-card").find((c) => c.querySelector(".section-name").textContent === name);
  const mark = (name, which) => card(name).querySelector(`[data-mark-${{which}}]`);
  if (mark("Services", "unsaved").hidden !== true) throw new Error("an unchanged section is marked unsaved");
  card("Services").querySelector(".section-toggle").dispatch("click");
  if (!card("Services").className.includes("collapsed")) throw new Error("Services did not collapse");
  if (card("Services").querySelectorAll("input").length) throw new Error("a collapsed section still shows its rows");
  if (card("Services").querySelector(".section-sum").textContent !== "2 rows") throw new Error("no row count on the header");
  if (card("Power").className.includes("collapsed")) throw new Error("the other section collapsed too");
  if (store.get("homespeak.screen-collapsed.lab") !== JSON.stringify({{ srv: [1] }})) throw new Error("not kept: " + store.get("homespeak.screen-collapsed.lab"));

  // a change to the collapsed section shows on its header
  doc.pages[0].sections[1].entities.pop();
  card("Power").querySelector("input").dispatch("input");   // any edit runs the marks
  if (mark("Services", "unsaved").hidden !== false) throw new Error("collapsed section with a change is not marked unsaved");
  if (mark("Power", "unsaved").hidden !== true) throw new Error("unchanged Power marked unsaved");

  // the preview's error names the collapsed section: its header says so, and a good preview clears it
  failWith = "pages[0] (srv).sections[1].entities[0].entity must be an entity id";
  card("Power").querySelector("input").dispatch("input");
  await new Promise((r) => setTimeout(r, 350));
  if (mark("Services", "error").hidden !== false) throw new Error("collapsed section with an error is not marked");
  if (mark("Power", "error").hidden !== true) throw new Error("the error mark is on the wrong section");
  failWith = "";
  card("Power").querySelector("input").dispatch("input");
  await new Promise((r) => setTimeout(r, 350));
  if (mark("Services", "error").hidden !== true) throw new Error("the error mark outlived the error");

  // collapse all, expand all
  const allBtn = () => box.querySelector(".sections-host-head").querySelector("button");
  const nCollapsed = () => box.querySelectorAll(".section-card").filter((c) => c.className.includes("collapsed")).length;
  if (allBtn().textContent !== "Collapse all") throw new Error("all button: " + allBtn().textContent);
  allBtn().dispatch("click");
  if (nCollapsed() !== 2) throw new Error("collapse all");
  if (allBtn().textContent !== "Expand all") throw new Error("all button after collapse: " + allBtn().textContent);
  allBtn().dispatch("click");
  if (nCollapsed() !== 0) throw new Error("expand all");

  // kept per screen: a new designer on the same screen opens with Services collapsed
  card("Services").querySelector(".section-toggle").dispatch("click");
  ctrl.destroy();
  const box2 = new FakeEl("div");
  body.append(box2);
  ctrl = mount(JSON.parse(JSON.stringify(saved)), box2);
  const again = box2.querySelectorAll(".section-card").find((c) => c.querySelector(".section-name").textContent === "Services");
  if (!again.className.includes("collapsed")) throw new Error("collapsed state not kept for the screen");
  ctrl.destroy();
  delete globalThis.localStorage;
}}

// --- 4. Should-fix #5: mountDevicesList ignores stale resolution after root is detached ---
const resolvers = [];
const slowApi = () => new Promise((r) => {{ resolvers.push(r); }});
const listPromise = mountDevicesList({{ h, api: slowApi, toast: () => {{}}, ask: async () => true, main, navigate: () => {{}} }});
const replacement = h("div", {{ class: "other-tab" }}, "Other Tab");
main.replaceChildren(replacement);
for (const r of resolvers) r({{ logical_devices: [], agents: [], default_agent: "default", voice: null, screens_engine: false, areas: [] }});
await listPromise;
if (!main.querySelector(".other-tab") || main.querySelector(".devices-list-root")) {{
  throw new Error("Should-fix #5: stale mountDevicesList overwrote newly active tab");
}}

console.log("dom-ok");
"""
    res = subprocess.run([node, "--input-type=module", "-e", script], text=True, capture_output=True)
    assert res.returncode == 0, f"Node DOM-mount regression test failed:\n{res.stderr}\n{res.stdout}"
    assert "dom-ok" in res.stdout


# ---------------------------------------------------------------- the wake sound (activation sound)
async def test_wake_sound_saves_per_device_and_reaches_the_voice_engine(device_api):
    c = device_api
    headers = await _signin(c)
    detail = await (await c.get("/api/devices/voice-mac", headers=headers)).json()
    assert detail["device"]["voice"]["wake_sound"] == {"sound": "soft", "volume": 5, "night_volume": 2}
    opts = detail["wake_sounds"]
    assert [s["id"] for s in opts["sounds"]] == ["soft", "bell", "low"] and opts["max_volume"] == 8
    assert opts["night"] == {"start": "21:00", "end": "07:00"}

    r = await c.put("/api/devices/voice-mac", headers=headers,
                    json={"voice": {"enabled": True, "wake_sound": {"sound": "bell", "volume": 6, "night_volume": 0}}})
    assert r.status == 200, await r.text()
    raw = yaml.safe_load((c.cfg / "devices.yaml").read_text())["devices"]["voice-mac"]
    assert raw["wake_sound"] == {"sound": "bell", "volume": 6, "night_volume": 0}
    assert load_home(c.cfg, env=ENV).devices["voice-mac"].wake_sound.at(True) == {"sound": "off", "volume": 0}
    got = (await (await c.get("/api/devices/voice-mac", headers=headers)).json())["device"]["voice"]["wake_sound"]
    assert got == {"sound": "bell", "volume": 6, "night_volume": 0}

    # a save that doesn't mention it keeps it; the defaults again write nothing
    r = await c.put("/api/devices/voice-mac", headers=headers, json={"note": "desk"})
    assert r.status == 200
    assert "wake_sound" in yaml.safe_load((c.cfg / "devices.yaml").read_text())["devices"]["voice-mac"]
    r = await c.put("/api/devices/voice-mac", headers=headers,
                    json={"voice": {"enabled": True, "wake_sound": {"sound": "soft", "volume": 5, "night_volume": 2}}})
    assert r.status == 200
    assert "wake_sound" not in yaml.safe_load((c.cfg / "devices.yaml").read_text())["devices"]["voice-mac"]

    # a bad value is refused and nothing is written
    before = (c.cfg / "devices.yaml").read_text()
    for bad in ({"sound": "klaxon"}, {"volume": 12}):
        r = await c.put("/api/devices/voice-mac", headers=headers, json={"voice": {"enabled": True, "wake_sound": bad}})
        assert r.status == 422 and "wake_sound" in (await r.json())["error"]
    assert (c.cfg / "devices.yaml").read_text() == before

    # the page's preview files are served
    r = await c.get("/ui/wake/soft.wav")
    assert r.status == 200 and (await r.read())[:4] == b"RIFF"


# ---------------------------------------------------------------- which device answers a shared wake (#83)
async def test_wake_priority_saves_per_device_and_reaches_the_voice_engine(device_api):
    c = device_api
    headers = await _signin(c)
    detail = await (await c.get("/api/devices/voice-mac", headers=headers)).json()
    assert detail["device"]["voice"]["wake_priority"] == 0
    r = await c.put("/api/devices/voice-mac", headers=headers, json={"voice": {"enabled": True, "wake_priority": 1}})
    assert r.status == 200, await r.text()
    assert yaml.safe_load((c.cfg / "devices.yaml").read_text())["devices"]["voice-mac"]["wake_priority"] == 1
    assert load_home(c.cfg, env=ENV).devices["voice-mac"].wake_priority == 1
    got = (await (await c.get("/api/devices/voice-mac", headers=headers)).json())["device"]["voice"]
    assert got["wake_priority"] == 1
    # a save that doesn't mention it keeps it; 0 writes nothing
    r = await c.put("/api/devices/voice-mac", headers=headers, json={"note": "desk"})
    assert yaml.safe_load((c.cfg / "devices.yaml").read_text())["devices"]["voice-mac"]["wake_priority"] == 1
    r = await c.put("/api/devices/voice-mac", headers=headers, json={"voice": {"enabled": True, "wake_priority": 0}})
    assert r.status == 200
    assert "wake_priority" not in yaml.safe_load((c.cfg / "devices.yaml").read_text())["devices"]["voice-mac"]
    before = (c.cfg / "devices.yaml").read_text()
    for bad in (12, "high", 1.5, True):
        r = await c.put("/api/devices/voice-mac", headers=headers,
                        json={"voice": {"enabled": True, "wake_priority": bad}})
        assert r.status == 422 and "wake_priority" in (await r.json())["error"], bad
    assert (c.cfg / "devices.yaml").read_text() == before



async def test_off_switches_save_per_device_and_reach_the_voice_engine(device_api):
    """`off:` (D124): what the owner switched off; only offs, kept as names, and nothing written for none."""
    c = device_api
    headers = await _signin(c)
    detail = await (await c.get("/api/devices/voice-mac", headers=headers)).json()
    assert detail["device"]["off"] == []
    r = await c.put("/api/devices/voice-mac", headers=headers, json={"off": ["media", "notices"]})
    assert r.status == 200, await r.text()
    assert yaml.safe_load((c.cfg / "devices.yaml").read_text())["devices"]["voice-mac"]["off"] == ["media", "notices"]
    assert load_home(c.cfg, env=ENV).devices["voice-mac"].off == ("media", "notices")
    got = (await (await c.get("/api/devices/voice-mac", headers=headers)).json())["device"]
    assert got["off"] == ["media", "notices"]
    assert got["caps"]["media"]["state"] in ("no", "unknown")      # not linked in this test: unknown stays unknown
    r = await c.put("/api/devices/voice-mac", headers=headers, json={"note": "desk"})     # not mentioned: kept
    assert yaml.safe_load((c.cfg / "devices.yaml").read_text())["devices"]["voice-mac"]["off"] == ["media", "notices"]
    r = await c.put("/api/devices/voice-mac", headers=headers, json={"off": []})
    assert r.status == 200 and "off" not in yaml.safe_load((c.cfg / "devices.yaml").read_text())["devices"]["voice-mac"]
    before = (c.cfg / "devices.yaml").read_text()
    for bad in ("", [1], {"media": True}, [""]):
        r = await c.put("/api/devices/voice-mac", headers=headers, json={"off": bad})
        assert r.status == 422 and "off" in (await r.json())["error"], bad
    assert (c.cfg / "devices.yaml").read_text() == before

# ---------------------------------------------------------------- Settings > Household: night hours
async def test_night_hours_save_only_the_night_line_of_voice_yaml(device_api):
    c = device_api
    headers = await _signin(c)
    voice = c.cfg / "voice" / "voice.yaml"
    before = voice.read_text()
    assert "night:" in before
    got = await (await c.get("/api/settings/household", headers=headers)).json()
    assert got["night"] == {"start": "21:00", "end": "07:00"} and got["default_agent"]

    r = await c.put("/api/settings/night", headers=headers, json={"start": "22:30", "end": "6:45"})
    assert r.status == 200, await r.text()
    after = voice.read_text()
    night_lines = [ln for ln in after.splitlines() if ln.startswith("night:")]
    assert night_lines == ['night: { start: "22:30", end: "06:45" }']
    # nothing else in the file changed, comments included
    strip = lambda t: [ln for ln in t.splitlines() if not ln.startswith("night:")]  # noqa: E731
    assert strip(after) == strip(before)
    assert load_home(c.cfg, env=ENV).night.start_min == 22 * 60 + 30
    assert (await (await c.get("/api/settings/household", headers=headers)).json())["night"] == {"start": "22:30", "end": "06:45"}

    # a block mapping with other keys keeps them
    voice.write_text(after.replace('night: { start: "22:30", end: "06:45" }',
                                   "night:\n  start: \"21:00\"\n  end: \"07:00\"\n  reply_volume: 3\n"))
    r = await c.put("/api/settings/night", headers=headers, json={"start": "23:00", "end": "07:30"})
    assert r.status == 200
    assert 'night: { reply_volume: 3, start: "23:00", end: "07:30" }' in voice.read_text()
    assert load_home(c.cfg, env=ENV).night.reply_volume == 3

    for bad in ({"start": "25:00", "end": "07:00"}, {"start": "07:00", "end": "07:00"}, {"start": "", "end": "x"}):
        r = await c.put("/api/settings/night", headers=headers, json=bad)
        assert r.status == 422
    # settings are for people signed in, not API tokens
    r = await c.put("/api/settings/night", json={"start": "22:00", "end": "07:00"}, headers=H)
    assert r.status in (401, 403)
