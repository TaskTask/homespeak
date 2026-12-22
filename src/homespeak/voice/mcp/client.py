# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A small client for remote MCP servers over streamable HTTP (#84). Only what an agent turn needs: list the tools,
call one. No stdio, and no fallback to the old HTTP+SSE transport.

It speaks both eras of the transport. Modern (2026-07-28): every request is stateless and carries its protocol
version in `_meta` and the MCP-Protocol-Version header. Legacy (2025-03-26 to 2025-11-25): an `initialize`
handshake first, and the Mcp-Session-Id the server gives. A modern request answered with a 4xx that isn't a modern
JSON-RPC error means a legacy server (the spec's fallback); the era is then kept for that server.

The token is sent as `Authorization: Bearer` to the configured URL only: redirects are not followed. It is never
logged or put in an error, and neither is the URL's path or query (only its host)."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable

import aiohttp

log = logging.getLogger(__name__)

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26")
UNSUPPORTED_VERSION = -32022
MAX_BODY = 1 << 20                 # 1 MiB: a bigger answer is refused, not read
MAX_EVENTS = 1000                  # SSE events in one answer
CLIENT_INFO = {"name": "homespeak", "version": "1"}


class McpError(Exception):
    """A server that didn't answer, or answered with an error. The message is safe for logs and the model: no
    token, no URL path."""


class McpClient:
    def __init__(self, url: str, token: Callable[[], str], timeout_s: float = 8.0,
                 session: aiohttp.ClientSession | None = None, label: str = "mcp"):
        self.url = url
        self._token = token
        self.timeout_s = timeout_s
        self._session = session
        self.label = label
        self.era: str | None = None          # "modern" or "legacy", once known
        self.version = MODERN
        self.session_id: str | None = None   # legacy only
        self._next = 0
        self._ready = False                  # legacy: the handshake is done
        self._lock = asyncio.Lock()          # the first request finds the era
        self._init_lock = asyncio.Lock()     # one legacy handshake at a time

    # ------------------------------------------------------------------ public
    async def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(10):                  # pages; a server that never ends its list is cut off
            r = await self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools += [t for t in r.get("tools") or [] if isinstance(t, dict)]
            cursor = r.get("nextCursor")
            if not cursor:
                break
        return tools

    async def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return await self.request("tools/call", {"name": name, "arguments": args})

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if self.era is None:
            async with self._lock:
                if self.era is None:
                    return await self._first(method, params)
        if self.era == "legacy":
            return await self._legacy(method, params)
        status, body = await self._post(self._modern_msg(method, params), method, params)
        return self._result(status, body)

    # ------------------------------------------------------------------ eras
    async def _first(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """The first request: modern, and on a 4xx without a modern error, the legacy handshake (the spec's
        backward-compatibility rule)."""
        status, body = await self._post(self._modern_msg(method, params), method, params)
        err = (body or {}).get("error") if isinstance(body, dict) else None
        if status < 400 or (isinstance(err, dict) and err.get("code") == UNSUPPORTED_VERSION):
            if isinstance(err, dict) and err.get("code") == UNSUPPORTED_VERSION:
                supported = [str(v) for v in (err.get("data") or {}).get("supported") or []]
                if MODERN not in supported:
                    legacy = [v for v in LEGACY if v in supported]
                    if not legacy:
                        raise McpError(f"{self.label}: no protocol version in common")
                    self.era = "legacy"
                    return await self._legacy(method, params, version=legacy[0])
            self.era = "modern"
            return self._result(status, body)
        if status >= 500:
            raise McpError(f"{self.label} answered HTTP {status}")
        self.era = "legacy"
        return await self._legacy(method, params)

    async def _legacy(self, method: str, params: dict[str, Any], version: str | None = None) -> dict[str, Any]:
        if not self._ready:
            async with self._init_lock:
                if not self._ready:
                    await self._initialize(version or LEGACY[0])
        status, body = await self._post(self._msg(method, params), method, params)
        if status == 404 and self.session_id:
            # the server forgot the session (a restart): one new handshake, then the request again
            async with self._init_lock:
                await self._initialize(self.version)
            status, body = await self._post(self._msg(method, params), method, params)
        return self._result(status, body)

    async def _initialize(self, version: str) -> None:
        self.version = version
        self.session_id = None
        self._ready = False
        status, body = await self._post(self._msg("initialize", {
            "protocolVersion": version, "capabilities": {}, "clientInfo": CLIENT_INFO}), "initialize", {},
            initialize=True)
        r = self._result(status, body)
        got = str(r.get("protocolVersion") or version)
        if got not in LEGACY:
            raise McpError(f"{self.label} wants protocol {got[:20]!r}, which this version doesn't speak")
        self.version = got
        await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, "notifications/initialized", {})
        self._ready = True

    # ------------------------------------------------------------------ messages
    def _msg(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next += 1
        return {"jsonrpc": "2.0", "id": self._next, "method": method, "params": params}

    def _modern_msg(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        meta = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
                "io.modelcontextprotocol/clientCapabilities": {}}
        return self._msg(method, {**params, "_meta": meta})

    def _result(self, status: int, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise McpError(f"{self.label} answered HTTP {status} without a JSON-RPC answer")
        if body.get("error") is not None:
            # only the code: the server's own message could hold anything (a token echoed back), and this goes to
            # logs, the page and the model
            err = body["error"] if isinstance(body["error"], dict) else {}
            code = err.get("code") if isinstance(err.get("code"), int) else "?"
            raise McpError(f"{self.label} refused it (error {code}, HTTP {status})")
        if status >= 400:
            raise McpError(f"{self.label} answered HTTP {status}")
        r = body.get("result")
        if not isinstance(r, dict):
            raise McpError(f"{self.label} sent an answer without a result")
        return r

    # ------------------------------------------------------------------ HTTP
    async def _post(self, msg: dict[str, Any], method: str, params: dict[str, Any],
                    initialize: bool = False) -> tuple[int, Any]:
        modern = "_meta" in (msg.get("params") or {})
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": MODERN if modern else self.version}
        if modern:
            headers["Mcp-Method"] = method
            if method == "tools/call":
                headers["Mcp-Name"] = str(params.get("name") or "")
        elif self.session_id and not initialize:
            headers["Mcp-Session-Id"] = self.session_id
        token = self._token() or ""
        if token:
            headers["Authorization"] = f"Bearer {token}"
        session = self._session or aiohttp.ClientSession()
        try:
            async with session.post(self.url, json=msg, headers=headers, allow_redirects=False,
                                    timeout=aiohttp.ClientTimeout(total=self.timeout_s)) as r:
                if initialize and r.headers.get("Mcp-Session-Id"):
                    sid = r.headers["Mcp-Session-Id"]
                    if not sid.isascii() or len(sid) > 256:
                        raise McpError(f"{self.label} gave a session id that isn't valid")
                    self.session_id = sid
                if 300 <= r.status < 400:
                    raise McpError(f"{self.label} redirected (HTTP {r.status}); redirects aren't followed")
                if "id" not in msg:              # a notification: 202, nothing to read
                    return r.status, None
                ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                events = _Events(msg["id"]) if ctype == "text/event-stream" else None
                raw, size = b"", 0
                async for chunk in r.content.iter_any():      # chunks as they come, until the end or the answer
                    size += len(chunk)
                    if size > MAX_BODY:
                        raise McpError(f"{self.label} sent more than {MAX_BODY // 1024} KiB")
                    if events is None:
                        raw += chunk
                    elif events.feed(chunk):
                        return r.status, events.answer      # a stream left open after its answer isn't waited on
                    elif events.count > MAX_EVENTS:
                        raise McpError(f"{self.label} sent more than {MAX_EVENTS} events")
                if events is not None:
                    events.feed(b"\n\n")                    # the last event, if it had no blank line after it
                    return r.status, events.answer
                try:
                    return r.status, json.loads(raw) if raw.strip() else None
                except ValueError:
                    return r.status, None
        except McpError:
            raise
        except asyncio.TimeoutError:
            raise McpError(f"{self.label} didn't answer in {self.timeout_s:g} s") from None
        except aiohttp.ClientError as e:
            raise McpError(f"{self.label} couldn't be reached ({type(e).__name__})") from None
        finally:
            if self._session is None:
                await session.close()


class _Events:
    """An SSE body read as it arrives, each byte once: the JSON-RPC answer to request `want`; other events
    (progress, the server's own notes) are dropped as they end."""

    def __init__(self, want: Any):
        self.want = want
        self.answer: Any = None
        self.count = 0
        self._line = b""
        self._data: list[bytes] = []

    def feed(self, chunk: bytes) -> bool:
        """True once the answer is in."""
        lines = (self._line + chunk).split(b"\n")
        self._line = lines.pop()                      # a line still arriving
        for line in lines:
            line = line.rstrip(b"\r")
            if line.startswith(b"data:"):
                self._data.append(line[5:].lstrip(b" "))
            elif not line and self._data:
                self.count += 1
                data, self._data = b"\n".join(self._data), []
                try:
                    m = json.loads(data)
                except ValueError:
                    continue
                if isinstance(m, dict) and m.get("id") == self.want and ("result" in m or "error" in m):
                    self.answer = m
                    return True
        return False
