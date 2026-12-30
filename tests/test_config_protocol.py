# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
import pytest

from homespeak.voice import protocol
from homespeak.voice.auth import DeviceAuth, hash_token
from homespeak.voice.config import ConfigError, expand_env, load_config


def test_expand_env_defaults():
    assert expand_env("${A}-${B:-x}", {"A": "1"}) == "1-x"
    assert expand_env({"k": ["${A}"]}, {"A": "v"}) == {"k": ["v"]}
    assert expand_env("${MISSING}", {}) == ""


def test_load_config(cfg):
    assert cfg.brain == "test"
    assert cfg.devices["voice-left"].room == "bedroom"
    assert cfg.screens == {"nightstand-left": "voice-left", "nightstand-right": "voice-right"}
    assert cfg.ha_url == "http://ha.invalid:8123"
    assert len(cfg.prompt_hash) == 12


def test_a_leftover_side_is_ignored(tmp_path):
    """Area is a device's only place: `side:` from an older file loads without error and is not kept."""
    from homespeak.voice.config import DeviceConfig, load_home
    (tmp_path / "voice").mkdir()
    (tmp_path / "voice" / "voice.yaml").write_text(
        "brain: t\nbrains:\n  t: { kind: chain, llm: { vendor: openrouter, model: m } }\n")
    (tmp_path / "devices.yaml").write_text(
        "default_agent: default\ndevices:\n  voice-left: { capabilities: [voice], room: bedroom, side: left }\n")
    cfg = load_home(tmp_path, env={})
    assert cfg.devices["voice-left"].room == "bedroom"
    assert "side" not in DeviceConfig.__dataclass_fields__
    c = load_config(tmp_path / "voice" / "voice.yaml", env={}, raw={
        "brain": "t", "brains": {"t": {"kind": "chain", "llm": {"vendor": "openrouter", "model": "m"}}},
        "devices": {"voice-right": {"room": "bedroom", "side": "right"}}})
    assert c.devices["voice-right"].room == "bedroom"


def test_a_devices_name_is_its_label(tmp_path):
    """devices.yaml `name` is what a reply calls a device that isn't a nightstand (Dec 25 2026)."""
    from homespeak.voice.config import load_home
    (tmp_path / "voice").mkdir()
    (tmp_path / "voice" / "voice.yaml").write_text(
        "brain: t\nbrains:\n  t: { kind: chain, llm: { vendor: openrouter, model: m } }\n")
    (tmp_path / "devices.yaml").write_text(
        "default_agent: default\ndevices:\n  satellite1-c41db4: { capabilities: [voice], room: office, "
        "name: '  Office   speaker ' }\n  voice-left: { capabilities: [voice], room: bedroom, name: '${SECRET}' }\n")
    cfg = load_home(tmp_path, env={"SECRET": "hunter2"})
    assert cfg.devices["satellite1-c41db4"].label == "Office speaker"
    assert cfg.devices["voice-left"].label == "${SECRET}"            # outside text: never env-expanded


def test_repo_voice_yaml_loads():
    from pathlib import Path
    root = Path(__file__).parent.parent
    c = load_config(root / "evals/house/voice.yaml", env={"HA_URL": "http://x:8123"})
    assert c.brain in c.brains
    # one nightstand has voice, plus the Mac app (#18), and a screen alone in the dining room (#159)
    assert list(c.devices) == ["voice-jordan", "voice-mac", "wall-panel"]
    assert c.devices["wall-panel"].capabilities == ("display",) and c.screens.get("wall-panel") == "wall-panel"
    assert c.fallback_brain in c.brains
    f = c.features
    assert (f.weather_entity, f.weather_fallback) == ("weather.pirateweather", "weather.home")
    assert f.music_provider == "music_assistant" and f.calendars == {"Calendar": "your calendar"}   # the owner, Dec 13: his own only
    assert f.shopping_list == "todo.to_do" and "weather.home" in f.entity_ids()
    c = load_config(root / "evals/house/voice.yaml", env={"HA_URL": "http://x:8123", "VOICE_SHOPPING_LIST": "todo.other"})
    assert c.features.shopping_list == "todo.other"


def test_bad_brain(tmp_path):
    p = tmp_path / "v.yaml"
    p.write_text("brain: nope\nbrains: {a: {kind: chain}}\n")
    with pytest.raises(ConfigError):
        load_config(p, env={})


def test_audio_frame_roundtrip():
    pcm = b"\x01\x02" * 320
    data = protocol.pack_audio(protocol.KIND_MIC, 300, 70000, pcm)
    f = protocol.unpack_audio(data)
    assert (f.kind, f.turn, f.seq, f.pcm) == (1, 300 & 0xFF, 70000 & 0xFFFF, pcm)
    with pytest.raises(protocol.ProtocolError):
        protocol.unpack_audio(b"\x09\x00\x00\x00")
    with pytest.raises(protocol.ProtocolError):
        protocol.unpack_audio(b"\x01\x00")


def test_messages():
    assert protocol.parse(protocol.msg("wake", score=0.9)) == {"t": "wake", "score": 0.9}
    with pytest.raises(protocol.ProtocolError):
        protocol.parse("[1]")
    assert [len(f) for f in protocol.frames(b"\x00" * 700)] == [640, 640]


def test_device_auth():
    a = DeviceAuth({"voice-left": hash_token("secret")})
    assert a.check("voice-left", "Bearer secret")
    assert not a.check("voice-left", "Bearer nope")
    assert not a.check("voice-right", "Bearer secret")
    assert not a.check("voice-left", None)
    assert DeviceAuth({}, allow_open=True).check("x", None)
    assert not DeviceAuth({}, allow_open=False).check("x", None)


def test_same_origin():
    from aiohttp.test_utils import make_mocked_request
    from homespeak.voice.app import same_origin
    ok = make_mocked_request("POST", "/x", headers={"Host": "homespeak.example.lan:8765", "Origin": "http://homespeak.example.lan:8765"})
    assert same_origin(ok)
    for bad in ({"Host": "homespeak.example.lan:8765", "Origin": "http://homespeak.example.lan:8765.evil.com"},
                {"Host": "homespeak.example.lan:8765", "Origin": "http://evil.com/?homespeak.example.lan:8765"},
                {"Host": "homespeak.example.lan:8765"}):
        assert not same_origin(make_mocked_request("POST", "/x", headers=bad))


async def test_refused_upgrade_closes_connection_and_logs_once(cfg, services, caplog):
    """The Arduino WebSocket client writes 'This is a webSocket client!' after a refused upgrade; with the
    connection closed that never reaches aiohttp's parser (no BadHttpMethod traceback), and the refusal is one line."""
    import asyncio
    import logging
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from homespeak.voice.app import Server
    srv = Server(cfg, services, hub=None, turnlog=None, auth=DeviceAuth({"voice_dev": hash_token("right")}))
    app = web.Application()
    app.router.add_get("/v1/screen", srv.screen_ws)
    ts = TestServer(app)
    await ts.start_server()
    try:
        caplog.set_level(logging.WARNING, logger="homespeak.voice")
        for _ in range(3):
            r, w = await asyncio.open_connection(ts.host, ts.port)
            w.write(b"GET /v1/screen?name=voice_dev HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                    b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                    b"Authorization: Bearer wrong\r\n\r\n")
            await w.drain()
            data = await asyncio.wait_for(r.read(), 5)  # read() returns only once the server closes
            assert data.startswith(b"HTTP/1.1 401")
            assert b"Connection: close" in data
            w.close()
        refusals = [rec for rec in caplog.records if "refused" in rec.getMessage()]
        assert len(refusals) == 1 and "voice_dev" in refusals[0].getMessage()
    finally:
        await ts.close()


def test_quiet_bad_requests_filter():
    import logging
    from aiohttp.http_exceptions import BadHttpMethod
    from homespeak.voice.app import QuietBadRequests
    try:
        raise BadHttpMethod("This is a webSocket client!")
    except BadHttpMethod as e:
        rec = logging.LogRecord("aiohttp.server", logging.ERROR, __file__, 1, "Error handling request from %s",
                                ("192.0.2.5",), (type(e), e, e.__traceback__))
    assert QuietBadRequests().filter(rec)
    assert rec.exc_info is None and rec.levelno == logging.INFO
    assert rec.getMessage() == "Error handling request from 192.0.2.5 (BadHttpMethod)"
