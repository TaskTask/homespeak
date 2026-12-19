# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Device tokens: each satellite and screen has its own random token; the server holds only SHA-256 hashes.

DEVICE_TOKENS="voice-right=<sha256 hex>,nightstand-right=<sha256 hex>"
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from typing import Any


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def parse_tokens(spec: str) -> dict[str, str]:
    out = {}
    for part in (spec or "").split(","):
        part = part.strip()
        if "=" in part:
            name, h = part.split("=", 1)
            out[name.strip()] = h.strip().lower()
    return out


class DeviceAuth:
    """`DEVICE_TOKENS` (one token per name, from the environment) and, beside it, the tokens handed out by pairing
    (voice/pairing.py), which may use the voice and screen names they were paired for."""

    def __init__(self, hashes: dict[str, str] | None = None, allow_open: bool = False, store: Any = None):
        self.hashes = hashes if hashes is not None else parse_tokens(os.environ.get("DEVICE_TOKENS", ""))
        self.allow_open = allow_open
        self.store = store                # pairing.TokenStore, or None

    def identify(self, name: str, authorization: str | None, ip: str = "") -> str | None:
        """Which token lets `name` in: `env:<name>`, `paired:<id>`, `open` (allow_open with no tokens at all), or
        None (refused)."""
        if self.allow_open and not self.hashes and not self.store:
            return "open"
        if not authorization or not authorization.startswith("Bearer "):
            return None
        token = authorization[7:].strip()
        want = self.hashes.get(name)
        if want and hmac.compare_digest(hash_token(token), want):
            return f"env:{name}"
        if self.store is not None and token:
            rec = self.store.match(name, token)
            if rec is not None:
                self.store.touch(rec, ip)
                return f"paired:{rec.id}"
        return None

    def check(self, name: str, authorization: str | None) -> bool:
        return self.identify(name, authorization) is not None


def new_token() -> str:
    return secrets.token_urlsafe(24)
