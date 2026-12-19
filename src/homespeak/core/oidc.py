# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Generic OpenID Connect (OIDC) Authorization Code + PKCE sign-in for Homespeak core.

Everything is configured from optional environment variables (and OIDC_CLIENT_SECRET may also come from
data/secrets.yaml). When OIDC_ISSUER or OIDC_CLIENT_ID is unset, OIDC is disabled and local sign-in works unchanged.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import os
import re
import secrets as pysecrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp
import jwt
from aiohttp import web
from jwt import InvalidTokenError, PyJWK, PyJWKSet

from .auth import is_https
from .secretstore import Secrets

log = logging.getLogger("homespeak.core.oidc")

TXN_COOKIE = "homespeak_oidc_txn"
TXN_TTL_S = 600
MAX_PENDING = 256
DISCOVERY_TTL_S = 3600
JWKS_TTL_S = 3600
JWKS_REFRESH_COOLDOWN_S = 10
HTTP_TIMEOUT_S = 10

# Asymmetric JWS algorithms only: never accept "none" or symmetric HMAC keys via JWKS.
ALLOWED_ALGS = (
    "RS256", "RS384", "RS512",
    "PS256", "PS384", "PS512",
    "ES256", "ES384", "ES512",
    "EdDSA",
)

# Fixed user-facing messages keyed by code so query strings are never reflected verbatim.
ERROR_MESSAGES: dict[str, str] = {
    "oidc_denied": "Sign-in was canceled or denied by your identity provider.",
    "oidc_not_allowed": "Your account isn't authorized to sign in to Homespeak.",
    "oidc_state_expired": "Your sign-in session expired. Please try again.",
    "oidc_state_invalid": "Sign-in verification failed (state mismatch). Please try again.",
    "oidc_missing_code": "Sign-in didn't return an authorization code. Please try again.",
    "oidc_unavailable": "Couldn't reach the identity provider. Please try again.",
    "oidc_token_failed": "Couldn't complete sign-in with the identity provider. Please try again.",
    "oidc_invalid_token": "Identity token verification failed. Please try again.",
    "oidc_provider_error": "The identity provider returned an error. Please try again.",
}

_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]+$")


class OIDCError(Exception):
    """A sign-in failure with a safe user-facing error code and an internal log detail."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code if code in ERROR_MESSAGES else "oidc_provider_error"
        self.detail = detail or code


def _split_csv(raw: str, *, lower: bool = False) -> tuple[str, ...]:
    items = []
    for part in (raw or "").split(","):
        val = part.strip()
        if not val:
            continue
        items.append(val.lower() if lower else val)
    return tuple(items)


def _parse_bool(raw: str) -> bool:
    return (raw or "").strip().lower() in ("1", "true", "yes", "on")


def _normalize_scopes(raw: str, *, need_groups: bool = False) -> str:
    parts = [p for p in (raw or "").split() if p]
    if not parts:
        return "openid profile email groups" if need_groups else "openid profile email"
    if "openid" not in parts:
        parts.insert(0, "openid")
    return " ".join(parts)


def safe_next(raw: str | None) -> str:
    """Only allow relative paths on this origin, and never loop back to sign-in or OIDC routes."""
    if not raw or not isinstance(raw, str):
        return "/"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
        return "/"
    if "\\" in raw or not raw.startswith("/") or raw.startswith("//"):
        return "/"
    parsed = urlsplit(raw)
    if parsed.scheme or parsed.netloc:
        return "/"
    path = parsed.path or "/"
    if path == "/signin" or path.startswith("/signin/") or path.startswith("/auth/oidc"):
        return "/"
    return raw


def pkce_pair() -> tuple[str, str]:
    """Generate an RFC 7636 PKCE (code_verifier, S256 code_challenge) pair."""
    verifier = pysecrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _sanitize_user(claims: Mapping[str, Any]) -> str:
    raw = ""
    for key in ("preferred_username", "email", "name", "sub"):
        val = claims.get(key)
        if isinstance(val, str) and val.strip():
            raw = val.strip()
            break
    cleaned = "".join(c for c in raw if ord(c) >= 0x20 and ord(c) != 0x7F and c != "|").strip()
    if not cleaned:
        cleaned = "sso"
    cleaned = cleaned[:128]
    # Never let an OIDC identity collide with api:<name> bearer token identities.
    if cleaned.lower().startswith("api:"):
        cleaned = f"oidc:{cleaned}"
    return cleaned


def _extract_groups(claims: Mapping[str, Any]) -> set[str]:
    raw = claims.get("groups")
    if isinstance(raw, str) and raw.strip():
        return {raw.strip()}
    if isinstance(raw, (list, tuple, set)):
        return {g.strip() for g in raw if isinstance(g, str) and g.strip()}
    return set()


def _valid_http_url(url: Any) -> bool:
    if not isinstance(url, str) or not url:
        return False
    p = urlsplit(url)
    return p.scheme in ("http", "https") and bool(p.netloc)


@dataclass(frozen=True)
class OIDCConfig:
    issuer: str = ""
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""
    public_url: str = ""
    scopes: str = "openid profile email"
    display_name: str = "SSO"
    allowed_groups: tuple[str, ...] = ()
    allowed_emails: tuple[str, ...] = ()
    allowed_subjects: tuple[str, ...] = ()
    disable_local_login: bool = False

    @property
    def enabled(self) -> bool:
        return bool(self.issuer and self.client_id)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, secrets: Secrets | None = None) -> OIDCConfig:
        src = os.environ if env is None else env
        issuer = (src.get("OIDC_ISSUER") or "").strip()
        client_id = (src.get("OIDC_CLIENT_ID") or "").strip()
        if bool(issuer) != bool(client_id):
            log.warning("OIDC partially configured (set both OIDC_ISSUER and OIDC_CLIENT_ID); OIDC stays disabled")
        client_secret = (secrets.get("OIDC_CLIENT_SECRET") if secrets is not None else src.get("OIDC_CLIENT_SECRET") or "").strip()
        redirect_uri = (src.get("OIDC_REDIRECT_URI") or "").strip()
        public_url = (src.get("PUBLIC_URL") or "").strip()
        allowed_groups = _split_csv(src.get("OIDC_ALLOWED_GROUPS") or "")
        scopes = _normalize_scopes(src.get("OIDC_SCOPES") or "", need_groups=bool(allowed_groups))
        display_name = (src.get("OIDC_DISPLAY_NAME") or "").strip() or "SSO"
        allowed_emails = _split_csv(src.get("OIDC_ALLOWED_EMAILS") or "", lower=True)
        allowed_subjects = _split_csv(src.get("OIDC_ALLOWED_SUBJECTS") or "")
        disable_local = _parse_bool(src.get("OIDC_DISABLE_LOCAL_LOGIN") or "")
        return cls(
            issuer=issuer,
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            public_url=public_url,
            scopes=scopes,
            display_name=display_name,
            allowed_groups=allowed_groups,
            allowed_emails=allowed_emails,
            allowed_subjects=allowed_subjects,
            disable_local_login=disable_local,
        )


@dataclass(frozen=True)
class Discovery:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    userinfo_endpoint: str = ""
    end_session_endpoint: str = ""
    token_endpoint_auth_methods: tuple[str, ...] = ()
    fetched_at: float = 0.0


@dataclass(frozen=True)
class PendingAuth:
    state: str
    nonce: str
    code_verifier: str
    redirect_uri: str
    next_path: str
    expires_at: float


class OIDCClient:
    """Async OIDC Relying Party using Authorization Code Flow with PKCE (S256)."""

    def __init__(self, cfg: OIDCConfig, *, http_session_factory: Callable[[], aiohttp.ClientSession] | None = None):
        self.cfg = cfg
        self._http_factory = http_session_factory
        self._discovery: Discovery | None = None
        self._discovery_lock = asyncio.Lock()
        self._jwks_cache: PyJWKSet | None = None
        self._jwks_fetched_at = 0.0
        self._jwks_last_forced_at = 0.0
        self._jwks_lock = asyncio.Lock()
        self._pending: dict[str, PendingAuth] = {}

    @property
    def enabled(self) -> bool:
        return self.cfg.enabled

    def _make_http(self) -> aiohttp.ClientSession:
        if self._http_factory is not None:
            return self._http_factory()
        return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT_S))

    def resolve_redirect_uri(self, req: web.Request) -> str:
        """Return explicit OIDC_REDIRECT_URI, else derive from PUBLIC_URL or forwarded/request headers."""
        if self.cfg.redirect_uri:
            return self.cfg.redirect_uri
        if self.cfg.public_url:
            if not _valid_http_url(self.cfg.public_url):
                raise OIDCError("oidc_unavailable", "PUBLIC_URL is not a valid http(s) URL")
            return f"{self.cfg.public_url.rstrip('/')}/auth/oidc/callback"

        proto_hdr = (req.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if proto_hdr in ("http", "https"):
            scheme = proto_hdr
        else:
            scheme = "https" if req.secure else "http"

        fwd_host = (req.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
        host = fwd_host or (req.host or "").strip()
        if not host or not _HOST_RE.match(host):
            raise OIDCError("oidc_unavailable", "cannot determine public host for OIDC redirect URI")

        prefix = (req.headers.get("X-Forwarded-Prefix") or "").split(",")[0].strip()
        if prefix:
            if not prefix.startswith("/") or "//" in prefix or ".." in prefix or any(ord(c) <= 0x20 for c in prefix):
                prefix = ""
            else:
                prefix = prefix.rstrip("/")
        return f"{scheme}://{host}{prefix}/auth/oidc/callback"

    # ------------------------------------------------------------------ discovery & JWKS
    async def discovery(self, *, force: bool = False) -> Discovery:
        now = time.monotonic()
        if not force and self._discovery is not None and (now - self._discovery.fetched_at) < DISCOVERY_TTL_S:
            return self._discovery
        async with self._discovery_lock:
            now = time.monotonic()
            if not force and self._discovery is not None and (now - self._discovery.fetched_at) < DISCOVERY_TTL_S:
                return self._discovery
            url = f"{self.cfg.issuer.rstrip('/')}/.well-known/openid-configuration"
            try:
                async with self._make_http() as session:
                    async with session.get(url, headers={"Accept": "application/json"}) as resp:
                        if resp.status != 200:
                            raise OIDCError("oidc_unavailable", f"discovery returned HTTP {resp.status}")
                        data = await resp.json(content_type=None)
            except OIDCError:
                raise
            except Exception as e:  # noqa: BLE001
                raise OIDCError("oidc_unavailable", f"discovery fetch failed: {e}") from None

            if not isinstance(data, dict):
                raise OIDCError("oidc_unavailable", "discovery document is not a JSON object")

            disc_issuer = str(data.get("issuer") or "").strip()
            if not disc_issuer or disc_issuer.rstrip("/") != self.cfg.issuer.rstrip("/"):
                raise OIDCError("oidc_unavailable", f"discovery issuer mismatch: {disc_issuer!r}")

            auth_ep = str(data.get("authorization_endpoint") or "")
            token_ep = str(data.get("token_endpoint") or "")
            jwks_uri = str(data.get("jwks_uri") or "")
            if not (_valid_http_url(auth_ep) and _valid_http_url(token_ep) and _valid_http_url(jwks_uri)):
                raise OIDCError("oidc_unavailable", "discovery document missing required endpoints")

            userinfo_ep = str(data.get("userinfo_endpoint") or "")
            if userinfo_ep and not _valid_http_url(userinfo_ep):
                userinfo_ep = ""
            end_session_ep = str(data.get("end_session_endpoint") or "")
            if end_session_ep and not _valid_http_url(end_session_ep):
                end_session_ep = ""

            raw_methods = data.get("token_endpoint_auth_methods_supported")
            methods = tuple(str(m) for m in raw_methods if isinstance(m, str)) if isinstance(raw_methods, list) else ()

            self._discovery = Discovery(
                issuer=disc_issuer,
                authorization_endpoint=auth_ep,
                token_endpoint=token_ep,
                jwks_uri=jwks_uri,
                userinfo_endpoint=userinfo_ep,
                end_session_endpoint=end_session_ep,
                token_endpoint_auth_methods=methods,
                fetched_at=time.monotonic(),
            )
            return self._discovery

    async def _jwks(self, jwks_uri: str, *, force: bool = False) -> PyJWKSet:
        now = time.monotonic()
        if not force and self._jwks_cache is not None and (now - self._jwks_fetched_at) < JWKS_TTL_S:
            return self._jwks_cache
        async with self._jwks_lock:
            now = time.monotonic()
            if self._jwks_cache is not None:
                if not force and (now - self._jwks_fetched_at) < JWKS_TTL_S:
                    return self._jwks_cache
                if force and (now - self._jwks_last_forced_at) < JWKS_REFRESH_COOLDOWN_S:
                    return self._jwks_cache
            if force:
                self._jwks_last_forced_at = now
            try:
                async with self._make_http() as session:
                    async with session.get(jwks_uri, headers={"Accept": "application/json"}) as resp:
                        if resp.status != 200:
                            raise OIDCError("oidc_unavailable", f"JWKS returned HTTP {resp.status}")
                        data = await resp.json(content_type=None)
            except OIDCError:
                raise
            except Exception as e:  # noqa: BLE001
                raise OIDCError("oidc_unavailable", f"JWKS fetch failed: {e}") from None

            if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
                raise OIDCError("oidc_unavailable", "JWKS response is not a valid key set")
            try:
                key_set = PyJWKSet.from_dict(data)
            except Exception as e:  # noqa: BLE001
                raise OIDCError("oidc_unavailable", f"JWKS parse failed: {e}") from None

            self._jwks_cache = key_set
            self._jwks_fetched_at = time.monotonic()
            return key_set

    @staticmethod
    def _alg_kty(alg: str) -> str:
        if alg.startswith(("RS", "PS")):
            return "RSA"
        if alg.startswith("ES"):
            return "EC"
        if alg == "EdDSA":
            return "OKP"
        return ""

    @classmethod
    def _find_jwk(cls, key_set: PyJWKSet, kid: str | None, alg: str) -> PyJWK | None:
        want_kty = cls._alg_kty(alg)
        candidates: list[PyJWK] = []
        for k in key_set.keys:
            raw = getattr(k, "_jwk_data", {}) or {}
            use = raw.get("use")
            if use and use != "sig":
                continue
            key_alg = raw.get("alg")
            if key_alg and key_alg != alg:
                continue
            key_kty = raw.get("kty")
            if want_kty and key_kty and key_kty != want_kty:
                continue
            if kid is not None:
                if k.key_id == kid:
                    return k
            else:
                candidates.append(k)
        if kid is None and len(candidates) == 1:
            return candidates[0]
        return None

    async def _signing_key(self, jwks_uri: str, header: Mapping[str, Any]) -> tuple[PyJWK, str]:
        alg = str(header.get("alg") or "")
        if alg not in ALLOWED_ALGS:
            raise OIDCError("oidc_invalid_token", f"disallowed ID token algorithm: {alg!r}")
        raw_kid = header.get("kid")
        kid = str(raw_kid) if raw_kid is not None else None

        key_set = await self._jwks(jwks_uri, force=False)
        jwk = self._find_jwk(key_set, kid, alg)
        if jwk is None and kid is not None:
            key_set = await self._jwks(jwks_uri, force=True)
            jwk = self._find_jwk(key_set, kid, alg)
        if jwk is None:
            raise OIDCError("oidc_invalid_token", f"no matching signing key for kid={kid!r} alg={alg!r}")
        return jwk, alg

    # ------------------------------------------------------------------ login flow
    def _prune_pending(self, now: float) -> None:
        expired = [k for k, v in self._pending.items() if v.expires_at <= now]
        for k in expired:
            self._pending.pop(k, None)
        while len(self._pending) >= MAX_PENDING:
            oldest = next(iter(self._pending))
            self._pending.pop(oldest, None)

    async def start_login(self, req: web.Request) -> tuple[str, str]:
        """Initiate Authorization Code + PKCE login. Returns (authorization_url, txn_id)."""
        disc = await self.discovery()
        redirect_uri = self.resolve_redirect_uri(req)
        next_path = safe_next(req.query.get("next"))

        state = pysecrets.token_urlsafe(32)
        nonce = pysecrets.token_urlsafe(32)
        code_verifier, code_challenge = pkce_pair()
        txn_id = pysecrets.token_urlsafe(32)

        now = time.monotonic()
        self._prune_pending(now)
        self._pending[txn_id] = PendingAuth(
            state=state,
            nonce=nonce,
            code_verifier=code_verifier,
            redirect_uri=redirect_uri,
            next_path=next_path,
            expires_at=now + TXN_TTL_S,
        )

        parts = urlsplit(disc.authorization_endpoint)
        params = dict(parse_qsl(parts.query, keep_blank_values=True))
        params.update({
            "response_type": "code",
            "client_id": self.cfg.client_id,
            "redirect_uri": redirect_uri,
            "scope": self.cfg.scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        })
        auth_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), ""))
        return auth_url, txn_id

    async def _exchange_code(self, disc: Discovery, code: str, code_verifier: str, redirect_uri: str) -> dict[str, Any]:
        form: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        }
        headers = {"Accept": "application/json"}
        if self.cfg.client_secret:
            methods = disc.token_endpoint_auth_methods
            if methods and "client_secret_post" not in methods and "client_secret_basic" in methods:
                raw_basic = f"{self.cfg.client_id}:{self.cfg.client_secret}".encode()
                headers["Authorization"] = "Basic " + base64.b64encode(raw_basic).decode("ascii")
            else:
                form["client_id"] = self.cfg.client_id
                form["client_secret"] = self.cfg.client_secret
        else:
            form["client_id"] = self.cfg.client_id

        try:
            async with self._make_http() as session:
                async with session.post(disc.token_endpoint, data=form, headers=headers) as resp:
                    if resp.status != 200:
                        raise OIDCError("oidc_token_failed", f"token endpoint returned HTTP {resp.status}")
                    body = await resp.json(content_type=None)
        except OIDCError:
            raise
        except Exception as e:  # noqa: BLE001
            raise OIDCError("oidc_token_failed", f"token exchange failed: {e}") from None

        if not isinstance(body, dict) or not isinstance(body.get("id_token"), str) or not body["id_token"]:
            raise OIDCError("oidc_token_failed", "token response missing id_token")
        return body

    async def verify_id_token(self, disc: Discovery, id_token: str, expected_nonce: str) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(id_token)
        except InvalidTokenError as e:
            raise OIDCError("oidc_invalid_token", f"malformed ID token header: {e}") from None

        jwk, alg = await self._signing_key(disc.jwks_uri, header)
        try:
            claims = jwt.decode(
                id_token,
                key=jwk.key,
                algorithms=[alg],
                audience=self.cfg.client_id,
                issuer=disc.issuer,
                leeway=30,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except InvalidTokenError as e:
            raise OIDCError("oidc_invalid_token", f"ID token validation failed: {e}") from None

        if not isinstance(claims, dict):
            raise OIDCError("oidc_invalid_token", "ID token payload is not a JSON object")

        aud = claims.get("aud")
        azp = claims.get("azp")
        if isinstance(aud, list) and len(aud) > 1 and azp != self.cfg.client_id:
            raise OIDCError("oidc_invalid_token", "ID token azp mismatch for multi-audience token")
        if azp is not None and azp != self.cfg.client_id:
            raise OIDCError("oidc_invalid_token", "ID token azp does not match client_id")

        got_nonce = claims.get("nonce")
        if not isinstance(got_nonce, str) or not hmac.compare_digest(got_nonce, expected_nonce):
            raise OIDCError("oidc_invalid_token", "ID token nonce mismatch")

        if not isinstance(claims.get("sub"), str) or not claims["sub"].strip():
            raise OIDCError("oidc_invalid_token", "ID token missing sub")
        return claims

    async def _fetch_userinfo(self, disc: Discovery, access_token: str, expected_sub: str) -> dict[str, Any]:
        if not disc.userinfo_endpoint or not access_token:
            return {}
        try:
            async with self._make_http() as session:
                async with session.get(
                    disc.userinfo_endpoint,
                    headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
                ) as resp:
                    if resp.status != 200:
                        log.warning("OIDC userinfo returned HTTP %d", resp.status)
                        return {}
                    body = await resp.json(content_type=None)
        except Exception as e:  # noqa: BLE001
            log.warning("OIDC userinfo fetch failed: %s", e)
            return {}

        if not isinstance(body, dict):
            return {}
        ui_sub = body.get("sub")
        if not isinstance(ui_sub, str) or not hmac.compare_digest(ui_sub, expected_sub):
            raise OIDCError("oidc_invalid_token", "userinfo sub does not match ID token sub")
        return body

    def authorize(self, claims: Mapping[str, Any]) -> None:
        """Enforce optional allowlists (groups, emails, subjects). Every configured allowlist must pass."""
        if self.cfg.allowed_groups:
            groups = _extract_groups(claims)
            if not (groups & set(self.cfg.allowed_groups)):
                raise OIDCError("oidc_not_allowed", "user is not in OIDC_ALLOWED_GROUPS")

        if self.cfg.allowed_emails:
            email = claims.get("email")
            if not isinstance(email, str) or not email.strip():
                raise OIDCError("oidc_not_allowed", "email claim missing for OIDC_ALLOWED_EMAILS")
            if claims.get("email_verified") is False:
                raise OIDCError("oidc_not_allowed", "unverified email rejected by OIDC_ALLOWED_EMAILS")
            if email.strip().lower() not in self.cfg.allowed_emails:
                raise OIDCError("oidc_not_allowed", "email is not in OIDC_ALLOWED_EMAILS")

        if self.cfg.allowed_subjects:
            sub = str(claims.get("sub") or "")
            if sub not in self.cfg.allowed_subjects:
                raise OIDCError("oidc_not_allowed", "subject is not in OIDC_ALLOWED_SUBJECTS")

    async def complete_callback(self, req: web.Request) -> tuple[str, str]:
        """Validate callback, exchange code, verify ID token, enforce allowlists. Returns (user, next_path)."""
        txn_id = req.cookies.get(TXN_COOKIE) or ""
        pending = self._pending.pop(txn_id, None) if txn_id else None

        provider_err = (req.query.get("error") or "").strip()
        if provider_err:
            code = "oidc_denied" if provider_err == "access_denied" else "oidc_provider_error"
            desc = (req.query.get("error_description") or "")[:200]
            raise OIDCError(code, f"provider returned error={provider_err!r} {desc!r}")

        if pending is None or pending.expires_at <= time.monotonic():
            raise OIDCError("oidc_state_expired", "missing or expired OIDC transaction")

        got_state = req.query.get("state") or ""
        if not got_state or not hmac.compare_digest(got_state, pending.state):
            raise OIDCError("oidc_state_invalid", "state mismatch on OIDC callback")

        code = (req.query.get("code") or "").strip()
        if not code:
            raise OIDCError("oidc_missing_code", "missing authorization code on OIDC callback")

        disc = await self.discovery()
        tokens = await self._exchange_code(disc, code, pending.code_verifier, pending.redirect_uri)
        claims = await self.verify_id_token(disc, tokens["id_token"], pending.nonce)

        need_userinfo = (
            (bool(self.cfg.allowed_groups) and "groups" not in claims)
            or (bool(self.cfg.allowed_emails) and "email" not in claims)
            or not any(isinstance(claims.get(k), str) and claims[k].strip() for k in ("preferred_username", "email", "name"))
        )
        access_token = tokens.get("access_token")
        if need_userinfo and isinstance(access_token, str) and access_token and disc.userinfo_endpoint:
            userinfo = await self._fetch_userinfo(disc, access_token, claims["sub"])
            merged = dict(claims)
            for key in ("groups", "preferred_username", "name"):
                if key not in merged and key in userinfo:
                    merged[key] = userinfo[key]
            if "email" not in merged and "email" in userinfo:
                merged["email"] = userinfo["email"]
                if "email_verified" in userinfo:
                    merged["email_verified"] = userinfo["email_verified"]
            claims = merged

        self.authorize(claims)
        return _sanitize_user(claims), pending.next_path


def set_txn_cookie(resp: web.StreamResponse, req: web.Request, txn_id: str) -> None:
    resp.set_cookie(
        TXN_COOKIE,
        txn_id,
        max_age=TXN_TTL_S,
        httponly=True,
        samesite="Lax",
        secure=is_https(req),
        path="/",
    )


def clear_txn_cookie(resp: web.StreamResponse) -> None:
    resp.del_cookie(TXN_COOKIE, path="/")
