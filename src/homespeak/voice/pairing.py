# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Pairing a device with no token (`/v1/pair`) and the store of the per-device tokens it hands out.

A device connects to `/v1/pair` over wss:// with no token and says `hello` with its hardware id, kind, firmware and
a suggested name. The hardware id (`hw`) is the device's permanent ID, from its hardware: it becomes the name of every
slot it pairs for (`/v1/device?name=<hw>`, `/v1/screen?name=<hw>`, `screens/<hw>.yaml`), and nobody types or changes
it. The server makes a pending request with a 6-digit code, which the device shows. Someone signed in to the web page
approves it (Devices page): the page picks or makes the logical device, gives it a friendly name and an area, sets
the voice and/or display slot to the hardware id, and the voice engine mints a token, keeps only its SHA-256 here, and sends the token down the still-open
pair link. The device then connects to `/v1/device` or `/v1/screen` with it, like any other device. Nothing is ever
approved without a person: requests expire (10 minutes), are limited per address, and are capped in number.

Tokens live in the data directory (`<data>/voice/device_tokens.json`, mode 600), never the config directory, and
nothing serves that file. The `DEVICE_TOKENS` environment tokens are separate and keep working as they always did.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

PAIR_TTL_S = 600.0               # a pending request lasts 10 minutes
HELLO_TIMEOUT_S = 10.0           # the device's hello must come this soon after connecting
RATE_WINDOW_S = 600.0            # new pair links per address, in this window ...
RATE_PER_IP = 5                  # ... at most this many
MAX_PENDING_PER_IP = 2
MAX_PENDING = 16
MAX_TRACKED_IPS = 1024           # addresses remembered for the rate limit
TOUCH_SAVE_S = 60.0              # last-used times reach the file at most once a minute per token
KINDS = ("voice", "display", "both")
# the hardware id becomes a slot name and a file name (screens/<hw>.yaml): the device-id rules (core/store.py)
HW_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MODEL_RE = re.compile(r"^([a-z0-9][a-z0-9_-]{0,31})?$")  # the pair hello's optional model
NAME_MAX = 40
FW_MAX = 64


class PairRefused(Exception):
    """A pair request that can't be taken (too many, bad hello). `code` is the WebSocket close code."""

    def __init__(self, reason: str, code: int = 4029):
        super().__init__(reason)
        self.reason = reason
        self.code = code


class SlotInUse(ValueError):
    """The voice or screen name is already another device's. `users` says whose (for the page)."""

    def __init__(self, reason: str, users: dict[str, Any]):
        super().__init__(reason)
        self.users = users


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _clean_text(s: Any, limit: int) -> str:
    """Printable text only, trimmed: a device's name and firmware end up on the page and in the log."""
    s = "".join(c for c in str(s or "") if c.isprintable())
    return " ".join(s.split())[:limit]


def parse_hello(msg: dict[str, Any]) -> dict[str, str]:
    """The fields of a pair `hello`, checked. Raises PairRefused (4003) on anything wrong."""
    hw = str(msg.get("hw") or "").strip()
    if not HW_RE.match(hw):
        raise PairRefused("hw must be 1 to 64 lowercase letters, digits, '_' or '-' (it is the device's ID)", 4003)
    kind = str(msg.get("kind") or "").strip().lower()
    if kind not in KINDS:
        raise PairRefused(f"kind must be one of {', '.join(KINDS)}", 4003)
    fw = _clean_text(msg.get("fw"), FW_MAX)
    name = _clean_text(msg.get("name"), NAME_MAX) or hw
    # 1.2, optional: the hardware model ("satellite1"), so the page can say what is asking. Anything else is dropped.
    model = str(msg.get("model") or "").strip().lower()
    if not MODEL_RE.match(model):
        model = ""
    return {"hw": hw, "kind": kind, "fw": fw, "name": name, "model": model}


# ---------------------------------------------------------------------------------------------------------- tokens
@dataclass
class TokenRecord:
    id: str
    hash: str
    device: str                   # the logical device (devices.yaml key)
    voice: str = ""               # the name it may use on /v1/device (its hw, for a device paired since D46)
    screen: str = ""              # the name it may use on /v1/screen (likewise)
    hw: str = ""
    kind: str = ""
    fw: str = ""
    created: float = 0.0
    created_by: str = ""
    last_used: float | None = None
    last_ip: str = ""

    def names(self) -> set[str]:
        return {n for n in (self.voice, self.screen) if n}

    def public(self) -> dict[str, Any]:
        """For the page: everything except the hash."""
        return {"id": self.id, "device": self.device, "voice": self.voice, "screen": self.screen, "hw": self.hw,
                "kind": self.kind, "fw": self.fw, "created": self.created, "created_by": self.created_by,
                "last_used": self.last_used, "last_ip": self.last_ip}


class TokenStore:
    """Per-device tokens, as SHA-256 hashes, in one JSON file (mode 600) in the data directory."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.clock = clock
        self.records: dict[str, TokenRecord] = {}
        self._saved_touch: dict[str, float] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError) as e:
            # Refuse to start with a broken file rather than silently drop every paired device's token.
            raise RuntimeError(f"{self.path}: can't read the device token store: {e}") from None
        fields = TokenRecord.__dataclass_fields__
        for r in data.get("tokens") or []:
            if isinstance(r, dict) and r.get("id") and re.fullmatch(r"[0-9a-f]{64}", str(r.get("hash") or "")):
                rec = TokenRecord(**{k: v for k, v in r.items() if k in fields})
                self.records[rec.id] = rec

    def _save(self) -> None:
        d = self.path.parent
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        body = json.dumps({"version": 1, "tokens": [vars(r) for r in self.records.values()]}, indent=1)
        tmp = d / f".{self.path.name}.{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(body)
        os.replace(tmp, self.path)

    def add(self, device: str, voice: str, screen: str, hw: str = "", kind: str = "", fw: str = "",
            by: str = "") -> tuple[str, TokenRecord]:
        """A new token for a device. Any earlier token for the same hardware is revoked (pairing again replaces it).
        Returns the token (only now, never again) and its record."""
        token = secrets.token_urlsafe(32)
        rec = TokenRecord(id=secrets.token_hex(6), hash=hash_token(token), device=device, voice=voice or "",
                          screen=screen or "", hw=hw, kind=kind, fw=fw, created=self.clock(), created_by=by)
        for old in [r for r in self.records.values() if hw and r.hw == hw]:
            del self.records[old.id]
        self.records[rec.id] = rec
        self._save()
        return token, rec

    def replaced_by_hw(self, hw: str) -> list[str]:
        """The ids `add()` would replace for this hardware (so their links can be closed)."""
        return [r.id for r in self.records.values() if hw and r.hw == hw]

    def match(self, name: str, token: str) -> TokenRecord | None:
        """The record whose token this is, if it may use `name`. Hashes compared in constant time."""
        got = hash_token(token)
        found = None
        for r in self.records.values():
            if hmac.compare_digest(got, r.hash) and name in r.names():
                found = r
        return found

    def touch(self, rec: TokenRecord, ip: str = "") -> None:
        rec.last_used = self.clock()
        rec.last_ip = ip or rec.last_ip
        if rec.last_used - self._saved_touch.get(rec.id, 0.0) >= TOUCH_SAVE_S:
            self._saved_touch[rec.id] = rec.last_used
            try:
                self._save()
            except OSError as e:  # last-used is a convenience: never refuse a device over it
                log.warning("device tokens: couldn't save last-used time: %s", e)

    def list(self, device: str | None = None) -> list[dict[str, Any]]:
        rows = [r.public() for r in self.records.values() if device is None or r.device == device]
        return sorted(rows, key=lambda r: (r["device"], -(r["created"] or 0)))

    def revoke(self, tid: str) -> TokenRecord | None:
        rec = self.records.pop(tid, None)
        if rec is not None:
            self._save()
        return rec

    def revoke_device(self, device: str) -> list[TokenRecord]:
        gone = [r for r in self.records.values() if r.device == device]
        for r in gone:
            del self.records[r.id]
        if gone:
            self._save()
        return gone

    def prune(self, voices: set[str], screens: set[str], devices: set[str] | None = None,
              voice_owners: dict[str, str] | None = None,
              screen_owners: dict[str, str] | None = None) -> list[TokenRecord]:
        """Revoke the tokens whose device was removed, so a device made later under the same name doesn't inherit
        them. `devices`: devices.yaml's devices (with voice and display on or off); `voice_owners` and
        `screen_owners`: each voice and screen name in use -> the device that has it. A token stays while the config
        uses one of its names, or while its device is there and hasn't given the token's slot to other hardware:
        turning a device's voice off keeps it (#221), while another board paired onto that voice slot revokes it.
        A token whose name moved to another device moves with it, so deleting that one revokes it. With no
        `devices` (a config not from devices.yaml), a token goes once none of its names is used."""
        vo, so = voice_owners or {}, screen_owners or {}
        changed = False
        for r in self.records.values():
            owner = (vo.get(r.voice) if r.voice else None) or (so.get(r.screen) if r.screen else None)
            if owner and owner != r.device:
                log.info("device token %s (%s) moves to device %s with its hardware", r.id, r.device, owner)
                r.device = owner
                changed = True

        def taken(r: TokenRecord) -> bool:
            """Its device gave a slot of the token's to another name (a replacement board)."""
            return ((bool(r.voice) and any(d == r.device and n != r.voice for n, d in vo.items() if n in voices))
                    or (bool(r.screen) and any(d == r.device and n != r.screen for n, d in so.items() if n in screens)))

        gone = [r for r in self.records.values()
                if not ((r.voice and r.voice in voices) or (r.screen and r.screen in screens)
                        or (devices is not None and r.device in devices and not taken(r)))]
        for r in gone:
            del self.records[r.id]
        if gone or changed:
            self._save()
        return gone

    def __bool__(self) -> bool:      # a store with no tokens is "no tokens" for allow_open
        return bool(self.records)


# ---------------------------------------------------------------------------------------------------------- requests
@dataclass
class PairRequest:
    id: str
    code: str
    hw: str
    kind: str
    fw: str
    name: str
    ip: str
    created: float
    expires: float
    model: str = ""
    result: asyncio.Future = field(repr=False, default=None)  # type: ignore[assignment]

    def public(self, now: float) -> dict[str, Any]:
        return {"id": self.id, "code": self.code, "hw": self.hw, "kind": self.kind, "fw": self.fw, "name": self.name,
                "model": self.model, "ip": self.ip, "created": self.created, "expires": self.expires,
                "expires_in": max(0, round(self.expires - now))}


@dataclass
class Approved:
    token: str
    record: TokenRecord


class Pairing:
    """Pending pair requests (in memory: a request lives only as long as its link) and the token store."""

    def __init__(self, store: TokenStore, clock: Callable[[], float] = time.time, ttl_s: float = PAIR_TTL_S,
                 rate_per_ip: int = RATE_PER_IP, rate_window_s: float = RATE_WINDOW_S,
                 max_pending: int = MAX_PENDING, max_pending_per_ip: int = MAX_PENDING_PER_IP):
        self.store = store
        self.clock = clock
        self.ttl_s = ttl_s
        self.rate_per_ip = rate_per_ip
        self.rate_window_s = rate_window_s
        self.max_pending = max_pending
        self.max_pending_per_ip = max_pending_per_ip
        self.requests: dict[str, PairRequest] = {}
        self._attempts: dict[str, deque[float]] = {}

    # -- admission (before the WebSocket upgrade)
    def admit(self, ip: str) -> str | None:
        """Count a new pair link from `ip`; the reason to refuse it, or None."""
        now = self.clock()
        q = self._attempts.setdefault(ip, deque())
        while q and now - q[0] >= self.rate_window_s:
            q.popleft()
        if len(q) >= self.rate_per_ip:
            return "too many pairing attempts from this address; wait a few minutes"
        q.append(now)
        if len(self._attempts) > MAX_TRACKED_IPS:      # forget quiet addresses, then the oldest, to stay bounded
            for k in [k for k, v in self._attempts.items() if not v or now - v[-1] >= self.rate_window_s]:
                del self._attempts[k]
            while len(self._attempts) > MAX_TRACKED_IPS:
                del self._attempts[min(self._attempts, key=lambda k: self._attempts[k][-1])]
        return None

    # -- requests
    def _expire(self) -> None:
        now = self.clock()
        for r in [r for r in self.requests.values() if r.expires <= now]:
            self.drop(r)
            if r.result is not None and not r.result.done():
                r.result.set_result("expired")

    def open(self, hello: dict[str, str], ip: str) -> PairRequest:
        """A new pending request for a checked hello. The same hardware asking again replaces its old request."""
        self._expire()
        same = [r for r in self.requests.values() if r.hw == hello["hw"]]
        others = [r for r in self.requests.values() if r.hw != hello["hw"]]
        # the caps first, counting without the request this one would replace: a refused request replaces nothing
        if len(others) >= self.max_pending:
            raise PairRefused("too many devices are waiting to pair; try again later")
        if sum(1 for r in others if r.ip == ip) >= self.max_pending_per_ip:
            raise PairRefused("this address already has devices waiting to pair")
        for old in same:
            self.drop(old)
            if old.result is not None and not old.result.done():
                old.result.set_result("replaced")
        now = self.clock()
        codes = {r.code for r in self.requests.values()}
        code = f"{secrets.randbelow(1_000_000):06d}"
        while code in codes:
            code = f"{secrets.randbelow(1_000_000):06d}"
        req = PairRequest(id=secrets.token_hex(8), code=code, ip=ip, created=now, expires=now + self.ttl_s,
                          result=asyncio.get_running_loop().create_future(), **hello)
        self.requests[req.id] = req
        return req

    def drop(self, req: PairRequest) -> None:
        if self.requests.get(req.id) is req:
            del self.requests[req.id]

    def pending(self) -> list[dict[str, Any]]:
        self._expire()
        now = self.clock()
        return sorted((r.public(now) for r in self.requests.values()), key=lambda r: r["created"])

    def get(self, rid: str) -> PairRequest | None:
        self._expire()
        return self.requests.get(rid)

    def check(self, rid: str, code: str, voice: str, screen: str) -> PairRequest:
        """The request, if it can be approved as asked. Raises KeyError (no such request: gone or expired) or
        ValueError (wrong code, nothing to pair, a slot name that isn't the device's hardware id)."""
        req = self.get(rid)
        if req is None or req.result is None or req.result.done():
            raise KeyError(rid)
        if not hmac.compare_digest(str(code or "").encode(), req.code.encode()):
            raise ValueError("the code doesn't match this request")
        if not voice and not screen:
            raise ValueError("pick a voice or a display slot to pair")
        for slot in (voice, screen):
            if slot and slot != req.hw:
                raise ValueError(f"a paired device's slot is its hardware id ({req.hw}), not {slot!r}")
        return req

    def approve(self, rid: str, code: str, device: str, voice: str, screen: str, by: str) -> TokenRecord:
        """Mint the device's token and hand it to the waiting link (raises as check())."""
        req = self.check(rid, code, voice, screen)
        token, rec = self.store.add(device, voice, screen, hw=req.hw, kind=req.kind, fw=req.fw, by=by)
        self.drop(req)
        req.result.set_result(Approved(token, rec))
        return rec

    def reject(self, rid: str) -> bool:
        req = self.get(rid)
        if req is None or req.result is None or req.result.done():
            return False
        self.drop(req)
        req.result.set_result("rejected")
        return True
