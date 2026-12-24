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
        assert m.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED) and ws.close_code == 1001   # going away
        await ws.close()
