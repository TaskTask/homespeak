# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Restart the voice engine from the web page (#3): between turns, and never while a timer or alarm rings."""
import asyncio
import signal
from pathlib import Path
from types import SimpleNamespace

import pytest

from homespeak.core.auth import Sessions
from homespeak.core.secretstore import Secrets
from homespeak.core.store import Store
from homespeak.core.web import TOKEN_DENIED, Core
from homespeak.importer import import_voice
from homespeak.voice import control
from homespeak.voice.app import Server
from homespeak.voice.auth import hash_token
from homespeak.voice.config import load_home
from homespeak.voice.control import control_app
from homespeak.voice.timers.store import TimerStore

HOUSE = Path(__file__).parent.parent / "evals" / "house"
ENV = {"HA_URL": "http://x:8123"}


@pytest.fixture
def cfgdir(tmp_path, monkeypatch):
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path / "data"))
    out = tmp_path / "config"
    import_voice(HOUSE, out, env={**ENV, "VOICE_SCREEN": "voice_dev"})
    return out


def _server(cfg, timers):
    hub = SimpleNamespace(satellites={}, screens={}, brain_factory=SimpleNamespace(clear=lambda: None))
    services = SimpleNamespace(ha=SimpleNamespace(connected=True), exposure=SimpleNamespace(entities={}), timers=timers)
    return Server(cfg, services, hub, None, None), hub


async def _until(cond, tries=200):
    for _ in range(tries):
        if cond():
            return
        await asyncio.sleep(0.01)


async def test_busy_counts_a_ringing_timer_but_reload_and_talking_now_do_not(cfgdir, tmp_path):
    cfg = load_home(cfgdir, env=ENV)
    timers = TimerStore(tmp_path / "timers.sqlite")
    srv, hub = _server(cfg, timers)
    assert srv.busy() == []
    t = await timers.add("voice-jordan", 1, "pasta")
    await timers.start_ringing([t])
    # ringing between its alert turns, or with the device not linked at all: still busy for a restart
    assert srv.busy() == ["voice-jordan"]
    assert srv.busy(rings=False) == []
    assert srv.status()["devices"]["voice-jordan"]["busy"] is False      # the Devices page's "Talking now"
    r = await asyncio.wait_for(srv.reload(load_home(cfgdir, env=ENV), idle_poll_s=0.01), 1)   # rings carry on
    assert r["ok"]
    hub.satellites["voice-jordan"] = SimpleNamespace(turn=object())
    assert srv.status()["devices"]["voice-jordan"]["busy"] is True
    await timers.dismiss("voice-jordan")
    assert srv.busy() == ["voice-jordan"]           # the turn is still open
    hub.satellites["voice-jordan"].turn = None
    assert srv.busy() == []


async def test_restart_waits_for_the_ring_and_the_turn_then_stops_once(cfgdir, tmp_path, monkeypatch, aiohttp_client):
    cfg = load_home(cfgdir, env=ENV)
    timers = TimerStore(tmp_path / "timers.sqlite")
    srv, hub = _server(cfg, timers)
    killed = []
    monkeypatch.setattr(control.os, "kill", lambda pid, sig: killed.append(sig))
    monkeypatch.setattr(control, "RESTART_POLL_S", 0.01)
    ctl = await aiohttp_client(control_app(srv, lambda: load_home(cfgdir, env=ENV), "tok"))
    auth = {"Authorization": "Bearer tok"}
    alarm = await timers.add("voice-jordan", 1, "", kind="alarm", clock="6:30 AM")
    await timers.start_ringing([alarm])
    hub.satellites["voice-kid"] = SimpleNamespace(turn=object())
    r = await (await ctl.post("/restart", headers=auth)).json()
    assert r == {"ok": True, "busy": ["voice-jordan", "voice-kid"], "waiting": True}
    again = await (await ctl.post("/restart", headers=auth)).json()
    assert again["already"] is True                  # a second press joins the first
    await asyncio.sleep(0.05)
    assert killed == []
    await timers.dismiss("voice-jordan")
    await asyncio.sleep(0.05)
    assert killed == []                              # the conversation is still under way
    hub.satellites["voice-kid"].turn = None
    await _until(lambda: killed)
    await asyncio.sleep(0.05)
    assert killed == [signal.SIGTERM]


async def test_restart_gives_up_waiting_after_the_longest_ring(cfgdir, tmp_path, monkeypatch, aiohttp_client):
    cfg = load_home(cfgdir, env=ENV)
    srv, hub = _server(cfg, TimerStore(tmp_path / "timers.sqlite"))
    hub.satellites["voice-jordan"] = SimpleNamespace(turn=object())       # a turn that never ends
    killed = []
    monkeypatch.setattr(control.os, "kill", lambda pid, sig: killed.append(sig))
    monkeypatch.setattr(control, "RESTART_POLL_S", 0.01)
    monkeypatch.setattr(control, "RESTART_WAIT_S", 0.05)
    ctl = await aiohttp_client(control_app(srv, lambda: load_home(cfgdir, env=ENV), "tok"))
    await ctl.post("/restart", headers={"Authorization": "Bearer tok"})
    await _until(lambda: killed)
    assert killed == [signal.SIGTERM]


def test_the_wait_outlasts_an_alarm_nobody_stops():
    from homespeak.voice.timers.store import ALARM_RING_MAX_S
    assert control.RESTART_WAIT_S > ALARM_RING_MAX_S


async def test_core_restarts_for_a_person_never_a_token(cfgdir, tmp_path, monkeypatch, aiohttp_client):
    cfg = load_home(cfgdir, env=ENV)
    srv, _ = _server(cfg, TimerStore(tmp_path / "timers.sqlite"))
    killed = []
    monkeypatch.setattr(control.os, "kill", lambda pid, sig: killed.append(sig))
    ctl = await aiohttp_client(control_app(srv, lambda: load_home(cfgdir, env=ENV), "ctl"))
    monkeypatch.setattr("homespeak.core.web.read_token", lambda: "ctl")
    tok = "full-api-token-0123456789abcdef0"
    secrets = Secrets(tmp_path / "data" / "secrets.yaml", env={"ADMIN_PASSWORD": "pw", "API_TOKENS": f"ci={hash_token(tok)}"})
    core = Core(Store(cfgdir), secrets, Sessions(tmp_path / "data" / "key", lambda: "pw"),
                control_url=str(ctl.make_url("")).rstrip("/"), screens_url="http://127.0.0.1:9")
    api = await aiohttp_client(core.app())
    assert "/api/voice-engine/" in TOKEN_DENIED
    r = await api.post("/api/voice-engine/restart", headers={"Authorization": f"Bearer {tok}"})
    assert r.status == 403
    await asyncio.sleep(0.02)
    assert killed == []
    me = await (await api.post("/api/login", json={"user": "admin", "password": "pw"}, headers={"X-Homespeak": "1"})).json()
    h = {"X-Homespeak": "1", "X-CSRF-Token": me.get("csrf", "")}
    r = await api.post("/api/voice-engine/restart", headers=h)
    assert r.status == 200 and (await r.json()) == {"ok": True, "busy": [], "waiting": False}
    await _until(lambda: killed)
    assert killed == [signal.SIGTERM]
