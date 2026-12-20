# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""HAClient against a minimal HA WebSocket server."""
import asyncio
import json

from aiohttp import web

from homespeak.voice.ha.cli import main as ents_main
from homespeak.voice.ha.client import HAClient


def ha_app(calls, token="good"):
    async def ws_handler(req):
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        await ws.send_json({"type": "auth_required"})
        auth = await ws.receive_json()
        if auth.get("access_token") != token:
            await ws.send_json({"type": "auth_invalid"})
            await ws.close()
            return ws
        await ws.send_json({"type": "auth_ok"})
        req.app["ws"] = ws
        async for m in ws:
            d = json.loads(m.data)
            t, mid = d["type"], d["id"]
            calls.append(d)
            res = {"config/area_registry/list": [{"area_id": "bedroom", "name": "Bedroom"}],
                   "config/device_registry/list": [{"id": "d1", "area_id": "bedroom"}],
                   "config/entity_registry/list": [{"entity_id": "light.lamp_left", "area_id": None, "device_id": "d1"},
                                                   {"entity_id": "light.other", "area_id": "hall"}],
                   "get_states": [{"entity_id": "light.lamp_left", "state": "on", "attributes": {"friendly_name": "Lamp"}},
                                  {"entity_id": "light.other", "state": "off", "attributes": {}}],
                   "config/entity_registry/list_for_display": {"entity_categories": {}, "entities": [
                       {"ei": "sensor.office_temp", "pl": "bthome", "dp": 0},
                       {"ei": "sensor.eco2", "pl": "mqtt"},
                       {"ei": "sensor.bad", "dp": "2"}]},
                   "get_config": {"latitude": 10.04321, "longitude": -20.06789, "time_zone": "America/Los_Angeles",
                                  "location_name": "Home", "version": "2026.12.1"},
                   "homeassistant/expose_entity/list": {"exposed_entities": {
                       "light.lamp_left": {"conversation": True, "cloud.alexa": False},
                       "light.other": {"conversation": False}, "switch.x": {"cloud.google_assistant": True}}},
                   }.get(t)
            if t == "call_service" and d.get("return_response"):
                res = {"context": {"id": "x"}, "response": {"weather.home": {"forecast": [{"temperature": 5}]}}}
            if t == "call_service" and d.get("domain") == "bad":
                await ws.send_json({"id": mid, "type": "result", "success": False, "error": {"message": "nope"}})
                continue
            await ws.send_json({"id": mid, "type": "result", "success": True, "result": res})
        return ws

    app = web.Application()
    app.router.add_get("/api/websocket", ws_handler)
    return app


async def test_client_snapshot_watch_and_calls(aiohttp_server, caplog):
    caplog.set_level("INFO")
    calls = []
    app = ha_app(calls)
    srv = await aiohttp_server(app)
    c = HAClient(str(srv.make_url("/")), "good")
    await c.connect_once()
    assert c.connected and c.state("light.lamp_left")["state"] == "on"
    assert c.home.describe() == "about 10.0° N, 20.1° W, time zone America/Los_Angeles"
    assert "10.0" not in caplog.text and "20.1" not in caplog.text and "10.04" not in caplog.text          # never logged
    snap = await c.snapshot()
    assert snap.area_of("light.lamp_left") == "bedroom"        # via its device
    c.watch({"light.lamp_left"})
    assert c.state("light.other") is None
    seen = []
    c.on_state = lambda eid, st: seen.append((eid, st and st["state"]))
    ws = app["ws"]
    await ws.send_json({"type": "event", "event": {"event_type": "state_changed", "data": {
        "entity_id": "light.lamp_left", "new_state": {"state": "off", "attributes": {}}}}})
    await ws.send_json({"type": "event", "event": {"event_type": "state_changed", "data": {
        "entity_id": "light.other", "new_state": {"state": "on", "attributes": {}}}}})
    await asyncio.sleep(0.05)
    assert seen == [("light.lamp_left", "off")]
    await c.call_service("light", "turn_on", {"brightness_pct": 20}, {"entity_id": ["light.lamp_left"]})
    assert calls[-1] == {"type": "call_service", "domain": "light", "service": "turn_on",
                         "service_data": {"brightness_pct": 20}, "target": {"entity_id": ["light.lamp_left"]},
                         "id": calls[-1]["id"]}
    r = await c.call_service("weather", "get_forecasts", {"type": "daily"}, {"entity_id": ["weather.home"]},
                             return_response=True)
    assert r == {"weather.home": {"forecast": [{"temperature": 5}]}} and calls[-1]["return_response"] is True
    try:
        await c.call_service("bad", "x")
        raise AssertionError("should fail")
    except Exception as e:
        assert "nope" in str(e)
    await c.close()


async def test_client_display_precision_for_screens(aiohttp_server, monkeypatch):
    calls = []
    app = ha_app(calls)
    srv = await aiohttp_server(app)
    plain = HAClient(str(srv.make_url("/")), "good")
    await plain.connect_once()
    assert not any(c["type"] == "config/entity_registry/list_for_display" for c in calls)   # the voice engine
    assert plain.display_precision("sensor.office_temp") is None
    await plain.close()

    calls.clear()
    c = HAClient(str(srv.make_url("/")), "good", display_precision=True)
    await c.connect_once()
    assert c.display_precision("sensor.office_temp") == 0
    assert c.display_precision("sensor.eco2") is None and c.display_precision("sensor.bad") is None
    assert {"type": "subscribe_events", "event_type": "entity_registry_updated", "id": calls[-1]["id"]} in calls
    # a registry change reads the precisions again, once for a burst
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s: real_sleep(0))
    before = sum(1 for d in calls if d["type"] == "config/entity_registry/list_for_display")
    for _ in range(3):
        await app["ws"].send_json({"type": "event", "event": {"event_type": "entity_registry_updated", "data": {
            "action": "update", "entity_id": "sensor.office_temp", "changes": {"options": {}}}}})
    for _ in range(50):
        await real_sleep(0.01)
        if sum(1 for d in calls if d["type"] == "config/entity_registry/list_for_display") > before:
            break
    await real_sleep(0.05)
    assert sum(1 for d in calls if d["type"] == "config/entity_registry/list_for_display") == before + 1
    await c.close()


async def test_client_bad_token(aiohttp_server):
    srv = await aiohttp_server(ha_app([]))
    c = HAClient(str(srv.make_url("/")), "bad")
    try:
        await c.connect_once()
        raise AssertionError("should fail")
    except Exception as e:
        assert "authentication" in str(e)
    await c.close()


def test_ents_cli_offline(capsys):
    from pathlib import Path
    root = Path(__file__).parent.parent
    ents_main(["--entities", str(root / "evals/house/entities.yaml"), "--snapshot", str(root / "evals/ha/snapshot.json"), "check"])
    out = capsys.readouterr().out
    assert "OK" in out
    ents_main(["--entities", str(root / "evals/house/entities.yaml"), "--snapshot", str(root / "evals/ha/snapshot.json"),
               "show", "bedroom"])
    out = capsys.readouterr().out
    assert "light.bedside_lamp_north" in out and "mine:voice-jordan" in out


async def test_client_check_assist_list_and_track(aiohttp_server):
    """Settings' Test connection, the Voice access import (HA's "Exposed to Assist") and watching newly exposed
    entities with their current state."""
    calls = []
    srv = await aiohttp_server(ha_app(calls))
    c = HAClient(str(srv.make_url("/")), "good")
    c.watch({"light.lamp_left"})
    await c.connect_once()
    assert c.state("light.other") is None
    await c.track({"light.lamp_left", "light.other"})
    assert c.state("light.other")["state"] == "off"
    c.watch({"light.lamp_left"})
    assert c.state("light.other") is None
    await c.track({"light.lamp_left"}, {"light"})                  # a whole domain just watched (a screen's weather)
    assert c.state("light.other")["state"] == "off"
    res = await c.check()
    assert res["ok"] and res["entities"] == 2 and "latitude" not in str(res)
    assert await c.assist_exposed() == {"light.lamp_left"}
    assert calls[-1]["type"] == "homeassistant/expose_entity/list"
    await c.close()


def test_snapshot_keeps_device_names_categories_and_aliases():
    from homespeak.voice.ha.snapshot import Snapshot
    s = Snapshot.from_ha([{"area_id": "k", "name": "Kitchen"}],
                         [{"id": "d1", "area_id": "k", "name": "Hue bulb", "name_by_user": "Island"}],
                         [{"entity_id": "light.x", "device_id": "d1", "entity_category": None,
                           "aliases": ["island lights"]}],
                         [{"entity_id": "light.x", "state": "on", "attributes": {"latitude": 1.0}}])
    assert s.devices == {"d1": "Island"} and s.entities["light.x"]["aliases"] == ["island lights"]
    assert Snapshot.from_json(s.to_json()).devices == {"d1": "Island"}
    assert "devices" not in Snapshot().to_json()          # the evals' committed snapshots stay as they are
