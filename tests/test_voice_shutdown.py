# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The voice server stops at once with devices linked: the supervisor kills it after 10 s (Komodo restart, Dec 24
2026: "voice didn't stop; killing it")."""
from __future__ import annotations

import asyncio
import time

import aiohttp

from test_tls_versioning import _hello, running  # noqa: F401  (the fixture)


async def test_a_linked_device_doesnt_hold_the_shutdown(running):  # noqa: F811
    r = await running()
    async with aiohttp.ClientSession() as http:
        ws = await http.ws_connect(f"ws://127.0.0.1:{r.plain}/v1/device?name=voice-left",
                                   headers={"Authorization": "Bearer tok"})
        await _hello(ws)
        t0 = time.monotonic()
        await asyncio.wait_for(r.runner.cleanup(), 30)
        took = time.monotonic() - t0
        assert took < 3, f"shutdown took {took:.1f} s"
        m = await asyncio.wait_for(ws.receive(), 2)
        assert m.type == aiohttp.WSMsgType.CLOSE and m.data == 1001         # going away
        await ws.close()


async def test_the_whole_shutdown_fits_in_the_supervisors_10_s(running, monkeypatch):  # noqa: F811
    # mDNS and Music Assistant both hang, a device is linked: each step is bounded
    from types import SimpleNamespace

    import homespeak.voice.app as app
    monkeypatch.setattr(app, "SHUTDOWN_STEP_S", 0.3)
    r = await running()

    async def hang():
        await asyncio.sleep(3600)
    stand_in = SimpleNamespace(mdns=SimpleNamespace(stop=hang), close_links=r.srv.close_links,
                               services=SimpleNamespace(media=SimpleNamespace(close=hang)))
    async with aiohttp.ClientSession() as http:
        ws = await http.ws_connect(f"ws://127.0.0.1:{r.plain}/v1/device?name=voice-left",
                                   headers={"Authorization": "Bearer tok"})
        await _hello(ws)
        t0 = time.monotonic()
        async def boom():
            raise RuntimeError("the control server's cleanup failed")
        await asyncio.wait_for(app.shutdown(stand_in, r.runner, SimpleNamespace(cleanup=boom)), 9)
        assert time.monotonic() - t0 < 2
        m = await asyncio.wait_for(ws.receive(), 2)          # the voice server still closed its links
        assert m.type == aiohttp.WSMsgType.CLOSE and m.data == 1001
        await ws.close()
