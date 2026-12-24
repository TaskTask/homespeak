# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Banners from Home Assistant by MQTT (#189): homespeak/alert, checked here, then the same parse_event as the API."""
import json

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
    (json.dumps({**BIRD, "show": "card"}).encode(), False, "only banners"),
    (json.dumps({**BIRD, "kind": "doorbell"}).encode(), False, "kind"),
    (json.dumps({**BIRD, "expires_s": 60, "token": "x"}).encode(), False, "unknown field expires_s, token"),
    (b"\xff\xfe", False, "not JSON"),
    (b"[" * 4000, False, "not JSON"),   # nested deeper than json can go
    (json.dumps({**BIRD, "to": "all"}).encode(), False, 'to "all"'),
    (json.dumps({**BIRD, "to": {"screens": "all"}}).encode(), False, 'to "all"'),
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
