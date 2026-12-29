# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Pairing (docs/screen-protocol-2-only.md, step 1): /v1/pair, the token store, approval on the Devices page, revoke,
the mDNS advert. End to end: a fake device on wss://, the voice engine, its control API and core's web API."""
import asyncio
import json
import os
import stat
from pathlib import Path

import aiohttp
import pytest
import yaml
from aiohttp import web

from homespeak.core.auth import Sessions
from homespeak.core.secretstore import Secrets
from homespeak.core.store import Store, default_screen_doc
from homespeak.core.web import Core
from homespeak.importer import import_voice
from homespeak.voice import mdns, protocol
from homespeak.voice.app import Server
from homespeak.voice.auth import DeviceAuth, hash_token
from homespeak.voice.config import TlsConfig, load_home
from homespeak.voice.control import control_app
from homespeak.voice.devices.hub import Hub
from homespeak.voice.pairing import Pairing, PairRefused, TokenStore, parse_hello
from homespeak.voice.tls import client_ssl, ensure_certificate, server_context
from homespeak.voice.turnlog.store import TurnLog

ROOT = Path(__file__).parent.parent
HOUSE = ROOT / "evals" / "house"
ENV = {"HA_URL": "http://x:8123"}
H = {"X-Homespeak": "1"}
FULL, AGENTS, SCREENS = "full-token-for-tests-0123456789", "agents-token-for-tests-012345", "screens-token-for-tests-01234"
ENV_TOKEN = "env-device-token-voice-jordan-0123"
DEVICE_HELLO = {"t": "hello", "proto": {"major": 1, "minor": 1}, "fw": "t", "mute": False, "caps": {}}


class Stack:
    """The voice engine (TLS port), its control API, core's web API and a signed-in page."""

    def __init__(self, srv, port, pin, core, cfgdir, data):
        self.srv, self.port, self.pin, self.core, self.cfgdir, self.data = srv, port, pin, core, cfgdir, data
        self.http: aiohttp.ClientSession | None = None
        self.page: dict = {}

    def url(self, path: str, scheme: str = "wss") -> str:
        return f"{scheme}://127.0.0.1:{self.port}{path}"

    async def pair_link(self, hw="nightstand-aabbcc", kind="display", name="Test panel"):
        ws = await self.http.ws_connect(self.url("/v1/pair"))
        await ws.send_str(json.dumps({"t": "hello", "proto": {"major": 1, "minor": 1}, "hw": hw, "kind": kind,
                                      "fw": "fw-1", "name": name}))
        code = await self.next(ws)
        assert code["t"] == "pair.code" and len(code["code"]) == 6 and code["code"].isdigit()
        assert code["pin"] == self.pin[:16]
        return ws, code

    @staticmethod
    async def next(ws, timeout: float = 5) -> dict:
        while True:
            m = await asyncio.wait_for(ws.receive(), timeout)
            if m.type == aiohttp.WSMsgType.CLOSE:
                return {"closed": m.data, "reason": m.extra}
            if m.type != aiohttp.WSMsgType.TEXT:
                return {"closed": ws.close_code, "type": m.type}
            d = json.loads(m.data)
            if d.get("t") not in ("ping", "rings"):  # background: pings, and the house's ringing list
                return d

    async def approve(self, rid, **body):
        r = await self.core.post(f"/api/pairing/{rid}/approve", json=body, headers=self.page)
        text = await r.text()
        try:
            return r.status, json.loads(text)
        except ValueError:
            return r.status, {"error": text}


@pytest.fixture
async def stack(tmp_path, monkeypatch, aiohttp_client, services, toolset):
    data = tmp_path / "data"
    monkeypatch.setenv("HOMESPEAK_DATA", str(data))
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    cfgdir = tmp_path / "config"
    import_voice(HOUSE, cfgdir, env={**ENV, "VOICE_SCREEN": "voice_dev"})
    cfg = load_home(cfgdir, env=ENV)
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    pin = ensure_certificate(cert, key, ["127.0.0.1"])
    cfg.tls = TlsConfig(port=0, hosts=["127.0.0.1"], cert=cert, key=key, plain=True)
    tokens = TokenStore(data / "voice" / "device_tokens.json")
    hub = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))
    srv = Server(cfg, services, hub, TurnLog(None),
                 DeviceAuth({"voice-jordan": hash_token(ENV_TOKEN)}, store=tokens))
    srv.pairing = Pairing(tokens)
    srv.tls_pin = pin
    runner = web.AppRunner(srv.app())
    await runner.setup()
    plain = web.TCPSite(runner, "127.0.0.1", 0)
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=server_context(cert, key))
    await plain.start()
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    cfg.tls.port = port
    ctl = await aiohttp_client(control_app(srv, lambda: load_home(cfgdir, env=ENV), "ctl"))
    monkeypatch.setattr("homespeak.core.web.read_token", lambda: "ctl")
    secrets = Secrets(data / "secrets.yaml", env={
        "ADMIN_PASSWORD": "pw",
        "API_TOKENS": f"full={hash_token(FULL)},agents={hash_token(AGENTS)}:agents,"
                      f"screens={hash_token(SCREENS)}:screens+agents"})
    core = Core(Store(cfgdir), secrets, Sessions(data / "key", lambda: secrets.get("ADMIN_PASSWORD")),
                control_url=str(ctl.make_url("")).rstrip("/"), screens_url="http://127.0.0.1:9")
    st = Stack(srv, port, pin, await aiohttp_client(core.app()), cfgdir, data)
    st.core_obj = core
    st.plain_port = plain._server.sockets[0].getsockname()[1]
    r = await st.core.post("/api/login", json={"password": "pw"}, headers=H)
    st.page = {**H, "X-CSRF-Token": (await r.json())["csrf"]}
    st.http = aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=client_ssl(pin)))
    yield st
    await st.http.close()
    await runner.cleanup()


# ------------------------------------------------------------------ the whole way
async def test_pair_a_new_display_then_connect_with_its_token(stack):
    ws, code = await stack.pair_link()
    listed = await (await stack.core.get("/api/pairing")).json()
    assert listed["pin"] == stack.pin[:16]                 # the page shows the server's pin beside the code
    pending = listed["pending"]
    assert [(p["name"], p["code"], p["kind"], p["hw"]) for p in pending] == \
        [("Test panel", code["code"], "display", "nightstand-aabbcc")]
    status, res = await stack.approve(code["id"], code=code["code"], display=True, area="Office",
                                      new={"name": "Bedroom"})
    assert status == 200 and res["ok"] and res["id"] == "nightstand-aabbcc"      # its ID is its hardware id
    ok = await stack.next(ws)
    assert ok["t"] == "pair.ok" and ok["screen"] == "nightstand-aabbcc" and ok["voice"] is None
    assert ok["device"] == "nightstand-aabbcc" and ok["pin"] == stack.pin
    assert (await stack.next(ws))["closed"] == 1000
    token = ok["token"]
    # the device is in the config, with its friendly name and area, and the voice engine knows its screen
    # without a restart
    dev = yaml.safe_load((stack.cfgdir / "devices.yaml").read_text())["devices"]["nightstand-aabbcc"]
    assert dev["capabilities"] == ["display"] and dev["room"] == "Office" and dev["name"] == "Bedroom"
    assert (stack.cfgdir / "screens" / "nightstand-aabbcc.yaml").exists()
    assert (await (await stack.core.get("/api/pairing")).json())["pending"] == []
    # it connects to the normal endpoint, as its hardware id, with the token
    async with stack.http.ws_connect(stack.url("/v1/screen?name=nightstand-aabbcc"),
                                     headers={"Authorization": f"Bearer {token}"}) as scr:
        assert (await stack.next(scr))["t"] == "hello"
    rows = (await (await stack.core.get("/api/pairing/tokens?device=nightstand-aabbcc")).json())["tokens"]
    assert len(rows) == 1 and rows[0]["hw"] == "nightstand-aabbcc" and rows[0]["screen"] == "nightstand-aabbcc"
    assert rows[0]["last_used"] and rows[0]["created_by"] == "admin" and "hash" not in rows[0]
    # the token only opens the names it was paired for
    with pytest.raises(aiohttp.WSServerHandshakeError) as e:
        await stack.http.ws_connect(stack.url("/v1/device?name=voice-jordan"), headers={"Authorization": f"Bearer {token}"})
    assert e.value.status == 401


async def test_pair_a_voice_slot_onto_an_existing_device(stack):
    ws, code = await stack.pair_link(hw="bench-01", kind="voice", name="Bench mic")
    status, res = await stack.approve(code["id"], code=code["code"], voice=True, device="voice-mac")
    assert status == 200 and res["id"] == "voice-mac"
    ok = await stack.next(ws)
    assert ok["t"] == "pair.ok" and ok["voice"] == "bench-01" and ok["screen"] is None and ok["device"] == "voice-mac"
    row = (await (await stack.core.get("/api/devices/voice-mac")).json())
    assert (row.get("device") or row)["voice"]["id"] == "bench-01"        # the slot is now the hardware id
    async with stack.http.ws_connect(stack.url("/v1/device?name=bench-01"),
                                     headers={"Authorization": f"Bearer {ok['token']}"}) as dev:
        await dev.send_str(json.dumps(DEVICE_HELLO))
        assert (await stack.next(dev))["t"] == "welcome"


async def test_pair_a_new_voice_device_connects_without_a_restart(stack):
    ws, code = await stack.pair_link(hw="kitchen-1", kind="both", name="Kitchen")
    status, res = await stack.approve(code["id"], code=code["code"], voice=True, display=True, area="Kitchen",
                                      new={"name": "Kitchen"})
    assert status == 200 and res["id"] == "kitchen-1" and res["reload"]["restart_needed_for"] == []
    ok = await stack.next(ws)
    assert ok["voice"] == "kitchen-1" and ok["screen"] == "kitchen-1"
    auth = {"Authorization": f"Bearer {ok['token']}"}
    async with stack.http.ws_connect(stack.url("/v1/device?name=kitchen-1"), headers=auth) as dev:
        await dev.send_str(json.dumps(DEVICE_HELLO))
        assert (await stack.next(dev))["t"] == "welcome"
    async with stack.http.ws_connect(stack.url("/v1/screen?name=kitchen-1"), headers=auth) as scr:
        assert (await stack.next(scr))["t"] == "hello"


async def test_a_satellite1_pairs_and_connects_with_the_firmwares_own_hellos(stack):
    """The Satellite1 firmware's pair and device hellos, exactly as it sends them (esphome/tests/fixtures, written
    by its host tests): a voice device whose ID is its hardware id, said by model on the page."""
    fixtures = Path(__file__).resolve().parents[1] / "esphome" / "tests" / "fixtures"
    pair_hello = json.loads((fixtures / "pair_hello.json").read_text())
    device_hello = json.loads((fixtures / "device_hello.json").read_text())
    hw = pair_hello["hw"]
    ws = await stack.http.ws_connect(stack.url("/v1/pair"))
    await ws.send_str(json.dumps(pair_hello))
    code = await stack.next(ws)
    assert code["t"] == "pair.code" and code["pin"] == stack.pin[:16]
    [req] = (await (await stack.core.get("/api/pairing")).json())["pending"]
    assert (req["hw"], req["kind"], req["model"], req["name"]) == (hw, "voice", "satellite1", hw)
    status, res = await stack.approve(code["id"], code=code["code"], voice=True, area="Office",
                                      new={"name": "Office"})
    assert status == 200 and res["id"] == hw
    ok = await stack.next(ws)
    # the firmware keeps the token only for its own voice slot and the full pin built into it (pairing.cpp)
    assert ok["t"] == "pair.ok" and ok["voice"] == hw and ok["screen"] is None and ok["pin"] == stack.pin
    auth = {"Authorization": f"Bearer {ok['token']}"}
    async with stack.http.ws_connect(stack.url(f"/v1/device?name={hw}"), headers=auth) as dev:
        await dev.send_str(json.dumps(device_hello))
        welcome = await stack.next(dev)
        assert welcome["t"] == "welcome" and welcome["proto"]["major"] == 1
        assert {"follow_up_s", "duck_db", "min_wake_score", "wake_sound"} <= set(welcome["config"])
        assert welcome["timers"] == []
        # its health (hello diag) reaches the status core's Devices page reads
        st = stack.srv.status()["devices"][hw]
        assert st["diag"]["rssi"] == -61 and st["diag"]["reset"] == "software" and "at" in st["diag"]
        assert stack.srv.hub.satellites[hw].lead_s == 1.5


async def test_the_log_says_a_devices_health_and_sound_while_linked(stack, caplog):
    """#137 case b and #166: the server's log shows what the device's sleep sound is doing (at hello and when it
    changes) and the health it reports while linked (the `diag` message, 1.10), so a soak is provable from logs."""
    import logging
    caplog.set_level(logging.INFO, logger="homespeak.voice.devices.hub")
    hello = {"t": "hello", "proto": {"major": 1, "minor": 10}, "fw": "satellite1-test", "mute": False,
             "caps": {"wake_words": ["hey_jarvis"], "sounds": [], "generated": [], "speaker": True},
             "diag": {"rssi": -50, "uptime_s": 100, "heap_free": 80000, "heap_min": 30000, "links": 2},
             "sound": {"playing": True, "sound": "ocean", "volume": 3, "ends_at": None}}
    async with stack.http.ws_connect(stack.url("/v1/device?name=voice-jordan"),
                                     headers={"Authorization": f"Bearer {ENV_TOKEN}"}) as dev:
        await dev.send_str(json.dumps(hello))
        assert (await stack.next(dev))["t"] == "welcome"
        await dev.send_str(json.dumps({"t": "sound.state", "playing": True, "sound": "ocean", "volume": 3,
                                       "ends_at": None}))          # the same: no second line
        await dev.send_str(json.dumps({"t": "diag", "why": "sound_started",
                                       "diag": {"uptime_s": 700, "heap_free": 64000, "heap_min": 7000,
                                                "heap_largest": 30720, "links": 2, "bogus": "x"}}))
        await dev.send_str(json.dumps({"t": "sound.state", "playing": False, "sound": "ocean", "volume": 3,
                                       "ends_at": None}))
        await dev.send_str(json.dumps({"t": "diag", "why": "../junk", "diag": {"heap_free": 60000}}))
        await dev.send_str(json.dumps({"t": "ping"}))
        assert (await stack.next(dev))["t"] == "pong"   # everything before it was handled
        st = stack.srv.status()["devices"]["voice-jordan"]
        assert st["diag"]["heap_free"] == 60000 and "at" in st["diag"]   # the newest health, for the Devices page
    lines = [r.getMessage() for r in caplog.records if r.name == "homespeak.voice.devices.hub"]
    assert "voice-jordan: sound at hello: ocean playing, volume 3" in lines
    assert "voice-jordan: health (sound_started), up 700 s, heap 62 kB (min 6 kB, largest 30 kB), link 2" in lines
    assert "voice-jordan: sound: nothing playing" in lines
    assert "voice-jordan: health (?), heap 58 kB" in lines
    assert sum(x.startswith("voice-jordan: sound") for x in lines) == 2
    assert not any("unknown message diag" in x for x in lines)


def test_parse_hello_model():
    h = parse_hello({"hw": "satellite1-a1b2c3", "kind": "voice", "model": "Satellite1"})
    assert h["model"] == "satellite1"
    assert parse_hello({"hw": "voice-pe-a1b2c3", "kind": "voice", "model": "voice-pe-8mb"})["model"] == "voice-pe-8mb"
    assert parse_hello({"hw": "abcd1234", "kind": "voice"})["model"] == ""
    for junk in ("../x", "x" * 33, "two words", "-lead"):
        assert parse_hello({"hw": "abcd1234", "kind": "voice", "model": junk})["model"] == ""


# ------------------------------------------------------------------ no, expired, wrong
async def test_rejected(stack):
    ws, code = await stack.pair_link()
    r = await stack.core.post(f"/api/pairing/{code['id']}/reject", json={}, headers=stack.page)
    assert r.status == 200
    assert (await stack.next(ws))["t"] == "pair.rejected"
    assert (await stack.next(ws))["closed"] == 4010
    assert stack.srv.pairing.store.list() == []
    assert "nightstand-aabbcc" not in (yaml.safe_load((stack.cfgdir / "devices.yaml").read_text())["devices"])


async def test_expires(stack):
    stack.srv.pairing.ttl_s = 0.3
    ws, code = await stack.pair_link()
    assert (await stack.next(ws))["t"] == "pair.expired"
    assert (await stack.next(ws))["closed"] == 4011
    assert (await (await stack.core.get("/api/pairing")).json())["pending"] == []
    status, _ = await stack.approve(code["id"], code=code["code"], display=True, new={"name": "Late"})
    assert status == 404
    assert stack.srv.pairing.store.list() == []


async def test_the_code_must_match_and_a_gone_device_is_not_paired(stack):
    ws, code = await stack.pair_link()
    wrong = "000000" if code["code"] != "000000" else "111111"
    status, res = await stack.approve(code["id"], code=wrong, display=True, new={"name": "X"})
    assert status == 422 and "code" in res["error"]
    status, res = await stack.approve(code["id"], code=code["code"])
    assert status == 422                                        # neither slot
    await ws.close()
    await asyncio.sleep(0.1)
    status, _ = await stack.approve(code["id"], code=code["code"], display=True, new={"name": "X"})
    assert status == 404 and stack.srv.pairing.store.list() == []


async def test_rate_limited_per_address_and_capped(stack):
    stack.srv.pairing.rate_per_ip = 2
    stack.srv.pairing.max_pending_per_ip = 1
    a, _ = await stack.pair_link(hw="a")
    b = await stack.http.ws_connect(stack.url("/v1/pair"))
    await b.send_str(json.dumps({"t": "hello", "hw": "b", "kind": "voice"}))
    refused = await stack.next(b)
    assert refused["t"] == "pair.refused" and "waiting" in refused["reason"]
    assert (await stack.next(b))["closed"] == 4029
    with pytest.raises(aiohttp.WSServerHandshakeError) as e:     # a third link in the window
        await stack.http.ws_connect(stack.url("/v1/pair"))
    assert e.value.status == 429
    await a.close()


async def test_hello_must_come_first_and_be_valid(stack):
    async with stack.http.ws_connect(stack.url("/v1/pair")) as ws:
        await ws.send_str(json.dumps({"t": "ping"}))
        assert (await stack.next(ws))["t"] == "pair.refused"
        assert (await stack.next(ws))["closed"] == 4002
    async with stack.http.ws_connect(stack.url("/v1/pair")) as ws:
        await ws.send_str(json.dumps({"t": "hello", "hw": "bad id!", "kind": "voice"}))
        assert (await stack.next(ws))["t"] == "pair.refused"
        assert (await stack.next(ws))["closed"] == 4003


async def test_never_over_plain_ws(stack):
    async with aiohttp.ClientSession() as http:
        with pytest.raises(aiohttp.WSServerHandshakeError) as e:
            await http.ws_connect(f"ws://127.0.0.1:{stack.plain_port}/v1/pair")
        assert e.value.status == 403
        stack.srv.cfg.tls = TlsConfig()                    # TLS off altogether: still never in clear
        with pytest.raises(aiohttp.WSServerHandshakeError) as e:
            await http.ws_connect(f"ws://127.0.0.1:{stack.plain_port}/v1/pair")
        assert e.value.status == 403


# ------------------------------------------------------------------ slots, rollback, races (review of PR #36)
async def test_a_slot_another_paired_device_holds_needs_an_explicit_replace(stack):
    first = await _paired_screen(stack, hw="panel-a")
    old = await stack.http.ws_connect(stack.url("/v1/screen?name=panel-a"),
                                      headers={"Authorization": f"Bearer {first}"})
    assert (await stack.next(old))["t"] == "hello"
    # another screen onto panel-a's device: the display slot would move from panel-a to panel-b
    ws, code = await stack.pair_link(hw="panel-b")
    status, res = await stack.approve(code["id"], code=code["code"], display=True, device="panel-a")
    assert status == 409 and res["in_use"]["paired"][0]["hw"] == "panel-a"
    assert [t["hw"] for t in stack.srv.pairing.store.list()] == ["panel-a"]     # nothing changed
    status, res = await stack.approve(code["id"], code=code["code"], display=True, device="panel-a", replace=True)
    assert status == 200
    ok = await stack.next(ws)
    assert ok["t"] == "pair.ok" and ok["screen"] == "panel-b" and ok["device"] == "panel-a"
    assert (await stack.next(old))["closed"] == 4004
    assert [t["hw"] for t in stack.srv.pairing.store.list()] == ["panel-b"]


def _voice_dev_screen(stack) -> dict:
    """screens/voice_dev.yaml, voice-jordan's display slot in the test house, with something to recognise it by."""
    doc = {**default_screen_doc("voice_dev", paired_voice="voice-jordan"), "screen_brightness": 77, "protocol": "2"}
    Store(stack.cfgdir).save_screen("voice_dev", doc, "test")
    return yaml.safe_load((stack.cfgdir / "screens" / "voice_dev.yaml").read_text())


async def test_a_display_paired_onto_an_existing_device_moves_its_slot_and_keeps_its_pages(stack):
    old_doc = _voice_dev_screen(stack)
    before = (await (await stack.core.get("/api/devices/voice-jordan")).json())
    before = before.get("device") or before
    assert before["display"]["screen_id"] == "voice_dev"
    ws, code = await stack.pair_link(hw="nightstand-d1b804", kind="display", name="nightstand-d1b804")
    status, res = await stack.approve(code["id"], code=code["code"], display=True, device="voice-jordan")
    assert status == 200 and res["id"] == "voice-jordan"
    ok = await stack.next(ws)
    assert ok["t"] == "pair.ok" and ok["screen"] == "nightstand-d1b804" and ok["device"] == "voice-jordan"
    after = (await (await stack.core.get("/api/devices/voice-jordan")).json())
    after = after.get("device") or after
    assert after["display"]["screen_id"] == "nightstand-d1b804" and after["voice"]["id"] == "voice-jordan"
    new_doc = yaml.safe_load((stack.cfgdir / "screens" / "nightstand-d1b804.yaml").read_text())
    assert new_doc["pages"] == old_doc["pages"] and new_doc["paired_voice"] == "voice-jordan"
    assert new_doc["screen_brightness"] == 77 and str(new_doc["protocol"]) == "2"
    assert new_doc.get("topic", "nightstand-d1b804") == "nightstand-d1b804"
    assert (stack.cfgdir / "screens" / "voice_dev.yaml").exists()      # the old file stays until someone removes it
    async with stack.http.ws_connect(stack.url("/v1/screen?name=nightstand-d1b804"),
                                     headers={"Authorization": f"Bearer {ok['token']}"}) as scr:
        assert (await stack.next(scr))["t"] == "hello"


async def test_a_device_with_its_screen_file_already_there_is_that_device(stack):
    # screens/<hw>.yaml made ahead of pairing (the agent API, or the old slot copied by hand): no new device
    doc = _voice_dev_screen(stack)
    (stack.cfgdir / "screens" / "nightstand-0000aa.yaml").write_text(yaml.safe_dump({**doc, "topic": "nightstand-0000aa"}))
    r = await stack.core.put("/api/devices/voice-jordan", headers=stack.page,
                             json={"display": {"enabled": True, "screen_id": "nightstand-0000aa"}})
    assert r.status == 200, await r.text()       # a screens/*.yaml no device lists belongs to nobody: it can be taken
    ws, code = await stack.pair_link(hw="nightstand-0000aa")
    status, res = await stack.approve(code["id"], code=code["code"], display=True, new={"name": "Spare"})
    assert status == 200 and res["id"] == "voice-jordan"
    assert (await stack.next(ws))["screen"] == "nightstand-0000aa"


async def test_a_screen_file_no_device_lists_becomes_a_device_when_paired_with_no_name(stack):
    # screens/<hw>.yaml made ahead of pairing with no device listing it (a screen-only row on the Devices page),
    # approved without a name or an area: the device is still written, so the voice engine knows the screen
    Store(stack.cfgdir).save_screen("nightstand-a884fc", default_screen_doc("nightstand-a884fc"), "test")
    ws, code = await stack.pair_link(hw="nightstand-a884fc", name="nightstand-a884fc")
    status, res = await stack.approve(code["id"], code=code["code"], display=True)
    assert status == 200 and res["ok"] and res["id"] == "nightstand-a884fc"
    ok = await stack.next(ws)
    assert ok["t"] == "pair.ok" and ok["screen"] == "nightstand-a884fc"
    dev = yaml.safe_load((stack.cfgdir / "devices.yaml").read_text())["devices"]["nightstand-a884fc"]
    assert dev["capabilities"] == ["display"] and dev["screen"] == "nightstand-a884fc"
    row = (await (await stack.core.get("/api/devices/nightstand-a884fc")).json())
    assert not (row.get("device") or row)["from_screen_only"]
    async with stack.http.ws_connect(stack.url("/v1/screen?name=nightstand-a884fc"),
                                     headers={"Authorization": f"Bearer {ok['token']}"}) as scr:
        assert (await stack.next(scr))["t"] == "hello"


def test_the_engine_only_pairs_a_slot_named_by_the_hardware_id(tmp_path):
    async def go():
        p = Pairing(TokenStore(tmp_path / "t.json"))
        req = p.open({"hw": "nightstand-d1b804", "kind": "display", "fw": "", "name": "x"}, "192.0.2.1")
        with pytest.raises(ValueError):
            p.approve(req.id, req.code, "voice-jordan", "", "voice_dev", "admin")
        rec = p.approve(req.id, req.code, "voice-jordan", "", "nightstand-d1b804", "admin")
        assert rec.screen == "nightstand-d1b804" and rec.hw == "nightstand-d1b804"
    asyncio.run(go())


async def test_a_device_tokens_name_cannot_be_paired_over(stack):
    ws, code = await stack.pair_link(hw="imposter", kind="voice")
    for replace in (False, True):
        status, res = await stack.approve(code["id"], code=code["code"], voice=True, device="voice-jordan",
                                          replace=replace)
        assert status == 409 and "DEVICE_TOKENS" in res["error"]
    assert stack.srv.pairing.store.list() == []
    await ws.close()


async def test_a_save_whose_approval_fails_is_undone(stack):
    ws, code = await stack.pair_link()
    real = stack.core_obj._after_save

    async def expire_meanwhile(entry):
        out = await real(entry)
        stack.srv.pairing.reject(code["id"])               # the request goes away while the page saves
        return out
    stack.core_obj._after_save = expire_meanwhile
    status, _ = await stack.approve(code["id"], code=code["code"], display=True, new={"name": "Orphan"})
    stack.core_obj._after_save = real
    assert status == 404
    assert "nightstand-aabbcc" not in yaml.safe_load((stack.cfgdir / "devices.yaml").read_text())["devices"]
    assert not (stack.cfgdir / "screens" / "nightstand-aabbcc.yaml").exists()
    assert stack.srv.pairing.store.list() == []


async def test_a_revoke_during_the_upgrade_still_closes_the_link(stack, monkeypatch):
    token = await _paired_screen(stack)
    tid = stack.srv.pairing.store.list()[0]["id"]
    real = web.WebSocketResponse.prepare

    async def revoked_meanwhile(self, request):
        if request.path == "/v1/screen" and not self.prepared:
            await stack.srv.revoke_tokens(tid=tid)         # lands between the token check and the link's start
        return await real(self, request)
    monkeypatch.setattr(web.WebSocketResponse, "prepare", revoked_meanwhile)
    scr = await stack.http.ws_connect(stack.url("/v1/screen?name=test-panel"),
                                      headers={"Authorization": f"Bearer {token}"})
    assert (await stack.next(scr))["closed"] == 4004
    assert "test-panel" not in stack.srv.hub.screens


async def test_a_refused_request_replaces_nothing_and_attempts_stay_bounded(tmp_path, monkeypatch):
    p = Pairing(TokenStore(tmp_path / "t.json"), max_pending_per_ip=1)
    hello = {"kind": "display", "fw": "", "name": "x"}
    p.open({**hello, "hw": "x"}, "192.0.2.1")
    a = p.open({**hello, "hw": "a"}, "192.0.2.2")
    with pytest.raises(PairRefused):
        p.open({**hello, "hw": "a"}, "192.0.2.1")           # 192.0.2.1 is full: refused ...
    assert p.get(a.id) is a and not a.result.done()        # ... and the waiting "a" is untouched
    monkeypatch.setattr("homespeak.voice.pairing.MAX_TRACKED_IPS", 3)
    for i in range(10):
        assert p.admit(f"10.1.0.{i}") is None
    assert len(p._attempts) <= 3


# ------------------------------------------------------------------ who may approve
@pytest.mark.parametrize("token", [FULL, AGENTS, SCREENS])
async def test_api_tokens_cannot_pair_whatever_their_scope(stack, token):
    ws, code = await stack.pair_link()
    auth = {"Authorization": f"Bearer {token}"}
    assert (await stack.core.get("/api/pairing", headers=auth)).status == 403
    r = await stack.core.post(f"/api/pairing/{code['id']}/approve", headers=auth,
                              json={"code": code["code"], "display": True, "new": {"id": "sneaky"}})
    assert r.status == 403
    assert (await stack.core.post(f"/api/pairing/{code['id']}/reject", json={}, headers=auth)).status == 403
    assert (await stack.core.get("/api/pairing/tokens", headers=auth)).status == 403
    assert (await stack.core.delete("/api/pairing/tokens/x", headers=auth)).status == 403
    assert stack.srv.pairing.store.list() == [] and stack.srv.pairing.get(code["id"]) is not None
    await ws.close()


async def test_signed_out_or_without_csrf_cannot_approve(stack):
    ws, code = await stack.pair_link()
    async with aiohttp.ClientSession() as anon:
        r = await anon.post(stack.core.make_url(f"/api/pairing/{code['id']}/approve"), headers=H,
                            json={"code": code["code"], "display": True, "new": {"id": "x"}})
        assert r.status == 401
    r = await stack.core.post(f"/api/pairing/{code['id']}/approve", headers=H,      # signed in, no CSRF token
                              json={"code": code["code"], "display": True, "new": {"id": "x"}})
    assert r.status == 403
    assert stack.srv.pairing.store.list() == []
    await ws.close()


# ------------------------------------------------------------------ revoke
async def _paired_screen(stack, hw="test-panel"):
    """A new display device paired with hardware id `hw` (so its device and its screen are `hw`)."""
    ws, code = await stack.pair_link(hw=hw)
    await stack.approve(code["id"], code=code["code"], display=True, new={"name": "Test panel"})
    ok = await stack.next(ws)
    return ok["token"]


async def test_revoke_drops_the_link_and_the_token_stops_working(stack):
    token = await _paired_screen(stack)
    auth = {"Authorization": f"Bearer {token}"}
    scr = await stack.http.ws_connect(stack.url("/v1/screen?name=test-panel"), headers=auth)
    assert (await stack.next(scr))["t"] == "hello"
    tid = (await (await stack.core.get("/api/pairing/tokens?device=test-panel")).json())["tokens"][0]["id"]
    r = await stack.core.delete(f"/api/pairing/tokens/{tid}", headers=stack.page)
    assert r.status == 200 and (await r.json())["revoked"] == [tid]
    closed = await stack.next(scr)
    assert closed["closed"] == 4004
    with pytest.raises(aiohttp.WSServerHandshakeError) as e:
        await stack.http.ws_connect(stack.url("/v1/screen?name=test-panel"), headers=auth)
    assert e.value.status == 401
    assert (await stack.core.delete(f"/api/pairing/tokens/{tid}", headers=stack.page)).status == 404


async def test_a_removed_device_or_a_name_with_no_device_gets_401_not_404(stack):
    # a screen reads three 401s in a row as "removed from Homespeak, pair again": never a 404 for these
    token = await _paired_screen(stack)
    auth = {"Authorization": f"Bearer {token}"}
    for name in ("no-such-screen", "voice_dev"):                # no device, or another device's name
        with pytest.raises(aiohttp.WSServerHandshakeError) as e:
            await stack.http.ws_connect(stack.url(f"/v1/screen?name={name}"), headers=auth)
        assert e.value.status == 401
    assert (await stack.core.delete("/api/devices/test-panel", headers=stack.page)).status == 200
    with pytest.raises(aiohttp.WSServerHandshakeError) as e:
        await stack.http.ws_connect(stack.url("/v1/screen?name=test-panel"), headers=auth)
    assert e.value.status == 401


async def test_pairing_the_same_hardware_again_replaces_its_token(stack):
    old = await _paired_screen(stack, hw="esp32-x")
    scr = await stack.http.ws_connect(stack.url("/v1/screen?name=esp32-x"), headers={"Authorization": f"Bearer {old}"})
    assert (await stack.next(scr))["t"] == "hello"
    ws, code = await stack.pair_link(hw="esp32-x")
    # no device picked: the device whose slot already is this hardware id, not a new one
    status, res = await stack.approve(code["id"], code=code["code"], display=True, new={"name": "Again"})
    assert status == 200 and res["id"] == "esp32-x"
    new = (await stack.next(ws))["token"]
    assert (await stack.next(scr))["closed"] == 4004
    assert [t["hw"] for t in stack.srv.pairing.store.list()] == ["esp32-x"]
    assert new != old


async def test_removing_the_device_revokes_its_tokens(stack):
    token = await _paired_screen(stack)
    r = await stack.core.delete("/api/devices/test-panel", headers=stack.page)
    assert r.status == 200                  # the reload prunes it (or core revokes it, if the reload is pending)
    assert stack.srv.pairing.store.list() == []
    assert stack.srv.pairing.store.match("test-panel", token) is None


async def _paired_voice(stack, hw="office-sat"):
    """A new voice-only device paired with hardware id `hw` (a Satellite1): its device and voice slot are `hw`."""
    ws, code = await stack.pair_link(hw=hw, kind="voice", name="Office")
    status, _ = await stack.approve(code["id"], code=code["code"], voice=True, area="Office", new={"name": "Office"})
    assert status == 200
    return (await stack.next(ws))["token"]


async def _device_link(stack, hw, token):
    """Open `hw`'s device link: "welcome", or the handshake's HTTP status."""
    try:
        async with stack.http.ws_connect(stack.url(f"/v1/device?name={hw}"),
                                         headers={"Authorization": f"Bearer {token}"}) as dev:
            await dev.send_str(json.dumps(DEVICE_HELLO))
            return (await stack.next(dev))["t"]
    except aiohttp.WSServerHandshakeError as e:
        return e.status


async def test_turning_voice_off_keeps_the_devices_token(stack):
    """#221 (the #128 bench run, Dec 28): turning a voice device's voice off by the API revoked its paired token,
    so the Satellite1 had to be paired again. Only deleting the device revokes it."""
    token = await _paired_voice(stack)
    dev = await stack.http.ws_connect(stack.url("/v1/device?name=office-sat"),
                                      headers={"Authorization": f"Bearer {token}"})
    await dev.send_str(json.dumps(DEVICE_HELLO))
    assert (await stack.next(dev))["t"] == "welcome"
    r = await stack.core.put("/api/devices/office-sat", headers=stack.page, json={"voice": {"enabled": False}})
    assert r.status == 200, await r.text()
    [rec] = stack.srv.pairing.store.list()
    assert rec["device"] == "office-sat" and rec["voice"] == "office-sat"
    # its voice is off at once: the link closes (4006, never 4004: "removed, pair again") and a new one is an
    # unknown device (404), never a bad token (401: the firmware takes three as "pair again")
    while "closed" not in (m := await stack.next(dev)):
        pass                                              # what the server sent after welcome
    assert m["closed"] == 4006
    assert await _device_link(stack, "office-sat", token) == 404
    r = await stack.core.put("/api/devices/office-sat", headers=stack.page,
                             json={"voice": {"enabled": True, "id": "office-sat"}})
    assert r.status == 200, await r.text()
    assert await _device_link(stack, "office-sat", token) == "welcome"      # the same token, no pairing


async def test_moving_a_voice_to_another_device_keeps_its_token_and_deleting_that_one_revokes_it(stack):
    """#221: the hardware's voice moves from one device record to another: its token stays and follows it, so
    deleting the device it is on now revokes it (and deleting the one it left doesn't)."""
    token = await _paired_voice(stack)
    r = await stack.core.post("/api/devices", headers=stack.page,
                              json={"id": "desk", "name": "Desk", "area": "Office", "voice": {"enabled": False},
                                    "display": {"enabled": False}})
    assert r.status == 201, await r.text()
    r = await stack.core.put("/api/devices/office-sat", headers=stack.page, json={"voice": {"enabled": False}})
    assert r.status == 200, await r.text()
    r = await stack.core.put("/api/devices/desk", headers=stack.page,
                             json={"voice": {"enabled": True, "id": "office-sat"}})
    assert r.status == 200, await r.text()
    [rec] = stack.srv.pairing.store.list()
    assert rec["device"] == "desk"
    assert await _device_link(stack, "office-sat", token) == "welcome"
    assert (await stack.core.delete("/api/devices/office-sat", headers=stack.page)).status == 200
    assert len(stack.srv.pairing.store.list()) == 1
    assert (await stack.core.delete("/api/devices/desk", headers=stack.page)).status == 200
    assert stack.srv.pairing.store.list() == []
    assert await _device_link(stack, "office-sat", token) == 401


def test_prune_keeps_a_token_while_its_device_is_there(tmp_path):
    s = TokenStore(tmp_path / "t.json", clock=lambda: 1000.0)
    _, rec = s.add("office", "sat-1", "", hw="sat-1", kind="voice", by="admin")
    assert s.prune(set(), set(), {"office"}, {}) == []                       # voice off: kept
    assert s.prune({"sat-1"}, set(), {"office", "desk"}, {"sat-1": "desk"}) == []
    assert TokenStore(tmp_path / "t.json").records[rec.id].device == "desk"  # moved with its hardware, saved
    assert [r.id for r in s.prune(set(), set(), {"office"}, {})] == [rec.id]  # its device (desk) went
    # another board paired onto the device's voice slot: the old board's token goes, though its device stays
    _, old = s.add("office", "sat-1", "", hw="sat-1", kind="voice", by="admin")
    assert s.prune(set(), set(), {"office"}, {}) == []                       # voice off: kept
    assert [r.id for r in s.prune({"sat-2"}, set(), {"office"}, {"sat-2": "office"})] == [old.id]
    # a display paired again with other hardware does the same for the old screen's token
    _, scr = s.add("office", "", "panel-1", hw="panel-1", kind="display", by="admin")
    assert [r.id for r in s.prune(set(), {"panel-2"}, {"office"}, {}, {"panel-2": "office"})] == [scr.id]
    # a voice id and a screen id may be the same name (one board doing both): kept apart
    _, both = s.add("office", "kit-1", "kit-1", hw="kit-1", kind="both", by="admin")
    assert s.prune(set(), {"kit-1"}, {"office", "desk"}, {}, {"kit-1": "desk"}) == []    # voice off, screen moved
    assert s.records[both.id].device == "desk"


# ------------------------------------------------------------------ DEVICE_TOKENS keep working
async def test_env_tokens_still_work_beside_paired_ones(stack):
    await _paired_screen(stack)
    auth = {"Authorization": f"Bearer {ENV_TOKEN}"}
    async with stack.http.ws_connect(stack.url("/v1/device?name=voice-jordan"), headers=auth) as dev:
        await dev.send_str(json.dumps(DEVICE_HELLO))
        assert (await stack.next(dev))["t"] == "welcome"
    assert "voice-jordan" not in [t["device"] for t in stack.srv.pairing.store.list()]
    with pytest.raises(aiohttp.WSServerHandshakeError) as e:          # and only for its own name
        await stack.http.ws_connect(stack.url("/v1/device?name=voice-mac"), headers=auth)
    assert e.value.status == 401


def test_device_auth_env_unchanged():
    a = DeviceAuth({"voice-jordan": hash_token("t1"), "voice_dev": hash_token("t2")})
    assert a.check("voice-jordan", "Bearer t1") and a.check("voice_dev", "Bearer t2")
    assert not a.check("voice-jordan", "Bearer t2") and not a.check("voice-jordan", None)
    assert a.identify("voice-jordan", "Bearer t1") == "env:voice-jordan"
    assert DeviceAuth({}, allow_open=True).check("anything", None)


# ------------------------------------------------------------------ the token store
def test_token_store_keeps_only_hashes_mode_600(tmp_path):
    p = tmp_path / "data" / "voice" / "device_tokens.json"
    s = TokenStore(p, clock=lambda: 1000.0)
    token, rec = s.add("panel", "", "panel", hw="hw1", kind="display", by="admin")
    assert token not in p.read_text() and hash_token(token) in p.read_text()
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    again = TokenStore(p)
    assert again.match("panel", token).id == rec.id and again.match("other", token) is None
    assert again.match("panel", token + "x") is None
    assert [r.id for r in again.prune({"voice-jordan"}, {"other"})] == [rec.id] and again.list() == []


def test_parse_hello():
    h = parse_hello({"hw": "nightstand-d1b804", "kind": "Both", "fw": "1.2\n", "name": "  Kitchen\x00 panel  "})
    assert h == {"hw": "nightstand-d1b804", "kind": "both", "fw": "1.2", "name": "Kitchen panel", "model": ""}
    assert parse_hello({"hw": "abcd1234", "kind": "voice"})["name"] == "abcd1234"
    # the hardware id becomes the device's ID, its slot names and a file name: device-id rules only
    for bad in ({"hw": "", "kind": "voice"}, {"hw": "x" * 65, "kind": "voice"}, {"hw": "ok", "kind": "tv"},
                {"hw": "AA:BB:CC:01", "kind": "voice"}, {"hw": "Nightstand-D1B804", "kind": "voice"},
                {"hw": "../etc", "kind": "voice"}, {"hw": "-lead", "kind": "voice"}, {"hw": "a.b", "kind": "voice"}):
        with pytest.raises(PairRefused):
            parse_hello(bad)


# ------------------------------------------------------------------ mDNS
def test_mdns_settings_and_txt():
    s = mdns.MdnsSettings.from_env({})
    assert s.enabled and s.name == "Homespeak" and s.addresses == []
    s = mdns.MdnsSettings.from_env({"HOMESPEAK_MDNS": "off", "HOMESPEAK_MDNS_NAME": "House",
                                    "HOMESPEAK_MDNS_ADDRESS": "192.0.2.10, nope"})
    assert not s.enabled and s.name == "House" and s.addresses == ["192.0.2.10"]
    pin = "AB:CD:" + "ef" * 30
    assert mdns.txt(pin, "House") == {"v": "1", "pin": "abcdefefefefefef", "name": "House"}
    assert mdns.looks_like_docker_bridge(["172.18.0.2"]) and not mdns.looks_like_docker_bridge(["192.0.2.10"])
    xml = mdns.avahi_service_xml("House", 8766, pin)
    assert "<type>_homespeak._tcp</type>" in xml and "<port>8766</port>" in xml and "pin=abcdefefefefefef" in xml


def test_mdns_skips_bridges_and_overlays():
    from types import SimpleNamespace as NS

    def ad(name, *ips):
        return NS(nice_name=name, name=name, ips=[NS(ip=i) for i in ips])
    host = [ad("lo", "127.0.0.1"), ad("docker0", "172.17.0.1"), ad("br-1a2b", "172.18.0.1"),
            ad("tailscale0", "100.100.24.2"), ad("eth0", "192.0.2.10", ("fe80::1", 0, 2)), ad("veth9", "169.254.1.1")]
    assert mdns.local_addresses(host) == ["192.0.2.10"]
    assert mdns.local_addresses([ad("docker0", "172.17.0.2")]) == ["172.17.0.2"]     # a bridged container


async def test_mdns_advert_registers_the_service(monkeypatch):
    seen = {}

    class FakeAZC:
        async def async_register_service(self, info, allow_name_change=False):
            seen["info"] = info

        async def async_unregister_service(self, info):
            seen["gone"] = info

        async def async_close(self):
            seen["closed"] = True

    monkeypatch.setattr("zeroconf.asyncio.AsyncZeroconf", FakeAZC)
    pin = "0123456789abcdef" + "0" * 48
    ad = mdns.Advert(mdns.MdnsSettings(name="House", addresses=["192.0.2.10"]), 8766, pin)
    assert await ad.start()
    info = seen["info"]
    assert info.type == "_homespeak._tcp.local." and info.name == "House._homespeak._tcp.local."
    assert info.port == 8766 and info.parsed_addresses() == ["192.0.2.10"]
    assert info.properties == {b"v": b"1", b"pin": b"0123456789abcdef", b"name": b"House"}
    await ad.stop()
    assert seen["gone"] is info and seen["closed"]
    assert not await mdns.Advert(mdns.MdnsSettings(enabled=False), 8766, pin).start()
    assert not await mdns.Advert(mdns.MdnsSettings(), 8766, "").start()       # no TLS, no advert
