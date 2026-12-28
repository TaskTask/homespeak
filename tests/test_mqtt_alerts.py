# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Banners from Home Assistant by MQTT (#189): homespeak/alert, checked here, then the same parse_event as the API."""
import json
from datetime import datetime

import pytest
from aiohttp import web

from homespeak.events import parse_event
from homespeak.screens import mqtt_alerts
from homespeak.screens.mqtt_alerts import Refused, RateLimit, parse

NOW = 1_800_000_000.0
BIRD = {"title": "Steller's Jay · Cyanocitta stelleri", "icon": "mdi:bird", "category": "birds",
        "source_label": "BirdNET", "dedupe": "birdnet-stejay", "to": {"screens": ["pi-60fbc6"]}}


def test_a_birdnet_payload_becomes_the_same_banner_as_the_api():
    body = parse(json.dumps(BIRD).encode())
    assert body["show"] == "banner" and body["kind"] == "alert"
    ev = parse_event(body, mqtt_alerts.VIA, NOW)
    assert (ev.show, ev.show_s, ev.severity, ev.expires_at) == ("banner", 15, "info", NOW + 15)
    assert ev.to == ["pi-60fbc6"] and ev.dedupe == "birdnet-stejay"
    assert ev.source == "BirdNET, via Home Assistant (MQTT)"


def test_home_assistant_blanks_and_string_numbers_are_tolerated():
    body = parse(json.dumps({**BIRD, "text": "", "dedupe": "", "show_s": "20"}))
    assert "text" not in body and "dedupe" not in body and body["show_s"] == 20
    assert parse_event(body, mqtt_alerts.VIA, NOW).expires_at == NOW + 20


def test_no_to_goes_to_mqtt_alert_to_or_nowhere(monkeypatch):
    bare = {k: v for k, v in BIRD.items() if k != "to"}
    monkeypatch.delenv("MQTT_ALERT_TO", raising=False)
    with pytest.raises(Refused, match="never every screen"):
        parse(json.dumps(bare))
    monkeypatch.setenv("MQTT_ALERT_TO", "pi-60fbc6, Office")
    assert parse(json.dumps(bare))["to"] == {"screens": ["pi-60fbc6", "Office"]}
    for empty in (None, "", [], {}, {"screens": None}, {"screens": []}):
        assert parse(json.dumps({**bare, "to": empty}))["to"] == {"screens": ["pi-60fbc6", "Office"]}
    monkeypatch.delenv("MQTT_ALERT_TO")
    with pytest.raises(Refused, match="never every screen"):
        parse(json.dumps({**bare, "to": {"screens": None}}))


def test_odd_show_s_text_is_left_for_parse_event_to_refuse():
    from homespeak.events import EventError
    for odd in ("\u0663", "99999999999999999999", " 1 5 "):
        body = parse(json.dumps({**BIRD, "show_s": odd}))
        with pytest.raises(EventError, match="show_s"):
            parse_event(body, mqtt_alerts.VIA, NOW)


@pytest.mark.parametrize("payload,retain,why", [
    (b"not json", False, "not JSON"),
    (b"[1, 2]", False, "not a JSON object"),
    (json.dumps(BIRD).encode(), True, "retained"),
    (json.dumps({**BIRD, "title": "x" * 5000}).encode(), False, "over 4096 bytes"),
    (json.dumps({**BIRD, "show": "popup"}).encode(), False, "show must be banner or card"),
    (json.dumps({**BIRD, "show": "card", "show_s": 20}).encode(), False, "unknown field show_s"),
    (json.dumps({**BIRD, "kind": "doorbell"}).encode(), False, "kind"),
    (json.dumps({**BIRD, "expires_s": 60, "token": "x"}).encode(), False,
     'unknown field expires_s, token \\(a banner.s fields; for a text alert add "show": "card"\\)'),
    (b"\xff\xfe", False, "not JSON"),
    (b"[" * 4000, False, "not JSON"),   # nested deeper than json can go
])
def test_bad_messages_are_refused_with_a_reason(payload, retain, why):
    with pytest.raises(Refused, match=why):
        parse(payload, retain)


def test_the_voice_engine_still_checks_every_field():
    from homespeak.events import EventError
    with pytest.raises(EventError, match="urgent alert can't be a banner"):
        parse_event(parse(json.dumps({**BIRD, "severity": "urgent"})), mqtt_alerts.VIA, NOW)
    with pytest.raises(EventError, match="show_s must be 5 to 60"):
        parse_event(parse(json.dumps({**BIRD, "show_s": 600})), mqtt_alerts.VIA, NOW)


def test_rate_limit():
    r = RateLimit(limit=3, window=60)
    assert [r.allow(t) for t in (0, 1, 2, 3)] == [True, True, True, False]
    assert r.allow(60.5) is True


async def test_a_message_reaches_the_voice_engine_and_bad_ones_never_do(tmp_path, monkeypatch, aiohttp_server):
    from homespeak.screens import service
    got = []

    async def events(req):
        assert req.headers["Authorization"] == "Bearer ctl-token"
        got.append(await req.json())
        return web.json_response({"ok": True, "id": "e1", "delivered": ["pi-60fbc6"]}, status=202)
    app = web.Application()
    app.router.add_post("/events", events)
    srv = await aiohttp_server(app)
    monkeypatch.setattr(service, "control_port", lambda: srv.port)
    monkeypatch.setattr(service, "read_token", lambda: "ctl-token")
    ctl = service.Control.__new__(service.Control)
    ctl._alert_rate = RateLimit(limit=2)
    await ctl._on_mqtt_alert(json.dumps(BIRD).encode(), False)
    await ctl._on_mqtt_alert(json.dumps(BIRD).encode(), True)      # retained: dropped
    await ctl._on_mqtt_alert(b"junk", False)                         # dropped (and counted)
    await ctl._on_mqtt_alert(json.dumps(BIRD).encode(), False)      # over the rate: dropped
    assert len(got) == 1
    assert got[0]["via"] == "Home Assistant (MQTT)" and got[0]["event"]["show"] == "banner"
    assert got[0]["event"]["to"] == {"screens": ["pi-60fbc6"]}


# ---------------------------------------------------------------- text alerts by MQTT (D141)
WIND = {"show": "card", "severity": "urgent", "title": "High Wind Warning", "text": "Gusts to 60 mph until 4 am",
        "icon": "mdi:weather-windy", "category": "weather", "source_label": "National Weather Service",
        "expires_at": "2027-01-15T04:00:00-08:00", "dedupe": "nws-wind", "to": {"screens": "all"}}


def test_an_urgent_card_becomes_the_same_alert_as_the_api():
    body = parse(json.dumps(WIND))
    assert body["show"] == "card" and body["to"] == {"screens": "all"}
    assert not mqtt_alerts.is_all(body)       # every screen as on the API, not D135's banner pick
    ev = parse_event(body, mqtt_alerts.VIA, NOW)
    assert (ev.show, ev.severity, ev.ack, ev.to, ev.dedupe) == ("card", "urgent", "required", [], "nws-wind")
    assert ev.expires_at == min(datetime.fromisoformat("2027-01-15T04:00:00-08:00").timestamp(),
                                NOW + 7 * 24 * 3600)
    assert ev.source == "National Weather Service, via Home Assistant (MQTT)"


def test_a_card_takes_expires_s_and_ack_and_home_assistant_blanks():
    body = parse(json.dumps({**WIND, "severity": "normal", "expires_at": "", "expires_s": "3600", "ack": "",
                             "to": {"screens": ["kitchen"]}}))
    assert "expires_at" not in body and "ack" not in body and body["expires_s"] == 3600
    ev = parse_event(body, mqtt_alerts.VIA, NOW)
    assert (ev.severity, ev.ack, ev.expires_at, ev.to) == ("normal", "optional", NOW + 3600, ["kitchen"])
    ev = parse_event(parse(json.dumps({**WIND, "severity": "info", "ack": "required", "expires_at": None,
                                       "expires_s": 60})), mqtt_alerts.VIA, NOW)
    assert (ev.severity, ev.ack) == ("info", "required")


def test_a_card_still_needs_a_to_and_parse_event_checks_it(monkeypatch):
    from homespeak.events import EventError
    monkeypatch.delenv("MQTT_ALERT_TO", raising=False)
    with pytest.raises(Refused, match="never every screen"):
        parse(json.dumps({k: v for k, v in WIND.items() if k != "to"}))
    with pytest.raises(EventError, match="expires_at is in the past"):
        parse_event(parse(json.dumps({**WIND, "expires_at": "2020-01-01T00:00:00Z"})), mqtt_alerts.VIA, NOW)
    with pytest.raises(EventError, match="not both"):
        parse_event(parse(json.dumps({**WIND, "expires_s": 60})), mqtt_alerts.VIA, NOW)


def test_nan_and_odd_values_never_make_an_alert(monkeypatch):
    from homespeak.events import EventError
    for odd in (b'{"show": "card", "title": "x", "expires_at": NaN, "to": "kitchen"}',
                b'{"show": "card", "title": "x", "expires_s": Infinity, "to": "kitchen"}'):
        with pytest.raises(Refused, match="not JSON"):
            parse(odd)
    with pytest.raises(Refused, match="not JSON"):
        mqtt_alerts.parse_clear(b'{"dedupe": NaN}')
    for v in (float("nan"), float("inf")):          # the API's own path (core reads JSON with Python's json)
        with pytest.raises(EventError, match="expires_at must be a time"):
            parse_event({"title": "x", "expires_at": v}, "x", NOW)
        with pytest.raises(EventError, match="expires_s"):
            parse_event({"title": "x", "expires_s": v}, "x", NOW)
    with pytest.raises(EventError, match="expires_s must be"):      # too large for a float: still a 422
        parse_event({"title": "x", "expires_s": 10 ** 400}, "x", NOW)
    with pytest.raises(EventError, match="expires_at must be a time"):
        parse_event({"title": "x", "expires_at": 10 ** 400}, "x", NOW)
    for show in (False, 0, [], {}):
        with pytest.raises(Refused, match="show must be banner or card"):
            parse(json.dumps({**BIRD, "show": show}))
    with pytest.raises(EventError, match="expires_s must be"):
        parse_event(parse(json.dumps({**WIND, "expires_at": None, "expires_s": "9999999"})), mqtt_alerts.VIA, NOW)
    monkeypatch.setenv("MQTT_ALERT_TO", "all")      # a card with no to and MQTT_ALERT_TO=all: every screen, API-style
    card = parse(json.dumps({k: v for k, v in WIND.items() if k != "to"}))
    assert card["to"] == {"screens": "all"} and not mqtt_alerts.is_all(card)


@pytest.mark.parametrize("payload,key", [
    (b'{"dedupe": "nws-wind"}', "nws-wind"), (b"nws-wind", "nws-wind"), (b' "nws-wind" ', "nws-wind"),
])
def test_clear_takes_a_dedupe_key(payload, key):
    assert mqtt_alerts.parse_clear(payload) == key


@pytest.mark.parametrize("payload,retain,why", [
    (b'{"dedupe": "x"}', True, "retained"), (b"", False, "no dedupe key"), (b'{"id": "e1"}', False, "unknown field id"),
    (b'{"dedupe": 5}', False, "no dedupe key"), (b"{nope", False, "not JSON"), (b"x" * 600, False, "over 512"),
    (("k" * 65).encode(), False, "dedupe over 64"), (b"\xff", False, "not UTF-8"),
    (b"{}", False, "no dedupe key"), (b'{"dedupe": ""}', False, "no dedupe key"),
    (b'{"dedupe": null}', False, "no dedupe key"),
])
def test_bad_clears_are_refused(payload, retain, why):
    with pytest.raises(Refused, match=why):
        mqtt_alerts.parse_clear(payload, retain)


async def test_a_card_and_a_clear_reach_the_voice_engine(tmp_path, monkeypatch, aiohttp_server):
    from homespeak.screens import service
    posted, deleted = [], []

    async def events(req):
        posted.append(await req.json())
        return web.json_response({"ok": True, "id": "e1", "delivered": ["kitchen"]}, status=202)

    async def delete(req):
        deleted.append(req.query.get("dedupe"))
        if req.query.get("dedupe") == "gone":
            return web.json_response({"ok": False, "error": "no such event up"}, status=404)
        return web.json_response({"ok": True, "closed": ["e1"]})
    app = web.Application()
    app.router.add_post("/events", events)
    app.router.add_delete("/events", delete)
    srv = await aiohttp_server(app)
    monkeypatch.setattr(service, "control_port", lambda: srv.port)
    monkeypatch.setattr(service, "read_token", lambda: "ctl-token")
    ctl = service.Control.__new__(service.Control)
    ctl._alert_rate = RateLimit()
    await ctl._on_mqtt_alert(json.dumps(WIND).encode(), False)
    assert len(posted) == 1 and "reach" not in posted[0]
    assert posted[0]["event"]["to"] == {"screens": "all"} and posted[0]["event"]["severity"] == "urgent"
    await ctl._on_mqtt_clear(b'{"dedupe": "nws-wind"}', False)
    await ctl._on_mqtt_clear(b"gone", False)
    await ctl._on_mqtt_clear(b"nws-wind", True)                       # retained: dropped
    assert deleted == ["nws-wind", "gone"]
    # clears and alerts share the one rate limit
    ctl._alert_rate = RateLimit(limit=2)
    await ctl._on_mqtt_alert(json.dumps(WIND).encode(), False)
    await ctl._on_mqtt_clear(b"nws-wind", False)
    await ctl._on_mqtt_clear(b"nws-wind", False)                      # over the rate: dropped
    await ctl._on_mqtt_alert(json.dumps(WIND).encode(), False)        # and so is this
    assert len(posted) == 2 and deleted == ["nws-wind", "gone", "nws-wind"]
