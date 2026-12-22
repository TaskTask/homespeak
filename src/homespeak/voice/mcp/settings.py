# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""`mcp:` in voice.yaml (#84, D113): the remote MCP servers agents may call, and which of their tools each agent
may use. Config only: a server's token is `MCP_TOKEN_<SERVER>` in the secrets store (set write-only on the web
page), read by the voice engine at each call, never put in an environment, the config directory, a log or the model.

    mcp:
      servers:
        recipes:                          # a-z, 0-9 and _; at most 24 characters
          url: https://mcp.example.com/mcp      # streamable HTTP only (https; http only for localhost)
          say: the recipe box             # optional: how the assistant names it
          agents:                         # per agent: the server's tools it may use; no agent listed, no tools
            default: [search_recipes, get_recipe]
          writes: [add_to_list]           # tools that change something: allowed only when named here, each needs a
                                          # spoken yes; a tool the server doesn't mark read-only counts as one
          timeout_s: 8                    # optional, 2 to 30

The token is kept bound to the URL it was entered for (pack_token): sent only when the configured URL is that one.

Only known people use them: a voice the house recognises, or a signed-in person on the web page, who is in
people.yaml and not a guest (tools.py). stdio servers and the old SSE-only transport are not supported."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

KEY = re.compile(r"^[a-z0-9_]{1,24}$")
TOOL = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
TOKEN_PREFIX = "MCP_TOKEN_"
TOKEN_NAME = re.compile(r"^MCP_TOKEN_[A-Z0-9_]{1,24}$")
TIMEOUT_S = 8.0
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


class McpConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Server:
    key: str
    url: str
    say: str
    agents: dict[str, tuple[str, ...]] = field(default_factory=dict)
    writes: frozenset[str] = frozenset()
    timeout_s: float = TIMEOUT_S

    @property
    def token_name(self) -> str:
        return token_name(self.key)

    @property
    def host(self) -> str:
        """For logs and the page: the host only, never a path or query that could hold a secret."""
        return urlsplit(self.url).hostname or ""

    def tools_for(self, agent: str) -> tuple[str, ...]:
        return self.agents.get(agent, ())

    def as_yaml(self) -> dict[str, Any]:
        out: dict[str, Any] = {"url": self.url}
        if self.say != self.key.replace("_", " "):
            out["say"] = self.say
        out["agents"] = {a: list(t) for a, t in self.agents.items()}
        if self.writes:
            out["writes"] = sorted(self.writes)
        if self.timeout_s != TIMEOUT_S:
            out["timeout_s"] = self.timeout_s
        return out


def token_name(key: str) -> str:
    return TOKEN_PREFIX + key.upper()


def is_token_name(name: str) -> bool:
    return bool(TOKEN_NAME.match(name))


def pack_token(url: str, token: str) -> str:
    """What the secrets store keeps for a server: the token bound to the URL it was entered for, so a voice.yaml
    whose URL changed (an edit, a restore from history) can never send it somewhere else."""
    return json.dumps({"url": url, "token": token})


def bound_token(stored: str, url: str) -> str:
    """The token kept for `url`, or "" when none was entered for that exact URL (a bare value counts as none)."""
    try:
        d = json.loads(stored or "")
    except ValueError:
        return ""
    if not isinstance(d, dict) or d.get("url") != url:
        return ""
    return str(d.get("token") or "")


def check_url(url: str, where: str = "url") -> str:
    url = str(url or "").strip()
    parts = urlsplit(url)
    if parts.scheme == "http" and parts.hostname in LOCAL_HOSTS:
        pass
    elif parts.scheme != "https":
        raise McpConfigError(f"{where} must be https (streamable HTTP; http only for localhost)")
    if not parts.hostname:
        raise McpConfigError(f"{where} needs a host")
    if parts.username or parts.password:
        raise McpConfigError(f"{where} can't hold a login: the token goes in the secrets store")
    if parts.fragment:
        raise McpConfigError(f"{where} can't have a #fragment")
    if parts.path.rstrip("/").endswith("/sse"):
        raise McpConfigError(f"{where}: the old SSE-only transport isn't supported; use the server's streamable "
                             "HTTP endpoint (often /mcp)")
    return url


def _names(v: Any, where: str) -> tuple[str, ...]:
    if v is None:
        return ()
    if isinstance(v, str):
        v = [x for x in re.split(r"[,\s]+", v) if x]
    if not isinstance(v, list):
        raise McpConfigError(f"{where} must be a list of tool names")
    out = []
    for x in v:
        x = str(x).strip()
        if not TOOL.match(x):
            raise McpConfigError(f"{where}: {x!r} is not a tool name")
        if x not in out:
            out.append(x)
    return tuple(out)


def parse_server(key: str, d: Any) -> Server:
    key = str(key).strip().lower()
    if not KEY.match(key):
        raise McpConfigError(f"mcp: servers: {key!r}: names are a-z, 0-9 and _, at most 24 characters")
    if not isinstance(d, dict):
        raise McpConfigError(f"mcp: servers: {key}: needs a url")
    bad = set(d) - {"url", "say", "agents", "writes", "timeout_s"}
    if bad:
        raise McpConfigError(f"mcp: servers: {key}: unknown keys {sorted(bad)} (url, say, agents, writes, "
                             "timeout_s; the token goes in the secrets store)")
    url = check_url(d.get("url"), f"mcp: servers: {key}: url")
    agents_raw = d.get("agents") or {}
    if not isinstance(agents_raw, dict):
        raise McpConfigError(f"mcp: servers: {key}: agents must map each agent to its tools")
    agents = {str(a).strip(): _names(t, f"mcp: servers: {key}: agents: {a}") for a, t in agents_raw.items()}
    agents = {a: t for a, t in agents.items() if a and t}
    writes = frozenset(_names(d.get("writes"), f"mcp: servers: {key}: writes"))
    try:
        timeout = float(d.get("timeout_s") or TIMEOUT_S)
    except (TypeError, ValueError):
        raise McpConfigError(f"mcp: servers: {key}: timeout_s must be a number of seconds") from None
    if not 2 <= timeout <= 30:
        raise McpConfigError(f"mcp: servers: {key}: timeout_s must be from 2 to 30")
    say = " ".join(str(d.get("say") or key.replace("_", " ")).split())[:60]
    return Server(key=key, url=url, say=say, agents=agents, writes=writes, timeout_s=timeout)


def parse_mcp(d: Any) -> dict[str, Server]:
    """`mcp:` from voice.yaml: {server key: Server}. Empty when there is none."""
    d = d or {}
    if not isinstance(d, dict):
        raise McpConfigError("mcp: must be a mapping (servers:)")
    bad = set(d) - {"servers"}
    if bad:
        raise McpConfigError(f"mcp: unknown keys {sorted(bad)} (servers)")
    raw = d.get("servers") or {}
    if not isinstance(raw, dict):
        raise McpConfigError("mcp: servers: must be a mapping of name to server")
    out: dict[str, Server] = {}
    for k, v in raw.items():
        s = parse_server(k, v)
        if s.key in out:
            raise McpConfigError(f"mcp: servers: {s.key} is listed twice")
        out[s.key] = s
    return out
