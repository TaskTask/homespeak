# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""#24: a link that takes over another device's is logged and shown on the Devices page; reconnects are limited."""
import asyncio
import logging

import aiohttp
import pytest

from homespeak.core.web import Core
from homespeak.voice import protocol
from homespeak.voice.devices.links import TAKEOVER_KEEP_S, LinkWatch

from test_chain_and_hub import FakeLink
from test_tls_versioning import _hello, running  # noqa: F401  (the fixture)


class Clock:
    def __init__(self):
        self.wall, self.mono = 1_800_000_000.0, 1000.0

    def tick(self, s):
        self.wall += s
        self.mono += s


def watch(limit=3, window_s=60.0):
    c = Clock()
    return LinkWatch(now=lambda: c.wall, mono=lambda: c.mono, limit=limit, window_s=window_s), c


def test_the_reconnect_limit_counts_only_the_links_let_open():
    w, c = watch(limit=3)
    assert [w.allow("voice-left") for _ in range(3)] == [True] * 3
    assert not w.allow("voice-left")
    assert w.allow("voice-right")                       # per device
    c.tick(30)
    assert not w.allow("voice-left")                    # refused ones don't count, but don't free a place either
    assert w.status("voice-left")["held_back"] == 2
    c.tick(30)                                          # the first three are a minute old
    assert w.allow("voice-left")
    c.tick(TAKEOVER_KEEP_S)
    assert w.status("voice-left") == {}                 # an hour later there's nothing to say


def test_a_takeover_from_another_address_is_kept_for_an_hour():
    w, c = watch()
    assert not w.took_over("voice-left", "10.0.0.5", "10.0.0.5")    # the device itself, back first
    assert w.status("voice-left") == {}
    assert w.took_over("voice-left", "10.0.0.9", "10.0.0.5")
    c.tick(10)
    assert w.took_over("voice-left", "10.0.0.5", "10.0.0.9")
    st = w.status("voice-left")
    assert st["takeovers"] == 2 and st["last_from"] == "10.0.0.5" and st["last_was"] == "10.0.0.9"
    assert st["last_at"] == c.wall and w.recent("voice-left") == 2
    c.tick(TAKEOVER_KEEP_S - 5)
    assert w.status("voice-left")["takeovers"] == 1
    c.tick(10)
    assert w.status("voice-left") == {} and w.recent("voice-left") == 0


async def test_the_hub_closes_the_old_link_and_says_so(cfg, services, toolset, caplog):
    from homespeak.voice.devices.hub import Hub
    from homespeak.voice.turnlog.store import TurnLog
    hub = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))
    first, second, third = FakeLink(), FakeLink(), FakeLink()
    await hub.satellite_connected("voice-left", first, "10.0.0.5")
    with caplog.at_level(logging.INFO, logger="homespeak.voice"):
        await hub.satellite_connected("voice-left", second, "10.0.0.5")
    assert first.closed and first.close_code == protocol.CLOSE_TAKEN_OVER
    assert hub.links.status("voice-left") == {}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="homespeak.voice"):
        sat = await hub.satellite_connected("voice-left", third, "10.0.0.9")
    assert second.closed and sat.remote == "10.0.0.9" and hub.satellites["voice-left"] is sat
    warn = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warn and "10.0.0.9" in warn[0] and "10.0.0.5" in warn[0] and "one token" in warn[0]
    assert hub.links.status("voice-left")["takeovers"] == 1


async def test_too_many_reconnects_get_429_and_the_status_says_so(running):  # noqa: F811
    r = await running()
    r.srv.hub.links.limit = 2
    url = f"ws://127.0.0.1:{r.plain}/v1/device?name=voice-left"
    auth = {"Authorization": "Bearer tok"}
    async with aiohttp.ClientSession() as http:
        async with http.ws_connect(url, headers=auth) as a:
            await _hello(a)
            async with http.ws_connect(url, headers=auth) as b:
                await _hello(b)
                m = await asyncio.wait_for(a.receive(), 5)     # the second took the first's place
                assert m.type == aiohttp.WSMsgType.CLOSE and m.data == protocol.CLOSE_TAKEN_OVER
                with pytest.raises(aiohttp.WSServerHandshakeError) as e:
                    await http.ws_connect(url, headers=auth)
                assert e.value.status == 429
                with pytest.raises(aiohttp.WSServerHandshakeError) as e:   # a bad token isn't counted or helped
                    await http.ws_connect(url, headers={"Authorization": "Bearer nope"})
                assert e.value.status == 401
                links = r.srv.status()["devices"]["voice-left"]["links"]
                assert links["held_back"] == 1 and "takeovers" not in links    # same address: a reconnect


def test_core_passes_the_link_status_to_the_devices_page():
    row = {"id": "aabbcc", "voice": {"enabled": True, "id": "voice-left"}, "display": {"enabled": False}}
    st = {"devices": {"voice-left": {"connected": True, "links": {"takeovers": 2, "last_from": "10.0.0.9"}}}}
    assert Core._enrich_device(row, st, None)["voice"]["links"] == {"takeovers": 2, "last_from": "10.0.0.9"}
    assert Core._enrich_device(row, {"devices": {"voice-left": {"links": "junk"}}}, None)["voice"]["links"] == {}
    off = {**row, "voice": {"enabled": False}}
    assert Core._enrich_device(off, st, None)["voice"]["links"] == {}


async def test_two_links_at_once_never_leave_one_open_and_unlisted(cfg, services, toolset):
    from homespeak.voice.devices.hub import Hub
    from homespeak.voice.turnlog.store import TurnLog
    hub = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))

    class SlowLink(FakeLink):
        async def close(self, *, code=1000, message=b""):
            await asyncio.sleep(0.05)
            await super().close(code=code, message=message)
    first, second, third = SlowLink(), FakeLink(), FakeLink()
    await hub.satellite_connected("voice-left", first, "10.0.0.5")
    b, c = await asyncio.gather(hub.satellite_connected("voice-left", second, "10.0.0.6"),
                                hub.satellite_connected("voice-left", third, "10.0.0.7"))
    assert hub.satellites["voice-left"] is c and first.closed and second.closed and not third.closed
    assert hub.links.status("voice-left")["takeovers"] == 2
