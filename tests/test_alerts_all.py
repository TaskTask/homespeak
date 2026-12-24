# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A banner for every screen by MQTT (D135): `"to": {"screens": "all"}` reaches the enabled screens that haven't
opted out, aren't quiet at night, are linked now and draw banners; the rest are skipped and counted."""
import json
import logging

import pytest
import yaml
from aiohttp import web

from homespeak.core import firmware
from homespeak.screens import mqtt_alerts
from homespeak.screens.model import ScreenError, validate
from homespeak.screens.mqtt_alerts import RateLimit, parse
from homespeak.voice.devices.hub import Hub
from homespeak.voice.turnlog.store import TurnLog

from test_chain_and_hub import FakeLink
from test_screens import NIGHT, WHEN, engine, sample, write_screen

BIRD = {"title": "Steller's Jay", "icon": "mdi:bird", "category": "birds", "source_label": "BirdNET",
        "dedupe": "birdnet-stejay"}
BANNER_FW = "v0.3-40-g17d59a4"     # a release build 38 (the feed below)
OLD_FW = "v0.3-30-gc1b3998"       # build 36: before banners


# ---------------------------------------------------------------- the payload
@pytest.mark.parametrize("to", ["all", "ALL", {"screens": "all"}, {"screens": " All "}])
def test_all_is_taken_as_every_screen(to):
    body = parse(json.dumps({**BIRD, "to": to}))
    assert mqtt_alerts.is_all(body) and body["to"] == {"screens": "all"}


def test_mqtt_alert_to_all_makes_a_bare_message_go_everywhere(monkeypatch):
    monkeypatch.setenv("MQTT_ALERT_TO", "all")
    assert mqtt_alerts.is_all(parse(json.dumps(BIRD)))
    monkeypatch.setenv("MQTT_ALERT_TO", "office, all")    # all among names isn't every screen
    assert parse(json.dumps(BIRD))["to"] == {"screens": ["office", "all"]}
    monkeypatch.delenv("MQTT_ALERT_TO")
    with pytest.raises(mqtt_alerts.Refused, match="never every screen"):
        parse(json.dumps(BIRD))


def test_the_safeguards_still_apply_to_all():
    with pytest.raises(mqtt_alerts.Refused, match="retained"):
        parse(json.dumps({**BIRD, "to": "all"}), retain=True)
    with pytest.raises(mqtt_alerts.Refused, match="over 4096"):
        parse(json.dumps({**BIRD, "to": "all", "text": "x" * 5000}))
    with pytest.raises(mqtt_alerts.Refused, match="only banners"):
        parse(json.dumps({**BIRD, "to": "all", "show": "card"}))


def test_the_summary_line():
    assert mqtt_alerts.summary(["office"], {"offline": ["kitchen"], "opted out": [], "no banner": ["hall"]}) == \
        "delivered to 1 (office); skipped 2 (offline: kitchen; no banner: hall)"
    assert mqtt_alerts.summary([], {}) == "delivered to 0; skipped 0"


# ---------------------------------------------------------------- the screen file
def test_all_alerts_is_kept_only_when_off():
    assert "all_alerts" not in validate("office", sample())
    assert "all_alerts" not in validate("office", {**sample(), "all_alerts": True})
    assert validate("office", {**sample(), "all_alerts": False})["all_alerts"] is False
    with pytest.raises(ScreenError, match="all_alerts"):
        validate("office", {**sample(), "all_alerts": "no"})


def screens_house(tmp_path):
    (tmp_path / "voice").mkdir()
    (tmp_path / "voice" / "voice.yaml").write_text("night: { start: '22:30', end: '06:30' }\n")
    (tmp_path / "devices.yaml").write_text(yaml.safe_dump({"devices": {
        "voice-left": {"capabilities": ["voice"], "screen": "voice_dev", "quiet": "always"}}}))
    write_screen(tmp_path, {**sample(), "topic": "office", "paired_voice": ""}, name="office")
    write_screen(tmp_path, {**sample(), "topic": "den", "paired_voice": "", "all_alerts": False}, name="den")
    write_screen(tmp_path, {**sample(enabled=False), "topic": "attic", "paired_voice": ""}, name="attic")


def test_the_engine_picks_enabled_screens_that_take_them_and_not_a_nightstand_at_night(tmp_path):
    screens_house(tmp_path)
    eng, _ = engine(tmp_path, sample(), now=WHEN)          # voice_dev: the nightstand (quiet: always)
    ok, skipped = eng.all_alert_screens()
    assert ok == ["office", "voice_dev"]
    assert skipped == {"not enabled": ["attic"], "opted out": ["den"], "quiet at night": []}
    eng._now = lambda: NIGHT
    ok, skipped = eng.all_alert_screens()
    assert ok == ["office"] and skipped["quiet at night"] == ["voice_dev"]


# ---------------------------------------------------------------- the voice engine: linked now, draws banners
def feed(tmp_path):
    def rel(build, commit):
        return {"manifest": {"build": build, "commit": commit, "images": [
            {"board": "rpi-hdmi-1024x600", "variant": "std", "version": f"v0.3-x-g{commit[:7]}"}]}}
    path = tmp_path / "data" / "firmware" / "feed.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"releases": {"TaskTask/homespeak-hardware": {
        "1": rel(36, "c1b3998" + "0" * 33), "2": rel(38, "17d59a4" + "0" * 33)}}}))
    return path


def test_release_build_reads_the_feed(tmp_path):
    path = feed(tmp_path)
    assert firmware.release_build(BANNER_FW, path) == 38
    assert firmware.release_build(OLD_FW, path) == 36
    assert firmware.release_build("v0.3-40-g17d59a4-dirty", path) is None   # a local build
    assert firmware.release_build("dev", path) is None
    assert firmware.release_build("v0.3-1-gdeadbee", path) is None           # not a release we know
    assert firmware.release_build(BANNER_FW, tmp_path / "missing.json") is None


@pytest.fixture
def hub(cfg, services, toolset, tmp_path, monkeypatch):
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path / "data"))
    feed(tmp_path)
    return Hub(cfg, services, toolset, lambda n: None, TurnLog(None))


async def linked(h, name, **hello):
    link = FakeLink()
    scr = await h.screen_connected(name, link)
    await h.screen_message(scr, {"t": "hello", **hello})
    return link


async def test_banner_now_keeps_linked_screens_that_draw_banners(hub):
    await linked(hub, "nightstand-left", fw=BANNER_FW, proto={"major": 1, "minor": 1})
    await linked(hub, "nightstand-right", fw=OLD_FW, proto={"major": 1, "minor": 1})
    await linked(hub, "office", proto={"major": 1, "minor": 12})
    await linked(hub, "den", fw="dev", caps={"banner": True})
    keep, skipped = hub.banner_now(["nightstand-left", "nightstand-right", "office", "den", "kitchen"])
    assert keep == ["nightstand-left", "office", "den"]
    assert skipped == {"offline": ["kitchen"], "no banner": ["nightstand-right"]}


async def test_the_control_api_sends_it_only_to_those(hub, cfg, services, aiohttp_client):
    from homespeak.voice.app import Server
    from homespeak.voice.auth import DeviceAuth
    from homespeak.voice.control import control_app
    left = await linked(hub, "nightstand-left", fw=BANNER_FW)
    right = await linked(hub, "nightstand-right", fw=OLD_FW)
    srv = Server(cfg, services, hub, TurnLog(None), DeviceAuth({}))
    ctl = await aiohttp_client(control_app(srv, lambda: cfg, "ctl"))
    auth = {"Authorization": "Bearer ctl"}
    ev = {**BIRD, "kind": "alert", "show": "banner", "to": {"screens": ["nightstand-left", "nightstand-right", "x"]}}
    r = await ctl.post("/events", headers=auth, json={"via": "Home Assistant (MQTT)", "event": ev,
                                                       "reach": "banner_now"})
    body = await r.json()
    assert r.status == 202 and body["delivered"] == ["nightstand-left"]
    assert body["skipped"] == {"offline": ["x"], "no banner": ["nightstand-right"]}
    assert [m["t"] for m in left.text if m["t"] == "notice"] == ["notice"]
    assert not [m for m in right.text if m["t"] == "notice"]
    # it is up for nightstand-left only: the other screen linking again (on new firmware) doesn't get it
    again = await linked(hub, "nightstand-right", fw=BANNER_FW)
    assert not [m for m in again.text if m["t"] == "notice"]
    # nobody can take it: nothing goes up
    r = await ctl.post("/events", headers=auth, json={"via": "x", "reach": "banner_now",
                                                       "event": {**ev, "to": {"screens": ["x"]}}})
    body = await r.json()
    assert r.status == 202 and body["id"] is None and body["delivered"] == []
    assert len(hub.events.active()) == 1
    # only for banners, and only a reach the engine knows
    r = await ctl.post("/events", headers=auth, json={"via": "x", "reach": "banner_now",
                                                       "event": {**ev, "show": "card"}})
    assert r.status == 422
    r = await ctl.post("/events", headers=auth, json={"via": "x", "reach": "everyone", "event": ev})
    assert r.status == 422


# ---------------------------------------------------------------- the whole MQTT path
async def test_an_mqtt_message_for_all_goes_to_the_picked_screens_with_one_log_line(
        tmp_path, monkeypatch, aiohttp_server, caplog):
    from homespeak.screens import service
    got = []

    async def events(req):
        b = await req.json()
        got.append(b)
        return web.json_response({"ok": True, "id": "e1", "delivered": ["office"], "failed": [],
                                  "skipped": {"offline": ["voice_dev"], "no banner": []}}, status=202)
    app = web.Application()
    app.router.add_post("/events", events)
    srv = await aiohttp_server(app)
    monkeypatch.setattr(service, "control_port", lambda: srv.port)
    monkeypatch.setattr(service, "read_token", lambda: "ctl-token")
    screens_house(tmp_path)
    eng, _ = engine(tmp_path, sample(), now=WHEN)
    ctl = service.Control.__new__(service.Control)
    ctl.engine = eng
    ctl._alert_rate = RateLimit()
    with caplog.at_level(logging.INFO, logger=service.log.name):
        await ctl._on_mqtt_alert(json.dumps({**BIRD, "to": "all"}).encode(), False)
    assert len(got) == 1 and got[0]["reach"] == "banner_now"
    assert got[0]["event"]["to"] == {"screens": ["office", "voice_dev"]}
    line = [r.getMessage() for r in caplog.records if "all screens" in r.getMessage()][-1]
    assert "delivered to 1 (office); skipped 3 (offline: voice_dev; not enabled: attic; opted out: den)" in line
    # at night the nightstand isn't even asked; with nobody left, nothing is posted
    eng._now = lambda: NIGHT
    write_screen(tmp_path, {**sample(), "topic": "office", "paired_voice": "", "all_alerts": False}, name="office")
    eng.load()
    with caplog.at_level(logging.INFO, logger=service.log.name):
        await ctl._on_mqtt_alert(json.dumps({**BIRD, "to": {"screens": "all"}}).encode(), False)
    assert len(got) == 1
    line = [r.getMessage() for r in caplog.records if "all screens" in r.getMessage()][-1]
    assert "delivered to 0; skipped 4 (not enabled: attic; opted out: den, office; quiet at night: voice_dev)" in line


def test_the_settings_api_turns_all_alerts_off_and_on(tmp_path):
    from homespeak.core.store import Store
    from homespeak.importer import import_voice
    from test_screens import HOUSE, LIVE_ENV
    cfg = tmp_path / "config"
    import_voice(HOUSE, cfg, env=LIVE_ENV)
    write_screen(cfg, sample())
    store = Store(cfg)
    store.save_screen_settings("voice_dev", {"all_alerts": False}, "test")
    assert yaml.safe_load((cfg / "screens" / "voice_dev.yaml").read_text())["all_alerts"] is False
    store.save_screen_settings("voice_dev", {"all_alerts": True}, "test")
    assert "all_alerts" not in yaml.safe_load((cfg / "screens" / "voice_dev.yaml").read_text())
