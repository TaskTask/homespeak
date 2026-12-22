# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The laptop client finds Homespeak and pairs with a code (#38): the hardware id, the mDNS advert, a typed-in
address when the advert is off, the trust-on-first-use pin, and the whole pairing against the real /v1/pair."""
import asyncio
import json
import os
import stat

import pytest
from test_pairing import DEVICE_HELLO, stack  # noqa: F401 - the voice engine + page fixture

from homespeak.voice.laptop import client, pair
from homespeak.voice.laptop.pair import Found, PairError

PIN = "0123456789abcdef" * 4


def YES(prompt):                                              # the person confirms the pin they saw on the page
    assert "Devices page" in prompt
    return "y"


# ------------------------------------------------------------------ pieces
def test_hardware_id_from_the_mac_else_the_machine_id():
    assert pair.hardware_id(node=0x0011_22AA_BBCC) == "laptop-aabbcc"
    rnd = 0x0100_0000_0000 | 0x123456                        # uuid.getnode's made-up MAC has the multicast bit
    a = pair.hardware_id(node=rnd, machine_id="4c4c4544-0042-3510-8051-b4c04f4e3332")
    assert a.startswith("laptop-") and len(a) == 13 and a == pair.hardware_id(node=rnd,
                                                                             machine_id="4C4C4544-0042-3510-8051-B4C04F4E3332\n")
    with pytest.raises(PairError, match="hardware id"):
        pair.hardware_id(node=rnd, machine_id="")
    from homespeak.voice.pairing import HW_RE
    assert HW_RE.match(pair.hardware_id())                    # what the server takes as a hw


def test_an_advert_is_a_server():
    f = pair.from_service("Homespeak._homespeak._tcp.local.", {b"v": b"1", b"pin": b"ABCDEF0123456789",
                                                               b"name": b"Homespeak"}, ["fe80::1", "192.168.1.20"], 8766)
    assert f == Found("Homespeak", "192.168.1.20", 8766, "abcdef0123456789") and f.server == "wss://192.168.1.20:8766"
    assert pair.from_service("x", {b"v": b"2", b"pin": b"abcdef0123456789"}, ["10.0.0.2"], 8766) is None
    assert pair.from_service("x", {b"v": b"1", b"pin": b"abc"}, ["10.0.0.2"], 8766) is None
    assert pair.from_service("x", {b"v": b"1", b"pin": b"abcdef0123456789"}, ["fe80::1"], 8766) is None
    assert pair.from_service("x", {b"v": b"1", b"pin": b"abcdef0123456789"}, ["10.0.0.2"], 0) is None
    # no name in the TXT: the instance name, printable only
    assert pair.from_service("Den\x07 box._homespeak._tcp.local.", {"v": "1", "pin": "abcdef0123456789"},
                             ["10.0.0.2"], 8766).name == "Den box"


def test_a_typed_in_address():
    assert pair.manual("homespeak.lan").server == "wss://homespeak.lan:8766"
    assert pair.manual("10.0.0.5:9443").server == "wss://10.0.0.5:9443"
    assert pair.manual("wss://h.lan:8766/").server == "wss://h.lan:8766"
    assert pair.manual("h", "AB:CD:EF:01:23:45:67:89").pin == "abcdef0123456789"
    assert pair.manual("h", PIN.upper()).pin == PIN
    for bad in ("", "ws://h:8765", "https://h", "wss://h/v1/device", "h:notaport"):
        with pytest.raises(PairError):
            pair.manual(bad)
    with pytest.raises(PairError, match="short pin"):
        pair.manual("h", "abc")


def test_pin_matches_short_full_or_none():
    assert pair.pin_matches(PIN, "") and pair.pin_matches(PIN, PIN[:16]) and pair.pin_matches(PIN, PIN.upper())
    assert not pair.pin_matches(PIN, "f" * 16) and not pair.pin_matches(PIN, "f" * 64)
    assert pair.pretty_short(PIN) == "0123 4567 89ab cdef" and pair.pretty_code("123456") == "123 456"


def test_a_pair_ok_for_another_slot_or_certificate_is_refused():
    pair.check_ok({"token": "t", "voice": "laptop-aabbcc", "pin": PIN}, "laptop-aabbcc", PIN)
    with pytest.raises(PairError, match="voice slot"):
        pair.check_ok({"token": "t", "voice": None, "screen": "laptop-aabbcc"}, "laptop-aabbcc", PIN)
    with pytest.raises(PairError, match="another certificate"):
        pair.check_ok({"token": "t", "voice": "laptop-aabbcc", "pin": "f" * 64}, "laptop-aabbcc", PIN)
    with pytest.raises(PairError, match="no token"):
        pair.check_ok({"voice": "laptop-aabbcc"}, "laptop-aabbcc", PIN)


def test_the_token_is_kept_mode_600_with_the_other_keys(tmp_path, monkeypatch):
    for k in ("VOICE_SERVER", "VOICE_TLS_PIN", "VOICE_ALLOW_PLAIN", "VOICE_CONFIG"):
        monkeypatch.delenv(k, raising=False)
    f = tmp_path / "cfg" / "laptop.toml"
    f.parent.mkdir()
    f.write_text('server = "ws://old:8765"\nallow_plain = true\nname = "voice-laptop"\n')
    os.chmod(f, 0o644)
    pair.save(f, pair.Paired(token='to"ken', device="laptop-aabbcc", name="laptop-aabbcc", pin=PIN,
                             server="wss://10.0.0.5:8766"))
    assert stat.S_IMODE(f.stat().st_mode) == 0o600 and not pair.loose_mode(f)
    cfg = client.load_client_config(f)
    assert cfg == {"server": "wss://10.0.0.5:8766", "name": "laptop-aabbcc", "tls_pin": PIN, "token": 'to"ken'}
    a = client.parse_args(["--config", str(f)])
    assert (a.server, a.tls_pin, a.name, a.saved_token, a.allow_plain) == \
        ("wss://10.0.0.5:8766", PIN, "laptop-aabbcc", 'to"ken', False)
    assert not a.server_given and not a.pin_given            # --pair looks again rather than reuse these
    assert client.parse_args(["--config", str(f), "--server", "h"]).server_given
    os.chmod(f, 0o644)
    assert pair.loose_mode(f)


def test_choose_asks_when_there_are_several(capsys):
    a, b = Found("A", "10.0.0.1", 8766, "a" * 16), Found("B", "10.0.0.2", 8766, "b" * 16)
    assert pair.choose([a], ask=lambda _: pytest.fail("asked")) is a
    answers = iter(["x", "3", "2"])
    assert pair.choose([a, b], ask=lambda _: next(answers)) is b


# ------------------------------------------------------------------ against the real /v1/pair
async def _approve_when_asked(stack, **body):
    for _ in range(100):
        pending = (await (await stack.core.get("/api/pairing")).json())["pending"]
        if pending:
            p = pending[0]
            return p, await stack.approve(p["id"], code=p["code"], **body)
        await asyncio.sleep(0.05)
    pytest.fail("no pairing request came")


async def test_read_pin_is_the_servers_certificate(stack):
    assert await pair.read_pin("127.0.0.1", stack.port) == stack.pin
    with pytest.raises(PairError, match="can't reach"):
        await pair.read_pin("127.0.0.1", 1, timeout=2)


async def test_pair_by_typed_in_address_then_connect_as_the_hardware_id(stack, monkeypatch, capsys):
    """The live stack's advert is off (HOMESPEAK_MDNS=off): a typed-in address and the code are enough."""
    monkeypatch.setattr(pair, "hardware_id", lambda: "laptop-aabbcc")
    task = asyncio.create_task(pair.find_and_pair(f"127.0.0.1:{stack.port}", None, "laptop-test", label="Desk",
                                                  ask=YES))
    p, (status, res) = await _approve_when_asked(stack, voice=True, area="Office", new={"name": "Desk laptop"})
    assert (p["hw"], p["kind"], p["name"], p["model"]) == ("laptop-aabbcc", "voice", "Desk", "laptop")
    assert status == 200 and res["id"] == "laptop-aabbcc"
    got = await asyncio.wait_for(task, 10)
    assert (got.name, got.device, got.pin, got.server) == \
        ("laptop-aabbcc", "laptop-aabbcc", stack.pin, f"wss://127.0.0.1:{stack.port}")
    out = capsys.readouterr().out
    assert f"Code: {p['code'][:3]} {p['code'][3:]}" in out and pair.pretty_short(stack.pin) in out
    async with stack.http.ws_connect(stack.url("/v1/device?name=laptop-aabbcc"),
                                     headers={"Authorization": f"Bearer {got.token}"}) as dev:
        await dev.send_str(json.dumps(DEVICE_HELLO))
        assert (await stack.next(dev))["t"] == "welcome"


async def test_an_advertised_server_whose_certificate_differs_is_not_paired(stack, monkeypatch):
    async def found(seconds=3.0):
        return [Found("Homespeak", "127.0.0.1", stack.port, "f" * 16)]
    monkeypatch.setattr(pair, "browse", found)
    with pytest.raises(PairError, match="not the advertised"):
        await pair.find_and_pair(None, None, "laptop-test")
    assert (await (await stack.core.get("/api/pairing")).json())["pending"] == []


async def test_an_advertised_server_pairs(stack, monkeypatch, capsys):
    async def found(seconds=3.0):
        return [Found("Homespeak", "127.0.0.1", stack.port, stack.pin[:16])]
    monkeypatch.setattr(pair, "browse", found)
    monkeypatch.setattr(pair, "hardware_id", lambda: "laptop-112233")
    task = asyncio.create_task(pair.find_and_pair(None, None, "laptop-test", ask=YES))
    _, (status, _) = await _approve_when_asked(stack, voice=True, new={"name": "Laptop"})
    assert status == 200 and (await asyncio.wait_for(task, 10)).name == "laptop-112233"


async def test_a_typed_in_pin_must_match(stack):
    with pytest.raises(PairError, match="not the given"):
        await pair.find_and_pair(f"127.0.0.1:{stack.port}", "f" * 16, "laptop-test")
    assert (await (await stack.core.get("/api/pairing")).json())["pending"] == []


async def test_rejected_on_the_page(stack, monkeypatch):
    monkeypatch.setattr(pair, "hardware_id", lambda: "laptop-aabbcc")
    task = asyncio.create_task(pair.find_and_pair(f"127.0.0.1:{stack.port}", stack.pin[:16], "laptop-test"))
    for _ in range(100):
        pending = (await (await stack.core.get("/api/pairing")).json())["pending"]
        if pending:
            break
        await asyncio.sleep(0.05)
    await stack.core.post(f"/api/pairing/{pending[0]['id']}/reject", json={}, headers=stack.page)
    with pytest.raises(PairError, match="rejected"):
        await asyncio.wait_for(task, 10)


async def test_paired_as_a_display_only_is_refused(stack, monkeypatch):
    """A laptop is a voice device: a pair.ok with no voice slot is not kept."""
    monkeypatch.setattr(pair, "hardware_id", lambda: "laptop-aabbcc")
    task = asyncio.create_task(pair.find_and_pair(f"127.0.0.1:{stack.port}", None, "laptop-test"))
    await _approve_when_asked(stack, display=True, new={"name": "Oops"})
    with pytest.raises(PairError, match="voice slot"):
        await asyncio.wait_for(task, 10)


async def test_not_confirmed_keeps_nothing_but_a_full_pin_needs_no_confirmation(stack, monkeypatch):
    """A server that answered could hand out a token nobody approved: unless the full pin came from the person,
    the token is only kept once they say they approved it on the page and it showed the same pin."""
    monkeypatch.setattr(pair, "hardware_id", lambda: "laptop-aabbcc")
    task = asyncio.create_task(pair.find_and_pair(f"127.0.0.1:{stack.port}", stack.pin[:16], "laptop-test",
                                                  ask=lambda _: ""))
    await _approve_when_asked(stack, voice=True, new={"name": "Desk"})
    with pytest.raises(PairError, match="not confirmed"):
        await asyncio.wait_for(task, 10)
    task = asyncio.create_task(pair.find_and_pair(f"127.0.0.1:{stack.port}", stack.pin, "laptop-test",
                                                  ask=lambda _: pytest.fail("asked")))
    await _approve_when_asked(stack, voice=True, device="laptop-aabbcc")
    assert (await asyncio.wait_for(task, 10)).name == "laptop-aabbcc"


# ------------------------------------------------------------------ against a server that isn't Homespeak
@pytest.fixture
async def rogue(tmp_path):
    """A wss:// server that answers /v1/pair with whatever the test says."""
    from aiohttp import web

    from homespeak.voice.tls import ensure_certificate, server_context
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    pin = ensure_certificate(cert, key, ["127.0.0.1"])
    script: list[dict] = []

    async def handler(req):
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        await ws.receive()
        for m in script:
            await ws.send_str(json.dumps(m))
        await ws.close()
        return ws

    app = web.Application()
    app.router.add_get("/v1/pair", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=server_context(cert, key))
    await site.start()
    yield Found("x", "127.0.0.1", site._server.sockets[0].getsockname()[1], ""), pin, script
    await runner.cleanup()


async def test_a_token_before_any_code_is_refused(rogue):
    server, pin, script = rogue
    script[:] = [{"t": "pair.ok", "token": "t", "voice": "laptop-aabbcc", "pin": pin}]
    with pytest.raises(PairError, match="before any code"):
        await pair.pair(server, "laptop-aabbcc", "x", "fw", pin, lambda *a: pytest.fail("no code was sent"))


async def test_a_code_that_isnt_six_digits_is_refused(rogue):
    server, pin, script = rogue
    script[:] = [{"t": "pair.code", "code": "\x1b]0;hi\x07", "id": "r", "pin": pin[:16]}]
    with pytest.raises(PairError, match="6 digits"):
        await pair.pair(server, "laptop-aabbcc", "x", "fw", pin, lambda *a: pytest.fail("shown"))


async def test_server_text_is_printed_without_control_characters(rogue):
    server, pin, script = rogue
    script[:] = [{"t": "pair.refused", "reason": "no\x1b[2J way"}]
    with pytest.raises(PairError) as e:
        await pair.pair(server, "laptop-aabbcc", "x", "fw", pin, lambda *a: None)
    assert "\x1b" not in str(e.value) and "no[2J way" in str(e.value)


async def test_a_given_pin_must_match_an_advertised_server_too(stack, monkeypatch):
    """--pair --tls-pin with no --server: the advert's pin may match its own certificate, the person's must too."""
    async def found(seconds=3.0):
        return [Found("Homespeak", "127.0.0.1", stack.port, stack.pin[:16])]
    monkeypatch.setattr(pair, "browse", found)
    with pytest.raises(PairError, match="not the given"):
        await pair.find_and_pair(None, "f" * 64, "laptop-test")
    with pytest.raises(PairError, match="short pin"):
        await pair.find_and_pair(None, "bad", "laptop-test")
    assert (await (await stack.core.get("/api/pairing")).json())["pending"] == []
    monkeypatch.setattr(pair, "hardware_id", lambda: "laptop-445566")
    task = asyncio.create_task(pair.find_and_pair(None, stack.pin, "laptop-test",
                                                  ask=lambda _: pytest.fail("a full pin needs no confirmation")))
    await _approve_when_asked(stack, voice=True, new={"name": "Laptop"})
    assert (await asyncio.wait_for(task, 10)).pin == stack.pin
