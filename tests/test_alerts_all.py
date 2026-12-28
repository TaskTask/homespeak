# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A banner for every screen by MQTT (D135): `"to": {"screens": "all"}` reaches the enabled screens that are
out of their alert quiet hours, not quiet at night, linked now and drawing banners; the rest are skipped and counted."""
import json
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import yaml
from aiohttp import web

from homespeak.core import firmware
from homespeak.events import quiet as q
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
    # a text alert to all is every screen as on the API (D141), not the banner pick
    card = parse(json.dumps({**BIRD, "to": "all", "show": "card"}))
    assert card["to"] == {"screens": "all"} and not mqtt_alerts.is_all(card)


def test_the_summary_line():
    assert mqtt_alerts.summary(["office"], {"offline": ["kitchen"], "quiet hours": [], "no banner": ["hall"]}) == \
        "delivered to 1 (office); skipped 2 (offline: kitchen; no banner: hall)"
    assert mqtt_alerts.summary([], {}) == "delivered to 0; skipped 0"


# ---------------------------------------------------------------- the screen file: alert quiet hours
def test_alert_quiet_is_kept_only_when_set_and_checked():
    assert "alert_quiet" not in validate("office", sample())
    assert "alert_quiet" not in validate("office", {**sample(), "alert_quiet": None})
    doc = validate("office", {**sample(), "alert_quiet": {"start": "20:00", "end": "07:00"}})
    assert doc["alert_quiet"] == {"start": "20:00", "end": "07:00"}
    # unquoted in YAML, 20:00 is read as 1200 (base 60): it comes back as the time it was
    raw = yaml.safe_load("alert_quiet: {start: 20:00, end: 07:00}")
    assert validate("office", {**sample(), **raw})["alert_quiet"] == {"start": "20:00", "end": "07:00"}
    for bad, why in [({"start": "20:00"}, "start and end"), ({"start": "8pm", "end": "07:00"}, "alert_quiet.start"),
                     ({"start": "20:00", "end": "24:00"}, "alert_quiet.end"), ("20:00-07:00", "start and end"),
                     ({"start": "20:00", "end": ""}, "alert_quiet.end")]:
        with pytest.raises(ScreenError, match=why):
            validate("office", {**sample(), "alert_quiet": bad})


def la(h, m=0):
    """Epoch seconds for Dec 24 2026 h:m in the house's time zone (the evals' house: America/Los_Angeles)."""
    return datetime(2026, 12, 24, h, m, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()


@pytest.mark.parametrize("h,m,quiet", [
    (19, 59, False), (20, 0, True), (23, 59, True), (0, 0, True), (3, 0, True), (6, 59, True), (7, 0, False),
    (12, 0, False)])
def test_quiet_hours_cross_midnight(h, m, quiet):
    window = {"start": "20:00", "end": "07:00"}
    assert q.quiet_now(window, la(h, m), "America/Los_Angeles") is quiet


def test_quiet_hours_in_the_day_all_day_and_none():
    day = {"start": "09:00", "end": "17:00"}
    assert [q.quiet_now(day, la(h), "America/Los_Angeles") for h in (8, 9, 16, 17)] == [False, True, True, False]
    assert q.quiet_now({"start": "00:00", "end": "00:00"}, la(12), "America/Los_Angeles") is True   # all day
    assert q.quiet_now(None, la(23), "America/Los_Angeles") is False
    # the zone matters: noon in Los Angeles is 20:00 UTC
    assert q.quiet_now({"start": "20:00", "end": "07:00"}, la(12), "America/Los_Angeles") is False
    assert q.quiet_now({"start": "20:00", "end": "07:00"}, la(12), "UTC") is True
    assert q.words({"start": "20:00", "end": "07:00"}) == "20:00 to 07:00" and q.words(None) == ""


def test_window_for_reads_the_screen_file_again_when_it_changes(tmp_path):
    assert q.window_for(tmp_path, "office") is None
    write_screen(tmp_path, {**sample(), "alert_quiet": {"start": "20:00", "end": "07:00"}}, name="office")
    assert q.window_for(tmp_path, "office") == {"start": "20:00", "end": "07:00"}
    write_screen(tmp_path, {**sample(), "alert_quiet": {"start": "21:30", "end": "06:00"}, "time_zone": "Europe/Paris"},
                 name="office")
    assert q.window_for(tmp_path, "office") == {"start": "21:30", "end": "06:00"}
    (tmp_path / "screens" / "office.yaml").write_text("alert_quiet: {start: nope}\n")
    assert q.window_for(tmp_path, "office") is None
    assert q.window_for(tmp_path, "../etc") is None


def screens_house(tmp_path):
    (tmp_path / "voice").mkdir()
    (tmp_path / "voice" / "voice.yaml").write_text("night: { start: '22:30', end: '06:30' }\n")
    (tmp_path / "devices.yaml").write_text(yaml.safe_dump({"devices": {
        "voice-left": {"capabilities": ["voice"], "screen": "voice_dev", "quiet": "always"}}}))
    write_screen(tmp_path, {**sample(), "topic": "office", "paired_voice": ""}, name="office")
    write_screen(tmp_path, {**sample(enabled=False), "topic": "attic", "paired_voice": ""}, name="attic")


def test_the_engine_picks_enabled_screens_and_not_a_nightstand_at_night(tmp_path):
    screens_house(tmp_path)
    eng, _ = engine(tmp_path, sample(), now=WHEN)          # voice_dev: the nightstand (quiet: always)
    ok, skipped = eng.all_alert_screens()
    assert ok == ["office", "voice_dev"]
    assert skipped == {"not enabled": ["attic"], "quiet at night": []}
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
    h = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))
    h.quiet_root = tmp_path / "config"
    return h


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
    assert skipped == {"quiet hours": [], "offline": ["kitchen"], "no banner": ["nightstand-right"]}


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
    assert body["skipped"] == {"quiet hours": [], "offline": ["x"], "no banner": ["nightstand-right"]}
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


async def test_quiet_hours_hold_for_a_banner_to_all_and_one_that_names_the_screen(hub, services):
    from homespeak.events import parse_event
    write_screen(hub.quiet_root, {**sample(), "alert_quiet": {"start": "20:00", "end": "07:00"}},
                 name="nightstand-left")
    left = await linked(hub, "nightstand-left", fw=BANNER_FW)
    right = await linked(hub, "nightstand-right", fw=BANNER_FW)
    banners = lambda link: [m for m in link.text if m["t"] == "notice"]   # noqa: E731
    services.now.t = la(21)                                            # 9 pm: the bedroom's quiet hours
    keep, skipped = hub.banner_now(["nightstand-left", "nightstand-right"])
    assert keep == ["nightstand-right"] and skipped["quiet hours"] == ["nightstand-left"]
    named = parse_event({**BIRD, "show": "banner", "to": {"screens": ["nightstand-left", "nightstand-right"]}},
                        "x", services.now())
    await hub.events.add(named)
    assert not banners(left) and len(banners(right)) == 1
    # nor when it links again while that banner is up
    again = await linked(hub, "nightstand-left", fw=BANNER_FW)
    assert not banners(again)
    # a text alert still goes, but in the quiet hours a normal one is only a chip there (D141); urgent breaks
    # through and info is a chip anyway; the screen out of its quiet hours gets it as it is
    card = parse_event({"title": "Leak under the sink", "to": {"screens": ["nightstand-left", "nightstand-right"]}},
                       "x", services.now())
    await hub.events.add(card)
    assert [(m["id"], m["severity"]) for m in banners(again)] == [(card.id, "info")]
    assert banners(right)[-1]["id"] == card.id and banners(right)[-1]["severity"] == "normal"
    assert hub.events.active()[-1].severity == "normal"                # the alert itself is unchanged
    urgent = parse_event({"title": "Smoke in the kitchen", "severity": "urgent",
                          "to": {"screens": ["nightstand-left"]}}, "x", services.now())
    await hub.events.add(urgent)
    assert banners(again)[-1]["id"] == urgent.id and banners(again)[-1]["severity"] == "urgent"
    # linking again in the quiet hours: the normal one is still a chip
    relinked = await linked(hub, "nightstand-left", fw=BANNER_FW)
    assert {m["id"]: m["severity"] for m in banners(relinked)} == {card.id: "info", urgent.id: "urgent"}
    # "OK" said to its voice device takes the urgent one, never the normal one it shows only as a chip
    assert [e.id for e in hub.alerts_for_device("voice-left")] == [urgent.id]
    # in the morning the bedroom gets banners again
    services.now.t = la(7, 30)
    keep, _ = hub.banner_now(["nightstand-left", "nightstand-right"])
    assert keep == ["nightstand-left", "nightstand-right"]
    late = parse_event({**BIRD, "show": "banner", "dedupe": "", "to": {"screens": ["nightstand-left"]}}, "x",
                       services.now())
    await hub.events.add(late)
    assert banners(relinked)[-1]["id"] == late.id
    # a normal alert after the quiet hours takes over as normal, and "OK" can take it
    morning = parse_event({"title": "Garage door open", "to": {"screens": ["nightstand-left"]}}, "x", services.now())
    await hub.events.add(morning)
    assert (banners(relinked)[-1]["id"], banners(relinked)[-1]["severity"]) == (morning.id, "normal")
    assert morning.id in [e.id for e in hub.alerts_for_device("voice-left")]
    assert card.id not in [e.id for e in hub.alerts_for_device("voice-left")]   # still a chip there until it goes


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
    assert "delivered to 1 (office); skipped 2 (offline: voice_dev; not enabled: attic)" in line
    # at night the nightstand isn't even asked; with nobody left, nothing is posted
    eng._now = lambda: NIGHT
    write_screen(tmp_path, {**sample(enabled=False), "topic": "office", "paired_voice": ""}, name="office")
    eng.load()
    with caplog.at_level(logging.INFO, logger=service.log.name):
        await ctl._on_mqtt_alert(json.dumps({**BIRD, "to": {"screens": "all"}}).encode(), False)
    assert len(got) == 1
    line = [r.getMessage() for r in caplog.records if "all screens" in r.getMessage()][-1]
    assert "delivered to 0; skipped 3 (not enabled: attic, office; quiet at night: voice_dev)" in line


def test_the_settings_api_sets_and_clears_alert_quiet(tmp_path):
    from homespeak.core.store import Store, StoreError
    from homespeak.importer import import_voice
    from test_screens import HOUSE, LIVE_ENV
    cfg = tmp_path / "config"
    import_voice(HOUSE, cfg, env=LIVE_ENV)
    write_screen(cfg, sample())
    store = Store(cfg)
    store.save_screen_settings("voice_dev", {"alert_quiet": {"start": "20:00", "end": "07:00"}}, "test")
    saved = yaml.safe_load((cfg / "screens" / "voice_dev.yaml").read_text())
    assert saved["alert_quiet"] == {"start": "20:00", "end": "07:00"}     # quoted: it reads back as text
    assert q.window_for(cfg, "voice_dev") == {"start": "20:00", "end": "07:00"}
    with pytest.raises(StoreError, match="alert_quiet.end"):
        store.save_screen_settings("voice_dev", {"alert_quiet": {"start": "20:00", "end": "7pm"}}, "test")
    store.save_screen_settings("voice_dev", {"alert_quiet": None}, "test")
    assert "alert_quiet" not in yaml.safe_load((cfg / "screens" / "voice_dev.yaml").read_text())
