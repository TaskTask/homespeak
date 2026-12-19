# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The web page's sign-in (standalone): one user, admin, with ADMIN_PASSWORD from the secrets. No password set: no
page (only /healthz answers). A sign-in is a signed session cookie (HttpOnly, Secure, SameSite=Lax) carrying a random
session id; the signing key is kept in the data directory so a restart doesn't sign everyone out, and the voice
engine's page reads the same key, so one sign-in covers both (a cookie is sent to every port of the host).

Writes need a CSRF token derived from the session (X-CSRF-Token: the page gets it from /api/me), so a page on another
site can't act with the cookie. Sign-out revokes the session id on the server (data/core/revoked.json), so a copied
cookie stops working too. Attempts are limited per client and in all. Later, as an add-on, Home Assistant's ingress
does this instead."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets as pysecrets
import tempfile
import time
from pathlib import Path

COOKIE = "homespeak_session"
SESSION_S = 7 * 24 * 3600
FAIL_WINDOW_S = 300
FAIL_MAX = 10              # wrong passwords in FAIL_WINDOW_S from everyone together
FAIL_MAX_CLIENT = 5        # ... and from one client (address)


class Sessions:
    def __init__(self, key_path: Path, password: callable, allow_without_password: callable | None = None):
        self.key_path = Path(key_path)
        self.key = self._key(self.key_path)
        self.password = password          # () -> current admin password ("" = none set)
        self.allow_without_password = allow_without_password or (lambda: False)
        self.fails: list[tuple[float, str]] = []
        self.revoked_path = self.key_path.parent / "revoked.json"
        self._revoked: dict[str, float] = {}
        self._revoked_mtime = -1.0

    @staticmethod
    def _key(p: Path) -> bytes:
        try:
            return p.read_bytes()
        except FileNotFoundError:
            p.parent.mkdir(parents=True, exist_ok=True)
            k = pysecrets.token_bytes(32)
            try:
                fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            except FileExistsError:           # the other process (core or voice) made it just now
                return p.read_bytes()
            with os.fdopen(fd, "wb") as f:
                f.write(k)
            return k

    def _mac(self, msg: str) -> str:
        return base64.urlsafe_b64encode(hmac.new(self.key, msg.encode(), hashlib.sha256).digest()).decode().rstrip("=")

    def _sig(self, body: str) -> str:
        pw = hashlib.sha256(self.password().encode()).hexdigest()[:16]    # a new password signs everyone out
        return self._mac(f"{body}|{pw}")

    def issue(self, user: str = "admin") -> str:
        body = f"{user}|{int(time.time()) + SESSION_S}|{pysecrets.token_urlsafe(12)}"
        return f"{body}|{self._sig(body)}"

    def _parts(self, cookie: str | None) -> tuple[str, int, str] | None:
        """(user, expiry, session id) of a good, unexpired, unrevoked cookie."""
        if not cookie or (not self.password() and not self.allow_without_password()):
            return None
        try:
            user, exp, sid, sig = cookie.rsplit("|", 3)
        except ValueError:
            return None
        if not hmac.compare_digest(sig, self._sig(f"{user}|{exp}|{sid}")):
            return None
        if not exp.isdigit() or int(exp) <= time.time() or sid in self._load_revoked():
            return None
        return user, int(exp), sid

    def user(self, cookie: str | None) -> str | None:
        p = self._parts(cookie)
        return p[0] if p else None

    def csrf(self, cookie: str | None) -> str:
        """The CSRF token of a session ("" without one): only this server can make it, and only a page that can read
        /api/me (same origin) learns it."""
        p = self._parts(cookie)
        return self._mac(f"csrf|{p[2]}") if p else ""

    def check_csrf(self, cookie: str | None, given: str | None) -> bool:
        want = self.csrf(cookie)
        return bool(want and given) and hmac.compare_digest(want.encode(), str(given).encode())

    # ---------------------------------------------------------------- sign-out
    def _load_revoked(self) -> dict[str, float]:
        try:
            m = self.revoked_path.stat().st_mtime
        except FileNotFoundError:
            self._revoked, self._revoked_mtime = {}, -1.0
            return self._revoked
        if m != self._revoked_mtime:
            try:
                self._revoked = {str(k): float(v) for k, v in json.loads(self.revoked_path.read_text()).items()}
            except (OSError, ValueError, AttributeError):
                self._revoked = {}
            self._revoked_mtime = m
        return self._revoked

    def revoke(self, cookie: str | None) -> bool:
        p = self._parts(cookie)
        if not p:
            return False
        now = time.time()
        d = {k: v for k, v in self._load_revoked().items() if v > now}     # expired ones can go
        d[p[2]] = p[1]
        self.revoked_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.revoked_path.parent, prefix=".revoked.")
        with os.fdopen(fd, "w") as f:
            json.dump(d, f)
        os.replace(tmp, self.revoked_path)
        self._revoked, self._revoked_mtime = d, -1.0
        return True

    # ---------------------------------------------------------------- attempts
    def locked(self, client: str = "") -> bool:
        now = time.monotonic()
        self.fails = [f for f in self.fails if now - f[0] < FAIL_WINDOW_S]
        return len(self.fails) >= FAIL_MAX or sum(c == client for _, c in self.fails) >= FAIL_MAX_CLIENT

    def try_password(self, given: str, client: str = "") -> bool | None:
        """None when locked out. The attempt is counted before it is checked (and taken back on success), with no
        await between the lock check and the count, so parallel guesses can't slip past the limit."""
        if self.locked(client):
            return None
        mark = (time.monotonic(), client)
        self.fails.append(mark)
        pw = self.password()
        ok = bool(pw) and hmac.compare_digest(given.encode(), pw.encode())
        if ok:
            self.fails.remove(mark)
        return ok


def client_of(req) -> str:
    """Who is trying a password, for the per-client limit: the address the reverse proxy saw (the last
    X-Forwarded-For entry, which the proxy itself added) when one is in front, else the peer's."""
    fwd = req.headers.get("X-Forwarded-For", "")
    return (fwd.split(",")[-1].strip() if fwd else "") or (req.remote or "")


def is_https(req) -> bool:
    """The browser is on https: TLS here, or a reverse proxy that ended it says so."""
    return bool(req.secure or req.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https")


def set_session_cookie(resp, req, value: str) -> None:
    """HttpOnly, SameSite=Lax, and Secure whenever the browser is on https (always, except plain http on a
    developer's machine: a browser drops a Secure cookie there)."""
    resp.set_cookie(COOKIE, value, max_age=SESSION_S, httponly=True, samesite="Lax", secure=is_https(req), path="/")
