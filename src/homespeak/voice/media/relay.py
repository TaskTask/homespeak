# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The music stream, passed on under Homespeak's own origin: `GET /media/<id>` on the voice server.

Music Assistant's stream server (plain http, a session id in the URL) is reached only by the server; a device gets
`http://<the host its link came in on>:<plain port>/media/<id>` (or https on a TLS-only server) and fetches only
from there (protocol 1.9, the same rule as sound downloads). The id is random and one per play: it stops working
when the device is told to play something else, to stop, or when its link goes. It is bound to the address the
device's link came from: a fetch from any other address is refused (404) before it can touch the device's stream,
so an id seen on the LAN (plain http) is worth nothing elsewhere. One fetch at a time per device: a second GET of
the same id from the device (it reconnected) closes the first. Bytes are passed on as they come (no decoding,
no ffmpeg); the device's reading pace holds the upstream back (aiohttp's write waits for the socket to drain).
"""
from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable

from aiohttp import ClientSession, ClientTimeout, web

log = logging.getLogger(__name__)

CHUNK = 16 * 1024
# A source: a callable that opens the upstream and yields its bytes. The default opens an http URL.
Source = Callable[[], AsyncIterator[bytes]]


@dataclass
class Stream:
    id: str
    device: str
    source: Source
    content_type: str
    remote: str = ""                           # the device link's address; a fetch from another one is refused
    task: asyncio.Task | None = None          # the fetch being served now
    served: int = 0                            # bytes passed on, all fetches
    until: float = 0.0                         # replaced by a new play: the fetch goes on to this loop time
    done: asyncio.Event = field(default_factory=asyncio.Event)


def url_source(url: str, session: Callable[[], ClientSession]) -> Source:
    """Bytes from an http(s) URL (Music Assistant's stream server), as they come."""
    async def gen() -> AsyncIterator[bytes]:
        async with session().get(url, timeout=ClientTimeout(total=None, sock_connect=10, sock_read=60)) as r:
            if r.status != 200:
                raise UpstreamError(f"upstream answered {r.status}")
            async for chunk in r.content.iter_chunked(CHUNK):
                yield chunk
    return gen


class UpstreamError(Exception):
    pass


class MediaRelay:
    def __init__(self, session: Callable[[], ClientSession] | None = None):
        self._session_factory = session
        self._session: ClientSession | None = None
        self.streams: dict[str, Stream] = {}       # id -> stream
        self.by_device: dict[str, str] = {}        # device -> its one stream id
        self.on_end: Callable[[str, str], Any] | None = None   # (device, why): the upstream ended or failed

    def session(self) -> ClientSession:
        if self._session_factory is not None:
            return self._session_factory()
        if self._session is None or self._session.closed:
            self._session = ClientSession()
        return self._session

    def open(self, device: str, source: Source | str, content_type: str, remote: str = "",
             linger: float = 0.0) -> str:
        """A new stream for `device` (its old one stops); its id, for the URL. `remote`: the address its link came
        from (only that address may fetch it; empty: any, for tests and a link whose address isn't known).
        `linger`: a skip; the old fetch goes on this long (the device's player stops it itself on the new URL;
        cut under it, the old track has finished and ESPHome's player skips past the new one)."""
        self.cancel(device, linger)
        sid = secrets.token_urlsafe(18)
        src = url_source(source, self.session) if isinstance(source, str) else source
        self.streams[sid] = Stream(sid, device, src, content_type, remote)
        self.by_device[device] = sid
        return sid

    def cancel(self, device: str, linger: float = 0.0) -> bool:
        """Stop the device's stream (stop, a new play, the link went), at once or after `linger` s (its id stops
        working at once all the same). True if there was one."""
        sid = self.by_device.pop(device, None)
        if sid is None:
            return False
        s = self.streams.pop(sid, None)
        if s is not None:
            s.done.set()
            task = s.task
            if task is not None and not task.done():
                if linger > 0:
                    loop = asyncio.get_running_loop()
                    s.until = loop.time() + linger
                    loop.call_later(linger, task.cancel)
                else:
                    task.cancel()
        return True

    def current(self, device: str) -> str | None:
        return self.by_device.get(device)

    async def close(self) -> None:
        for d in list(self.by_device):
            self.cancel(d)
        if self._session is not None:
            await self._session.close()

    async def handle(self, req: web.Request) -> web.StreamResponse:
        sid = req.match_info.get("mid", "")
        s = self.streams.get(sid)
        if s is None or (s.remote and (req.remote or "") != s.remote):
            if s is not None:
                log.warning("media %s: a fetch from %s, not the device's %s; refused", s.device, req.remote, s.remote)
            raise web.HTTPNotFound()
        if s.task is not None and not s.task.done():
            s.task.cancel()                 # the device came back for it: the newest fetch wins
            try:
                await s.task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if self.streams.get(sid) is not s:  # stopped meanwhile
            raise web.HTTPNotFound()
        me = asyncio.current_task()
        s.task = me
        agen = s.source()
        try:
            first = await agen.__anext__()     # the upstream answers before the device gets a 200
        except StopAsyncIteration:
            first = b""
        except asyncio.CancelledError:
            if s.task is me:
                s.task = None
            raise
        except Exception as e:  # noqa: BLE001
            if s.task is me:
                s.task = None
            log.warning("media %s: the upstream didn't answer: %s", s.device, e)
            await agen.aclose()
            raise web.HTTPBadGateway() from None
        resp = web.StreamResponse(headers={"Content-Type": s.content_type, "Cache-Control": "no-store"})
        resp.enable_chunked_encoding()
        why = "ended"
        try:
            await resp.prepare(req)
            if first:
                await resp.write(first)
                s.served += len(first)
            async for chunk in agen:
                if self.streams.get(sid) is not s and asyncio.get_running_loop().time() >= s.until:
                    why = "stopped"
                    break
                await resp.write(chunk)       # waits while the device's socket is full: back-pressure upstream
                s.served += len(chunk)
            else:
                await resp.write_eof()
        except asyncio.CancelledError:
            why = "stopped"
            if s.task is me and self.streams.get(sid) is s:
                why = "cancelled"
            raise
        except (ConnectionResetError, ConnectionError):
            why = "device went"
        except UpstreamError as e:
            why = f"upstream: {e}"
            log.warning("media %s: %s", s.device, e)
        except Exception as e:  # noqa: BLE001 - an upstream that fails mid-stream ends the stream, not the server
            why = f"upstream: {type(e).__name__}"
            log.warning("media %s: the stream failed: %s", s.device, e)
        finally:
            await agen.aclose()
            if s.task is me:
                s.task = None
            if why.startswith("upstream") or why == "ended":
                if self.on_end is not None and self.streams.get(sid) is s:
                    r = self.on_end(s.device, why)
                    if asyncio.iscoroutine(r):
                        await r
        return resp
