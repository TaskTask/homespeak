# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""#19 (TLS with a pinned certificate, ws:// and wss:// side by side) and #21 (protocol versions, hello first,
640-byte mic frames)."""
import asyncio
import base64
import json
import ssl
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from homespeak.voice import protocol
from homespeak.voice.app import Server
from homespeak.voice.auth import DeviceAuth, hash_token
from homespeak.voice.config import ConfigError, TlsConfig, load_config
from homespeak.voice.devices.hub import Hub
from homespeak.voice.protocol import Refused
from homespeak.voice.tls import (client_ssl, ensure_certificate, normalize_pin, pin_of_pem, pinned_opener,
                                  pretty_pin, server_context)
from homespeak.voice.turnlog.store import TurnLog

from test_chain_and_hub import SILENCE, FakeLink

ROOT = Path(__file__).parent.parent
HELLO = {"t": "hello", "proto": {"major": 1, "minor": 0}, "fw": "t", "mute": False, "caps": {}}


# ------------------------------------------------------------------ versions (#21)
def test_check_proto():
    assert protocol.check_proto({"proto": {"major": 1, "minor": 7}}) == (1, 7)
    assert protocol.check_proto({"proto": {"major": 1}}) == (1, 0)
    assert protocol.check_proto({}) is None                     # a client from before versions: taken as 1.0
    for bad in ({"major": 2, "minor": 0}, {"major": 0}, "1.0", {"minor": 1}, {"major": "x"}):
        with pytest.raises(Refused) as e:
            protocol.check_proto({"proto": bad})
        assert e.value.code == protocol.CLOSE_PROTO and len(e.value.reason.encode()) <= 123
    with pytest.raises(Refused, match=f"server speaks {protocol.PROTO_MAJOR}.{protocol.PROTO_MINOR}"):
        protocol.check_proto({"proto": {"major": 2, "minor": 0}})


@pytest.fixture
def hub(cfg, services, toolset):
    return Hub(cfg, services, toolset, lambda n: None, TurnLog(None))


async def test_welcome_carries_the_server_version(hub):
    link = FakeLink()
    sat = await hub.satellite_connected("voice-left", link)
    await hub.satellite_message(sat, HELLO)
    welcome = next(m for m in link.text if m["t"] == "welcome")
    assert welcome["proto"] == {"major": protocol.PROTO_MAJOR, "minor": protocol.PROTO_MINOR}
    assert sat.proto == (1, 0) and sat.helloed


async def test_a_hello_without_proto_is_still_welcome(hub, caplog):
    link = FakeLink()
    sat = await hub.satellite_connected("voice-left", link)
    await hub.satellite_message(sat, {k: v for k, v in HELLO.items() if k != "proto"})
    assert "welcome" in link.types() and sat.proto is None
    assert "without proto" in caplog.text


async def test_another_major_is_refused(hub):
    sat = await hub.satellite_connected("voice-left", FakeLink())
    with pytest.raises(Refused) as e:
        await hub.satellite_message(sat, {**HELLO, "proto": {"major": 2, "minor": 0}})
    assert e.value.code == protocol.CLOSE_PROTO and "2.0" in e.value.reason
    assert not sat.helloed


@pytest.mark.parametrize("m", [{"t": "wake", "score": 1}, {"t": "timer.stop"}, {"t": "mute", "state": True}])
async def test_hello_must_come_first(hub, m):
    sat = await hub.satellite_connected("voice-left", FakeLink())
    with pytest.raises(Refused) as e:
        await hub.satellite_message(sat, m)
    assert e.value.code == protocol.CLOSE_HELLO_FIRST
    with pytest.raises(Refused) as e:
        hub.satellite_audio(sat, 0, SILENCE)                 # audio before hello too
    assert e.value.code == protocol.CLOSE_HELLO_FIRST


async def test_ping_before_hello_is_fine(hub):
    link = FakeLink()
    sat = await hub.satellite_connected("voice-left", link)
    await hub.satellite_message(sat, {"t": "ping"})
    assert link.types() == ["pong"]


@pytest.mark.parametrize("size", [0, 320, 638, 642, 1280])
async def test_mic_frames_must_be_640_bytes(hub, size):
    sat = await hub.satellite_connected("voice-left", FakeLink())
    await hub.satellite_message(sat, HELLO)
    hub.satellite_audio(sat, 0, SILENCE)                     # 640: fine (turn 0, outside a turn: ignored)
    with pytest.raises(Refused) as e:
        hub.satellite_audio(sat, 0, b"\0" * size)
    assert e.value.code == protocol.CLOSE_BAD_FRAME and str(size) in e.value.reason


async def test_screen_hello_is_versioned(hub):
    link = FakeLink()
    scr = await hub.screen_connected("nightstand-left", link)
    assert link.text[0]["t"] == "hello" and link.text[0]["proto"] == protocol.PROTO
    await hub.screen_message(scr, {"t": "hello", "proto": {"major": 1, "minor": 3}, "fw": "s"})   # optional
    with pytest.raises(Refused):
        await hub.screen_message(scr, {"t": "hello", "proto": {"major": 9, "minor": 0}})


# ------------------------------------------------------------------ config and certificate (#19)
def test_tls_config(tmp_path):
    c = load_config(ROOT / "evals/house/voice.yaml", env={"HA_URL": "http://x:8123", "VOICE_PUBLIC_URL": "http://192.0.2.10:8765",
                                              "VOICE_DATA": str(tmp_path)})
    assert c.tls.enabled and c.tls.port == 8766 and c.tls.plain
    assert c.tls.hosts[0] == "192.0.2.10" and "localhost" in c.tls.hosts
    assert c.tls.cert == tmp_path / "tls" / "cert.pem"
    c = load_config(ROOT / "evals/house/voice.yaml", env={"VOICE_PLAIN": "false", "VOICE_TLS_HOSTS": "homespeak.example.lan, 192.0.2.9"})
    assert not c.tls.plain and c.tls.hosts[:2] == ["homespeak.example.lan", "192.0.2.9"]
    assert not load_config(ROOT / "tests/data/voice.yaml", env={}).tls.enabled   # no server.tls: plain only


def test_plain_off_without_tls_is_an_error():
    env = {"VOICE_TLS_PORT": "off"}
    assert not load_config(ROOT / "evals/house/voice.yaml", env=env).tls.enabled
    with pytest.raises(ConfigError, match="plain"):
        load_config(ROOT / "evals/house/voice.yaml", env={**env, "VOICE_PLAIN": "false"})


def test_certificate_is_made_once_and_pinned(tmp_path):
    from cryptography import x509
    cert, key = tmp_path / "tls/cert.pem", tmp_path / "tls/key.pem"
    pin = ensure_certificate(cert, key, ["192.0.2.10", "homespeak.example.lan", "localhost"])
    assert pin == pin_of_pem(cert.read_text()) and len(pin) == 64
    assert key.stat().st_mode & 0o777 == 0o600
    c = x509.load_pem_x509_certificate(cert.read_bytes())
    san = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert [str(i) for i in san.get_values_for_type(x509.IPAddress)] == ["192.0.2.10"]
    assert san.get_values_for_type(x509.DNSName) == ["homespeak.example.lan", "localhost"]
    assert c.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert ensure_certificate(cert, key, ["other"]) == pin       # kept: a new one would break every pin
    assert normalize_pin(pretty_pin(pin)) == pin and normalize_pin("sha256:" + pin.upper()) == pin
    with pytest.raises(ValueError):
        normalize_pin("abc")


# ------------------------------------------------------------------ the server on both ports
class Running:
    def __init__(self, srv: Server, runner: web.AppRunner, plain: int, tls: int):
        self.srv, self.runner, self.plain, self.tls = srv, runner, plain, tls


@pytest.fixture
async def running(cfg, services, toolset, tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    pin = ensure_certificate(cert, key, ["127.0.0.1"])
    services.sounds.public_url = "http://voice.invalid:8765"

    async def start(plain: bool = True) -> Running:
        cfg.tls = TlsConfig(port=0, hosts=["127.0.0.1"], cert=cert, key=key, plain=plain)
        hub = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))
        srv = Server(cfg, services, hub, TurnLog(None), DeviceAuth({"voice-left": hash_token("tok"),
                                                                    "nightstand-left": hash_token("stok")}))
        srv.tls_pin = pin
        runner = web.AppRunner(srv.app())
        await runner.setup()
        a = web.TCPSite(runner, "127.0.0.1", 0)
        b = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=server_context(cert, key))
        await a.start()
        await b.start()
        ports = [s._server.sockets[0].getsockname()[1] for s in (a, b)]
        cfg.tls.port = ports[1]
        r = Running(srv, runner, *ports)
        runners.append(runner)
        return r

    runners: list[web.AppRunner] = []
    start.pin = pin
    yield start
    for r in runners:
        await r.cleanup()


async def _hello(ws) -> dict:
    await ws.send_str(json.dumps(HELLO))
    while True:
        m = await asyncio.wait_for(ws.receive(), 5)
        if m.type == aiohttp.WSMsgType.TEXT and json.loads(m.data)["t"] == "welcome":
            return json.loads(m.data)


async def test_wss_with_the_pin_and_ws_side_by_side(running):
    r = await running()
    auth = {"Authorization": "Bearer tok"}
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=client_ssl(running.pin))) as http:
        async with http.ws_connect(f"wss://127.0.0.1:{r.tls}/v1/device?name=voice-left", headers=auth) as ws:
            assert (await _hello(ws))["proto"] == protocol.PROTO
            sat = r.srv.hub.satellites["voice-left"]
            assert sat.secure
            # its sounds come from the https origin it connected to, not the plain public_url
            assert r.srv.services.sounds.base_for("voice-left") == f"https://127.0.0.1:{r.tls}"
            async with http.get(f"https://127.0.0.1:{r.tls}/healthz") as h:
                tls = (await h.json())["tls"]
            assert tls["pin"] == running.pin and tls["plain_links"] == [] and tls["plain"]
        async with http.ws_connect(f"ws://127.0.0.1:{r.plain}/v1/device?name=voice-left", headers=auth) as ws:
            await _hello(ws)
            assert not r.srv.hub.satellites["voice-left"].secure
            # and on plain ws:// from the plain origin it connected to (1.8: clients refuse any other)
            assert r.srv.services.sounds.base_for("voice-left") == f"http://127.0.0.1:{r.plain}"
            async with http.get(f"http://127.0.0.1:{r.plain}/healthz") as h:
                assert (await h.json())["tls"]["plain_links"] == ["voice-left"]


async def test_a_wrong_pin_never_connects(running):
    r = await running()
    with pytest.raises(aiohttp.ServerFingerprintMismatch):
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=client_ssl("ab" * 32))) as http:
            await http.ws_connect(f"wss://127.0.0.1:{r.tls}/v1/device?name=voice-left",
                                  headers={"Authorization": "Bearer tok"})
    with pytest.raises(aiohttp.ClientConnectorCertificateError):   # and an unpinned client doesn't trust it
        async with aiohttp.ClientSession() as http:
            await http.get(f"https://127.0.0.1:{r.tls}/healthz")


async def test_plain_off(running):
    r = await running(plain=False)
    async with aiohttp.ClientSession() as http:
        with pytest.raises(aiohttp.WSServerHandshakeError) as e:
            await http.ws_connect(f"ws://127.0.0.1:{r.plain}/v1/screen?name=nightstand-left",
                                  headers={"Authorization": "Bearer stok"})
        assert e.value.status == 403
        async with http.get(f"http://127.0.0.1:{r.plain}/healthz") as h:      # the docker healthcheck
            assert h.status == 200
        async with http.get(f"http://127.0.0.1:{r.plain}/tls/cert.pem") as h:
            assert pin_of_pem(await h.text()) == running.pin


async def test_admin_page_only_over_tls(running):
    r = await running()
    async with aiohttp.ClientSession() as http:
        async with http.get(f"http://127.0.0.1:{r.plain}/api/turns?limit=1", allow_redirects=False) as h:
            assert h.status == 308 and h.headers["Location"] == f"https://127.0.0.1:{r.tls}/api/turns?limit=1"
        async with http.post(f"http://127.0.0.1:{r.plain}/api/timers/clear") as h:
            assert h.status == 403
    opener = pinned_opener(running.pin)
    import urllib.error
    import urllib.request
    url = f"https://127.0.0.1:{r.tls}/api/turns?limit=1"
    auth = "Basic " + base64.b64encode(b"admin:pw").decode()

    def get(u, pin_opener=opener, headers=None):
        with pin_opener.open(urllib.request.Request(u, headers=headers or {}), timeout=5) as resp:
            return resp.status
    assert await asyncio.to_thread(get, url, opener, {"Authorization": auth}) == 200
    with pytest.raises(urllib.error.HTTPError):
        await asyncio.to_thread(get, url)                                 # no password: 401
    with pytest.raises((ssl.SSLError, urllib.error.URLError)):
        await asyncio.to_thread(get, url, pinned_opener("cd" * 32), {"Authorization": auth})


async def test_refusals_close_with_a_reason(running):
    r = await running()
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=client_ssl(running.pin))) as http:
        url = f"wss://127.0.0.1:{r.tls}/v1/device?name=voice-left"
        cases = [(json.dumps({**HELLO, "proto": {"major": 2, "minor": 0}}), protocol.CLOSE_PROTO, "not supported"),
                 (json.dumps({"t": "wake", "score": 1}), protocol.CLOSE_HELLO_FIRST, "hello must come first"),
                 (b"\x01\x00\x00\x00" + b"\0" * 100, protocol.CLOSE_HELLO_FIRST, "audio")]
        for data, code, words in cases:
            async with http.ws_connect(url, headers={"Authorization": "Bearer tok"}) as ws:
                await (ws.send_str(data) if isinstance(data, str) else ws.send_bytes(data))
                m = await asyncio.wait_for(ws.receive(), 5)
                assert m.type == aiohttp.WSMsgType.CLOSE and m.data == code and words in m.extra
        async with http.ws_connect(url, headers={"Authorization": "Bearer tok"}) as ws:
            await _hello(ws)
            await ws.send_bytes(protocol.pack_audio(protocol.KIND_MIC, 0, 0, b"\0" * 320))
            while True:
                m = await asyncio.wait_for(ws.receive(), 5)
                if m.type != aiohttp.WSMsgType.TEXT:
                    break
            assert m.type == aiohttp.WSMsgType.CLOSE and m.data == protocol.CLOSE_BAD_FRAME and "320" in m.extra


async def test_hello_says_which_firmware_image_it_runs(hub):
    """1.3: `board` and `variant` in hello, for the Devices page's firmware check (core/firmware.py)."""
    sat = await hub.satellite_connected("voice-left", FakeLink())
    await hub.satellite_message(sat, {**HELLO, "fw": "satellite1-1a2b3c4", "board": "Satellite1", "variant": "std"})
    assert (sat.fw, sat.board, sat.variant) == ("satellite1-1a2b3c4", "satellite1", "std")
    sat2 = await hub.satellite_connected("voice-right", FakeLink())
    await hub.satellite_message(sat2, {**HELLO, "board": "../etc", "variant": 3})
    assert (sat2.board, sat2.variant) == ("", "")
