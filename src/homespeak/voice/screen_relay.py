# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Protocol 2 frames between a screen's link (`/v1/screen`, owned by this process) and the screens process.

The screen sends binary protocol 2 frames on the same WebSocket as its JSON voice messages (one link for voice
and screens, decision D31). This process keeps the text and passes the binary frames, unread, to the screens
process's control API (`ws://127.0.0.1:<screens port>/p2?name=<screen>`, the shared control token), and its
answers back to the screen. The relay opens on the screen's first binary frame and closes with the screen's link.

The screen says `hello` only when its own link comes up, so the relay keeps the last one and sends it again each
time it reconnects: a restarted screens process picks the screen up without the screen noticing. The same goes for
the screen's last `cacheState` (its SD card), which it sends right after the hello, before the relay is up, and
otherwise only when its card or plan changes: without it the screens process never learns the card is there
(the spare, 2026-12-20). While the
screens process is down, frames from the screen are dropped and voice goes on as before (the isolation rule);
the screen's 60 s fallback to 1.0 is for its own link, not this one.
"""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable

import aiohttp

from .control import read_token

log = logging.getLogger("homespeak.voice")

HELLO = 32
CACHE_STATE = 41
BACKOFF_S = (0.5, 1.0, 2.0, 5.0, 10.0)
REFUSED_S = 60.0  # the screens process said no (no such screen, wrong token): ask again only now and then


def screens_url(name: str) -> str:
    port = int(os.environ.get("HOMESPEAK_SCREENS_PORT") or 8791)
    return f"ws://127.0.0.1:{port}/p2?name={name}"


async def show_picture(screen: str, jpeg: bytes, caption: str, timeout_s: int) -> bool:
    """A picture (a route map, #30) as a pop-up on `screen`, through the screens process's control API: it shows
    for timeout_s or until tapped, then the screen goes back to its page. False (logged) if it couldn't."""
    port = int(os.environ.get("HOMESPEAK_SCREENS_PORT") or 8791)
    url = f"http://127.0.0.1:{port}/picture"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.post(url, data=jpeg, params={"name": screen, "caption": caption,
                                                            "timeout": str(timeout_s)},
                                    headers={"Authorization": f"Bearer {read_token()}",
                                             "Content-Type": "image/jpeg"}) as r:
                if r.status != 200:
                    log.warning("picture for %s: %s %s", screen, r.status, (await r.text())[:200])
                    return False
                return True
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        log.warning("picture for %s: %s", screen, type(e).__name__)
        return False


def _kind_is(data: bytes, kind: int) -> bool:
    """A CBOR array whose first item is the uint `kind` (24 to 255: two bytes, 0x18 and the value)."""
    return len(data) >= 3 and 0x80 <= data[0] <= 0x97 and data[1] == 0x18 and data[2] == kind


def is_hello(data: bytes) -> bool:
    """`[32, ...]`: a CBOR array whose first item is the uint 32 (two bytes: 0x18 0x20)."""
    return _kind_is(data, HELLO)


class ScreenRelay:
    def __init__(self, name: str, to_screen: Callable[[bytes], Awaitable[None]],
                 url: str | None = None, token: Callable[[], str] = read_token):
        self.name = name
        self.to_screen = to_screen
        self.url = url or screens_url(name)
        self.token = token
        self.hello: bytes | None = None
        self.card_state: bytes | None = None   # the screen's last cacheState, sent again after the hello
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.connected = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._closed = False

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name=f"screen-relay-{self.name}")

    async def from_screen(self, data: bytes) -> None:
        if is_hello(data):
            self.hello = bytes(data)
            self.card_state = None   # a new link: the screen sends its card state next
        elif _kind_is(data, CACHE_STATE):
            self.card_state = bytes(data)
        self.start()
        ws = self.ws
        if ws is None or ws.closed:
            return  # dropped; a hello is replayed on connect
        try:
            await ws.send_bytes(data)
        except (ConnectionError, RuntimeError) as e:
            log.info("screen %s: relay send failed: %s", self.name, e)

    async def close(self) -> None:
        self._closed = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - closing anyway
                pass

    async def _run(self) -> None:
        tries = 0
        async with aiohttp.ClientSession() as session:
            while not self._closed:
                refused = False
                try:
                    async with session.ws_connect(self.url, headers={"Authorization": f"Bearer {self.token()}"},
                                                  heartbeat=30, max_msg_size=1 << 20) as ws:
                        self.ws = ws
                        tries = 0
                        if self.hello is not None:
                            await ws.send_bytes(self.hello)
                            if self.card_state is not None:
                                await ws.send_bytes(self.card_state)
                        self.connected.set()
                        log.info("screen %s: protocol 2 relay up", self.name)
                        async for m in ws:
                            if m.type == aiohttp.WSMsgType.BINARY:
                                try:
                                    await self.to_screen(m.data)
                                except (ConnectionError, RuntimeError) as e:
                                    log.info("screen %s: send to the screen failed: %s", self.name, e)
                            elif m.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                                break
                except asyncio.CancelledError:
                    raise
                except aiohttp.WSServerHandshakeError as e:
                    if tries == 0:
                        log.info("screen %s: the screens process refused protocol 2 (%s)", self.name, e.status)
                    refused = True
                except (aiohttp.ClientError, OSError) as e:
                    if tries == 0:
                        log.info("screen %s: screens process not reachable for protocol 2: %s", self.name, e)
                finally:
                    self.ws = None
                    self.connected.clear()
                if self._closed:
                    return
                await asyncio.sleep(REFUSED_S if refused else BACKOFF_S[min(tries, len(BACKOFF_S) - 1)])
                tries += 1
