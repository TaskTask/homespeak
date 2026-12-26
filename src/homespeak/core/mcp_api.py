# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Settings > MCP servers (#84, D113): the remote MCP servers agents may call. Under /api/settings/, so the
signed-in page or a whole-API token (D137), never a scoped token.

    GET    /api/settings/mcp               every server in voice.yaml (`mcp: servers:`): its URL, name, the tools
                                           each agent may use, its writes, and whether its token is set; never
                                           the token. Also the agents there are.
    POST   /api/settings/mcp/tools         {url, key?, token?}: the tools a server lists (name, read-only or not,
                                           its description), to pick from. The token typed, else the saved one.
    PUT    /api/settings/mcp/{key}         {url, say?, agents: {agent: [tool]}, writes?: [tool], timeout_s?,
                                           token?}: add or change a server. An empty token leaves the saved one.
    DELETE /api/settings/mcp/{key}         remove it, and its token

The token goes in the secrets store as MCP_TOKEN_<KEY>, bound to the URL it was entered for (a voice.yaml whose URL
changed, by an edit or a restore from history, never gets it sent elsewhere); the voice engine reads it at each call,
so nothing restarts: the engine reloads between turns."""
from __future__ import annotations

import logging
from typing import Any

from aiohttp import web

from ..voice.mcp.client import McpClient, McpError
from ..voice.mcp.settings import (McpConfigError, bound_token, check_url, pack_token, parse_mcp, parse_server,
                                  token_name)
from ..voice.mcp.tools import is_write
from .store import StoreError

log = logging.getLogger(__name__)


class McpAPI:
    def __init__(self, core: Any):
        self.core = core

    def _servers(self) -> dict[str, Any]:
        _, doc = self.core.store._voice_yaml()
        try:
            return parse_mcp(doc.get("mcp"))
        except McpConfigError as e:
            raise StoreError(str(e)) from None

    def _agents(self) -> list[str]:
        return self.core.store.agent_names() or ["default"]

    def _token_set(self, key: str) -> bool:
        return bool(self.core.secrets.get(token_name(key)))

    def _token_for(self, key: str, url: str) -> str:
        """The saved token, only when it was entered for this exact URL."""
        return bound_token(self.core.secrets.get(token_name(key)), url)

    async def list(self, req: web.Request) -> web.Response:
        out = [{"key": s.key, "url": s.url, "say": s.say, "agents": {a: list(t) for a, t in s.agents.items()},
                "writes": sorted(s.writes), "timeout_s": s.timeout_s, "token": self._token_set(s.key)}
               for s in self._servers().values()]
        return web.json_response({"servers": out, "agents": self._agents()}, headers={"Cache-Control": "no-store"})

    async def tools(self, req: web.Request) -> web.Response:
        from .web import _json_object
        body = await _json_object(req)
        try:
            url = check_url(body.get("url"))
        except McpConfigError as e:
            raise StoreError(str(e)) from None
        token = str(body.get("token") or "").strip()
        key = str(body.get("key") or "").strip().lower()
        if not token and key:
            token = self._token_for(key, url)      # the saved token goes only to the URL it was entered for
        try:
            listed = await McpClient(url, lambda: token, 10.0, label="the server").list_tools()
        except McpError as e:
            log.info("mcp: listing tools for %s failed: %s", req["user"], e)
            return web.json_response({"ok": False, "error": str(e)}, status=422)
        tools = [{"name": str(t.get("name") or ""), "read_only": not is_write(t),
                  "description": " ".join(str(t.get("description") or "").split())[:200]}
                 for t in listed if t.get("name")]
        return web.json_response({"ok": True, "tools": tools})

    async def save(self, req: web.Request) -> web.Response:
        from .web import _json_object
        key = req.match_info["key"].strip().lower()
        body = await _json_object(req)
        token = str(body.pop("token", "") or "").strip()
        entry = {k: body[k] for k in ("url", "say", "agents", "writes", "timeout_s") if body.get(k) not in (None, "")}
        try:
            server = parse_server(key, entry)
        except McpConfigError as e:
            raise StoreError(str(e)) from None
        agents = set(self._agents())
        unknown = sorted(set(server.agents) - agents)
        if unknown:
            raise StoreError(f"no agent named {', '.join(unknown)}")
        servers = self._servers()
        if not token and self._token_set(key) and not self._token_for(key, server.url):
            raise StoreError("the URL changed: paste the token again (a saved token goes only where it was set)")
        servers[key] = server
        entry_ = self._write(servers, req["user"], f"MCP server {key}")
        if token:
            self.core.secrets.set(token_name(key), pack_token(server.url, token))
            log.info("secret %s set by %s", token_name(key), req["user"])
        out: dict[str, Any] = {"ok": True, "saved": entry_}
        if not entry_.get("unchanged") or token:
            out["reloaded"] = await self.core.reload_voice()
        return web.json_response(out)

    async def remove(self, req: web.Request) -> web.Response:
        key = req.match_info["key"].strip().lower()
        servers = self._servers()
        if key not in servers:
            raise web.HTTPNotFound(text="no such MCP server")
        del servers[key]
        entry = self._write(servers, req["user"], f"MCP server {key} removed")
        self.core.secrets.set(token_name(key), "")
        log.info("mcp: %s removed server %s and its token", req["user"], key)
        return web.json_response({"ok": True, "saved": entry, "reloaded": await self.core.reload_voice()})

    def _write(self, servers: dict[str, Any], who: str, what: str) -> dict[str, Any]:
        from ..voice.config import VOICE_FILE
        text, doc = self.core.store._voice_yaml()
        value = {"servers": {k: s.as_yaml() for k, s in servers.items()}} if servers else None
        return self.core.store.commit({str(VOICE_FILE): self.core.store._set_top(text, "mcp", value)}, who, what)

    def routes(self, r: web.UrlDispatcher) -> None:
        r.add_get("/api/settings/mcp", self.list)
        r.add_post("/api/settings/mcp/tools", self.tools)
        r.add_put("/api/settings/mcp/{key}", self.save)
        r.add_delete("/api/settings/mcp/{key}", self.remove)
