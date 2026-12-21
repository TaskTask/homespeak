# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The timers API and Got it by API (#97): for screens Homespeak doesn't draw (the NSPanel add-on), which show the
house's rings and alerts and send Stop, Snooze, +1 min and Got it back."""
from pathlib import Path

from homespeak.core.web import scope_allows, split_token_scope
from homespeak.events import parse_event
from homespeak.voice.devices.hub import Hub
from homespeak.voice.turnlog.store import TurnLog


def test_the_timers_scope():
    _, scopes = split_token_scope("a" * 64 + ":events+timers")
    assert scopes == {"events", "timers"}
    assert scope_allows({"timers"}, "GET", "/api/timers") and scope_allows({"timers"}, "POST", "/api/timers/stop")
    assert not scope_allows({"timers"}, "POST", "/api/events")
    assert not scope_allows({"events"}, "GET", "/api/timers")
    assert scope_allows({"events"}, "POST", "/api/events/abc/ack")


async def test_timers_and_got_it_through_core(tmp_path, monkeypatch, aiohttp_client, services, toolset, clock):
    from homespeak.core.auth import Sessions
    from homespeak.core.secretstore import Secrets
    from homespeak.core.store import Store
    from homespeak.core.web import Core
    from homespeak.importer import import_voice
    from homespeak.voice.app import Server
    from homespeak.voice.auth import DeviceAuth, hash_token
    from homespeak.voice.config import load_home
    from homespeak.voice.control import control_app

    house = Path(__file__).resolve().parent.parent / "evals" / "house"
    env = {"HA_URL": "http://x:8123"}
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path / "data"))
    cfgdir = tmp_path / "config"
    import_voice(house, cfgdir, env={**env, "VOICE_SCREEN": "nightstand-jordan"})
    cfg = load_home(cfgdir, env=env)
    h = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))
    srv = Server(cfg, services, h, TurnLog(None), DeviceAuth({}))
    ctl = await aiohttp_client(control_app(srv, lambda: load_home(cfgdir, env=env), "ctl"))
    monkeypatch.setattr("homespeak.core.web.read_token", lambda: "ctl")
    tok, other = "nspanel-addon-token-0123456789ab", "events-only-token-0123456789abcd"
    secrets = Secrets(tmp_path / "data" / "secrets.yaml", env={
        "ADMIN_PASSWORD": "pw", "API_TOKENS": f"nspanel={hash_token(tok)}:events+timers,ha={hash_token(other)}:events"})
    core = Core(Store(cfgdir), secrets, Sessions(tmp_path / "data" / "key", lambda: "pw"),
                control_url=str(ctl.make_url("")).rstrip("/"), screens_url="http://127.0.0.1:9")
    api = await aiohttp_client(core.app())
    auth = {"Authorization": f"Bearer {tok}"}
    timers = services.timers

    pasta = await timers.add("voice-jordan", 60, "pasta")
    tea = await timers.add("voice-jordan", 120, "tea")
    alarm = await timers.add("voice-jordan", 300, "", kind="alarm", clock="6:30 AM")
    r = await api.get("/api/timers", headers=auth)
    body = await r.json()
    assert r.status == 200 and [t["id"] for t in body["timers"]] == [pasta.id, tea.id, alarm.id]
    first = body["timers"][0]
    assert first["device"] == "voice-jordan" and first["room"] == "bedroom" and first["ringing"] is False
    assert (await api.get("/api/timers", headers={"Authorization": f"Bearer {other}"})).status == 403

    clock.t += 61
    await timers.fire_due()
    assert [t["ringing"] for t in (await (await api.get("/api/timers", headers=auth)).json())["timers"]][0]
    # +1 min on the ringing pasta timer: it runs again as a new timer
    r = await api.post("/api/timers/extend", headers=auth, json={"id": pasta.id})
    again = (await r.json())["timer"]
    assert r.status == 200 and again["name"] == "pasta timer" and again["ringing"] is False
    assert (await api.post("/api/timers/extend", headers=auth, json={"id": alarm.id})).status == 404
    # Stop: by ids, whatever device
    clock.t += 60
    await timers.fire_due()
    ringing = [t.id for t in timers.ringing()]
    r = await api.post("/api/timers/stop", headers=auth, json={"ids": ringing})
    assert r.status == 200 and sorted((await r.json())["stopped"]) == sorted(ringing) and timers.ringing() == []
    assert (await api.post("/api/timers/stop", headers=auth, json={})).status == 422
    # Snooze: the alarm comes back in 9 minutes
    clock.t += 300
    await timers.fire_due()
    r = await api.post("/api/timers/snooze", headers=auth, json={"id": alarm.id})
    assert r.status == 200 and (await r.json())["snoozed"] == ["6:30 AM alarm"]
    assert [t.kind for t in timers.list("voice-jordan")] == ["alarm"] and not timers.ringing()
    assert (await api.post("/api/timers/snooze", headers=auth, json={"id": "nope"})).status == 404
    assert (await api.post("/api/timers/bogus", headers=auth, json={})).status == 404

    # Got it by API: down everywhere, acknowledged by the token
    ev = parse_event({"severity": "urgent", "title": "High Wind Warning"}, "api:ha", clock())
    await h.events.put(ev)
    r = await api.post(f"/api/events/{ev.id}/ack", headers=auth)
    assert r.status == 200 and h.events.active() == []
    assert {x["id"]: x for x in h.events.history()}[ev.id]["acked_by"] == "api:nspanel"
    assert (await api.post(f"/api/events/{ev.id}/ack", headers=auth)).status == 404
