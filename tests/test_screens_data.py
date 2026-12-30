# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Data pages as the lab wall screen uses them: templates, icons, precision, how long a state has held, problems
first, alert rules with `when:`, and sparklines from the recorder. Made-up entities; no Home Assistant."""
from datetime import datetime, timedelta, timezone

import pytest

from homespeak.screens import protocol as wire
from homespeak.screens.engine import ScreenEngine, bucket_means, bucket_steps, fetch_series
from homespeak.screens.model import ScreenError, dump_screen, validate
from homespeak.screens.protocol import split_tilde
from homespeak.screens.render import render
from homespeak.voice.ha.client import HAClient

NOW = datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc)


def ago(**kw) -> str:
    return (NOW - timedelta(**kw)).isoformat()


def st(state, unit=None, changed=None, **attrs):
    a = dict(attrs)
    if unit:
        a["unit_of_measurement"] = unit
    out = {"state": state, "attributes": a}
    if changed:
        out["last_changed"] = changed
    return out


STATES = {
    "sensor.desk_power": st("444.38", "W"),
    "sensor.ups_load": st("30", "%"),
    "sensor.ups_runtime": st("9.4", "min"),
    "sensor.ups_status": st("Online"),
    "sensor.ups_charge": st("100", "%"),
    "sensor.nvr_uptime": st("0.39", "d"),
    "sensor.nvr_status": st("running", changed=ago(hours=9)),
    "sensor.silenced": st("porch"),
    "sensor.wan_ping": st("15.94", "ms"),
    "binary_sensor.server": st("on", changed=ago(days=3, hours=2)),
    "binary_sensor.media_share": st("off", changed=ago(days=3)),
    "binary_sensor.bridge": st("on", changed=ago(hours=11)),
    "switch.cam_a_detect": st("on"),
    "switch.cam_b_detect": st("off"),
    "switch.cam_c_detect": st("off"),
    "update.one": st("on"),
    "update.two": st("on"),
    "update.three": st("off"),
}
DOMAINS = {"switch", "update"}


def domain(d):
    return sorted(e for e in STATES if e.startswith(d + "."))


DOC = {
    "time_zone": "America/Los_Angeles", "board": "crowpanel-7", "screensaver": {"enabled": False},
    "sleep_timeout": 0, "protocol": "2",
    "pages": [
        {"id": "servers", "type": "data", "title": "Servers", "layout": "top-bottom", "sections": [
            {"type": "stats", "columns": 4, "entities": [
                {"entity": "sensor.desk_power", "name": "Desk power", "icon": "mdi:flash", "precision": 0,
                 "trend": "24h", "thresholds": {"warning": 600, "critical": 800}},
                {"entity": "sensor.ups_load", "name": "UPS load", "icon": "mdi:battery-charging-high", "trend": "24h",
                 "sub": "{{ states('sensor.ups_runtime') | float(0) | round(0) | int }} min runtime"},
                {"entity": "sensor.nvr_uptime", "name": "NVR up", "unit": "",
                 "value": "{% set h = (states('sensor.nvr_uptime') | float(0) * 24) | round(0) | int %}"
                          "{{ (h ~ ' h') if h < 24 else ((h // 24) ~ ' d') }}"},
                {"entity": "sensor.silenced", "name": "Silenced", "unit": ""},
            ]},
            {"type": "status", "title": "Services", "columns": 2, "sort": "problems_first", "entities": [
                {"entity": "binary_sensor.server", "name": "Server"},
                {"entity": "sensor.nvr_status", "name": "NVR"},
                {"entity": "binary_sensor.media_share", "name": "Media share"},
                {"entity": "sensor.ups_status", "name": "UPS",
                 "state": "{{ 'up' if is_state('sensor.ups_status', 'Online') else 'down' }}",
                 "detail": "{{ states('sensor.ups_status') }} · {{ states('sensor.ups_charge') | int(0) }}%"},
            ]},
        ]},
        {"id": "network", "type": "data", "title": "Network", "layout": "full", "sections": [
            {"type": "trend", "entity": "sensor.wan_ping", "name": "Internet latency", "icon": "mdi:web",
             "window": "24h", "points": 4, "floor": 0, "precision": 1, "thresholds": {"warning": 60}},
        ]},
        {"id": "problems", "type": "data", "title": "Cameras and alerts", "layout": "columns-60", "sections": [
            {"type": "status", "title": "Cameras", "columns": 2, "sort": "problems_first",
             "summary": "{{ states.switch | selectattr('entity_id', 'search', '_detect$') "
                        "| selectattr('state', 'eq', 'on') | list | count }} of {{ states.switch "
                        "| selectattr('entity_id', 'search', '_detect$') | list | count }} detecting",
             "entities": [
                 {"entity": f"switch.cam_{c}_detect", "name": f"Cam {c.upper()}",
                  "state": f"{{{{ 'up' if is_state('switch.cam_{c}_detect', 'on') else 'warn' }}}}",
                  "detail": f"{{{{ '' if is_state('switch.cam_{c}_detect', 'on') else 'off' }}}}"}
                 for c in "abc"]},
            {"type": "alerts", "title": "Problems", "rules": [
                {"entity": "sensor.nvr_status", "when": "{{ not is_state('sensor.nvr_status', 'running') }}",
                 "severity": "critical", "title": "NVR is not running"},
                {"entity": "switch.cam_a_detect", "severity": "warning",
                 "when": "{{ states.switch | selectattr('entity_id', 'search', '_detect$') "
                         "| selectattr('state', 'eq', 'off') | list | count > 0 }}",
                 "title": "{% set off = states.switch | selectattr('entity_id', 'search', '_detect$') "
                          "| selectattr('state', 'eq', 'off') | list %} {{ off | count }} camera"
                          "{{ 's' if off | count != 1 }} not detecting",
                 "sub": "{{ states.switch | selectattr('entity_id', 'search', '_detect$') "
                        "| selectattr('state', 'eq', 'off') | map(attribute='entity_id') "
                        "| map('replace', 'switch.', '') | map('replace', '_detect', '') | join(', ') }}"},
                {"entity": "binary_sensor.media_share", "state": "off", "severity": "serious",
                 "title": "Media share not mounted"},
            ], "footer": ["{{ states.update | selectattr('state', 'eq', 'on') | list | count }} updates available"]},
        ]},
    ],
}


def sections(frame):
    return [split_tilde(m) for m in frame.messages if m.startswith("sectionUpd~")]


def header(frame):
    return split_tilde(next(m for m in frame.messages if m.startswith("entityUpd~")))


def draw(page, series=None):
    doc = validate("lab-wall", DOC, strict=True)
    return render(doc, page, STATES.get, NOW, domain=domain, series=series)


def test_stat_tiles_icons_precision_templates_and_units():
    frame = draw("servers")
    stats = sections(frame)[0]
    assert stats[:6] == ["sectionUpd", "0", "stats", "", "", "4"]
    tiles = [stats[7 + i * 8: 7 + (i + 1) * 8] for i in range(4)]
    assert tiles[0] == ["sensor.desk_power", wire.glyph("mdi:flash"), "Desk power", "444", "W", "", "0", "1"]
    assert tiles[1][1] == wire.glyph("mdi:battery-charging-high") and tiles[1][1]
    assert tiles[1][5] == "9 min runtime" and tiles[1][6] == ""          # no thresholds: no level
    assert tiles[2][3:5] == ["9 h", ""]                                 # value template; `unit: ''` hides "d"
    assert tiles[3][3:5] == ["porch", ""]                               # a text state shows as it is


def test_status_rows_saved_order_default_detail_and_summary():
    # rows keep the saved order (a down row is not moved up), the order the designer lists them in
    status = sections(draw("servers"))[1]
    assert status[3:7] == ["Services", "3 of 4 up", "2", "4"]
    rows = [status[7 + i * 4: 7 + (i + 1) * 4] for i in range(4)]
    assert rows[0] == ["binary_sensor.server", "up", "Server", "up 3 d"]
    assert rows[1] == ["sensor.nvr_status", "up", "NVR", "up 9 h"]
    assert rows[2] == ["binary_sensor.media_share", "down", "Media share", "for 3 d"]
    assert rows[3] == ["sensor.ups_status", "up", "UPS", "Online · 100%"]


def test_an_old_sort_key_loads_without_error_and_is_dropped():
    doc = validate("lab", DOC, strict=True)
    services = doc["pages"][0]["sections"][1]
    assert "sort" not in services
    assert "sort:" not in dump_screen(doc)


def test_domain_templates_alert_rules_footer_and_problem_badge():
    frame = draw("problems")
    cams, alerts = sections(frame)
    assert cams[4] == "1 of 3 detecting"
    assert [cams[8 + i * 4] for i in range(3)] == ["up", "warn", "warn"]          # saved order
    assert cams[7 + 3] == "" and cams[7 + 4 + 3] == "off"
    body = alerts[7:]
    found = [body[i:i + 4] for i in range(0, len(body), 4)]
    assert found == [
        ["binary_sensor.media_share", "serious", "Media share not mounted", "3 d"],
        ["switch.cam_a_detect", "warning", "2 cameras not detecting", "cam_b, cam_c"],
        ["", "note", "2 updates available", ""],
    ]
    assert alerts[6] == "3"
    h = header(frame)
    assert h[17:20] == ["2", "2", "navigate.problems"]       # two problems (the note isn't one), worst serious
    # a domain a template reads whole is in the frame's entities, so a change to any of them redraws the page
    assert {"switch.cam_a_detect", "switch.cam_c_detect", "update.three"} <= frame.entities
    # the same badge on every data page
    assert header(draw("servers"))[17:19] == ["2", "2"]


def test_trend_section_and_sparklines_from_series():
    asked = []

    def series(entity, window_s, points):
        asked.append((entity, window_s, points))
        if entity == "sensor.wan_ping":
            return [12.0, None, 16.3, 8.6][:points]
        return [440.0, 508.0] * (points // 2)

    frame = draw("network", series)
    trend = sections(frame)[0]
    assert trend[2:7] == ["trend", "", "-24h", "0", "1"]
    assert trend[7:] == ["sensor.wan_ping", wire.glyph("mdi:web"), "Internet latency", "15.9", "ms",
                         "peak 16.3", "avg 12.3", "0"]
    line = split_tilde(next(m for m in frame.messages if m.startswith("trendUpd~")))
    assert line[1:5] == ["0", "0", "0", "16.3"] and line[5] == "188,,255,135"          # floor 0; a gap
    assert ("sensor.wan_ping", 86400, 4) in asked
    servers = draw("servers", series)
    tiles = [split_tilde(m) for m in servers.messages if m.startswith("trendUpd~")]
    assert tiles[0][3:5] == ["440", "508"] and set(tiles[0][5].split(",")) == {"0", "255"}


def test_saves_refuse_crowpanel_icons_outside_its_font_and_broken_templates():
    validate("lab-wall", DOC, strict=True)
    bad = {**DOC, "pages": [{**DOC["pages"][1], "sections": [{**DOC["pages"][1]["sections"][0],
                                                               "icon": "mdi:alien"}]}]}
    with pytest.raises(ScreenError, match="mdi:alien is not in the CrowPanel 7.0's icon font"):
        validate("lab-wall", bad, strict=True)
    validate("lab-wall", bad)                                    # a file on disk still loads
    validate("lab-wall", {**bad, "board": "waveshare-7b"}, strict=True)     # the full font
    broken = {**DOC, "pages": [{**DOC["pages"][1], "sections": [{**DOC["pages"][1]["sections"][0],
                                                                  "name": "{{ states('x' }}"}]}]}
    with pytest.raises(ScreenError, match="template error"):
        validate("lab-wall", broken, strict=True)
    # a thermostat page's own button icon too (#159: the editor offers it from the subset as well)
    thermo = {"id": "heat", "type": "thermo", "title": "Heat", "hidden": True, "entity": "climate.bedroom",
              "nav": {"entity": "navigate.servers", "icon": "mdi:alien"}}
    with pytest.raises(ScreenError, match=r"nav: mdi:alien is not in"):
        validate("lab-wall", {**DOC, "pages": [*DOC["pages"], thermo]}, strict=True)


async def test_the_page_gets_the_subset_icons(tmp_path):
    from homespeak.core.web import Core
    from homespeak.screens.model import subset_icons
    core = Core.__new__(Core)
    res = await Core.screen_icon_subset(core, None)
    icons = __import__("json").loads(res.body)["icons"]
    assert icons == sorted(icons) and all(i.startswith("mdi:") for i in icons)
    assert {i.removeprefix("mdi:") for i in icons} == subset_icons()


def test_templates_are_sandboxed():
    doc = validate("lab-wall", {"pages": [{"id": "p", "type": "data", "title": "P", "layout": "full", "sections": [
        {"type": "status", "title": "T", "summary": "{{ ''.__class__.__mro__ }}x", "entities": [
            {"entity": "binary_sensor.server", "name": "{{ states.binary_sensor._view.state }}y"}]}]}]})
    sec = sections(render(doc, "p", STATES.get, NOW, domain=domain))[0]
    assert sec[4] == "" and sec[9] == "binary_sensor.server"     # refused: rendered as nothing (the name falls back)


def test_bucketing_statistics_and_history():
    start, end = 0.0, 1200.0
    assert bucket_means([(0.0, 10.0), (300.0, 20.0), (900.0, 40.0)], start, end, 4) == [10.0, 20.0, None, 40.0]
    assert bucket_steps([(0.0, 1.0), (600.0, None), (900.0, 3.0)], start, end, 2) == [1.0, 3.0]


async def test_fetch_series_uses_statistics_then_falls_back_to_history():
    calls = []

    async def command(payload, timeout=10.0):
        calls.append(payload)
        if payload["type"] == "recorder/statistics_during_period":
            if payload["statistic_ids"] == ["sensor.a"]:
                base = NOW.timestamp() - 3600
                return {"sensor.a": [{"start": (base + i * 300) * 1000, "mean": float(i)} for i in range(12)]}
            return {}
        return {"binary_sensor.b": [{"s": "on", "lu": NOW.timestamp() - 7200}]}

    a = await fetch_series(command, "sensor.a", 3600, 4, NOW)
    assert a == [1.0, 4.0, 7.0, 10.0]
    assert calls[0]["period"] == "5minute" and calls[0]["types"] == ["mean"]
    b = await fetch_series(command, "binary_sensor.b", 3600, 2, NOW)
    assert b == [None, None] and calls[-1]["type"] == "history/history_during_period"


async def test_engine_fetches_wanted_series_and_redraws(tmp_path):
    from homespeak.screens.model import dump_screen
    (tmp_path / "screens").mkdir()
    doc = validate("lab-wall", {**DOC, "enabled": True, "protocol": "1.0"})
    (tmp_path / "screens" / "lab-wall.yaml").write_text(dump_screen(doc))

    class HA:
        connected = True

        def __init__(self):
            self.watched = None

        def state(self, e):
            return STATES.get(e)

        def entities_in(self, d):
            return domain(d)

        def watch(self, entities, domains=None):
            self.watched = (entities, domains)

        async def command(self, payload, timeout=10.0):
            base = NOW.timestamp() - 86400
            return {payload["statistic_ids"][0]: [{"start": base + i * 300, "mean": 400.0 + i} for i in range(288)]}

    ha = HA()
    eng = ScreenEngine(tmp_path, ha=ha, now=lambda: NOW)
    eng.load()
    await eng.reload()
    assert ha.watched[1] == DOMAINS and "sensor.ups_runtime" in ha.watched[0]
    eng.live["lab-wall"] = {"online": True, "page": "servers"}
    await eng.show("lab-wall", "servers")
    assert eng._series_task is not None
    await eng._series_task
    assert ("sensor.desk_power", 86400, 48) in eng._series
    frame = eng._render("lab-wall", eng.docs["lab-wall"], "servers")
    line = next(m for m in frame.messages if m.startswith("trendUpd~0~0~"))
    assert len(split_tilde(line)[5].split(",")) == 48 and split_tilde(line)[3:5] == ["402", "684"]


def test_ha_client_keeps_watched_domains_and_last_changed():
    c = HAClient("http://x:8123", "t", display_precision=True)
    c.watch({"sensor.a"}, domains={"switch"})
    c._handle({"type": "event", "event": {"event_type": "state_changed", "data": {
        "entity_id": "switch.cam_detect", "new_state": {"state": "on", "attributes": {}, "last_changed": "2026-12-18T00:00:00+00:00"}}}})
    c._handle({"type": "event", "event": {"event_type": "state_changed", "data": {
        "entity_id": "light.other", "new_state": {"state": "on", "attributes": {}}}}})
    assert c.entities_in("switch") == ["switch.cam_detect"]
    assert c.state("switch.cam_detect")["last_changed"].startswith("2026-12-18")
    assert c.state("light.other") is None
    voice = HAClient("http://x:8123", "t")
    voice.watch({"switch.cam_detect"})
    voice._handle({"type": "event", "event": {"event_type": "state_changed", "data": {
        "entity_id": "switch.cam_detect", "new_state": {"state": "on", "attributes": {}, "last_changed": "x"}}}})
    assert "last_changed" not in voice.state("switch.cam_detect")


async def test_preview_draws_a_draft_with_domains_and_fetches_its_sparklines(tmp_path, aiohttp_client):
    from homespeak.screens.service import Control

    class HA:
        connected = True

        def state(self, e):
            return STATES.get(e)

        def entities_in(self, d):
            return domain(d)

        async def command(self, payload, timeout=10.0):
            base = NOW.timestamp() - 86400
            return {payload["statistic_ids"][0]: [{"start": base + i * 300, "mean": 10.0 + i % 7} for i in range(288)]}

    eng = ScreenEngine(tmp_path, ha=HA(), now=lambda: NOW)
    eng.load()
    control = Control(eng, token="t")
    from aiohttp import web
    app = web.Application(middlewares=[control._guard])
    app.router.add_post("/preview", control.preview)
    c = await aiohttp_client(app)
    h = {"Authorization": "Bearer t"}
    body = {"name": "lab-wall", "page": "problems", "doc": DOC}
    first = await (await c.post("/preview", json=body, headers=h)).json()
    assert any("1 of 3 detecting" in m for m in first["messages"])
    body["page"] = "servers"
    await c.post("/preview", json=body, headers=h)
    await eng._series_task
    again = await (await c.post("/preview", json=body, headers=h)).json()
    line = next(m for m in again["messages"] if m.startswith("trendUpd~0~0~"))
    lo, hi = (float(v) for v in split_tilde(line)[3:5])
    assert 10 <= lo < hi <= 16                       # the recorder's line, no longer the flat placeholder
