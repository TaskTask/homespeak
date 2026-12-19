# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Unit and integration tests for generic OIDC Authorization Code + PKCE sign-in."""
from __future__ import annotations

import base64
import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import jwt
import pytest
from aiohttp import web
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from homespeak.core.auth import COOKIE, Sessions
from homespeak.core.oidc import (
    ERROR_MESSAGES,
    TXN_COOKIE,
    OIDCClient,
    OIDCConfig,
    pkce_pair,
    safe_next,
)
from homespeak.core.secretstore import Secrets
from homespeak.core.store import Store
from homespeak.core.web import Core
from homespeak.voice.auth import hash_token

H = {"X-Homespeak": "1"}
AGENT_TOKEN = "oidc-test-agent-token-0123456789"


def _make_rsa_key(kid: str) -> tuple[Any, dict[str, Any]]:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(priv.public_key()))
    jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
    return priv, jwk


def _make_ec_key(kid: str) -> tuple[Any, dict[str, Any]]:
    priv = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(ECAlgorithm.to_jwk(priv.public_key()))
    jwk.update({"kid": kid, "use": "sig", "alg": "ES256"})
    return priv, jwk


@dataclass
class MockIdP:
    """In-process OIDC Identity Provider with real RSA/EC signing and PKCE S256 verification."""

    client_id: str = "homespeak-client"
    client_secret: str = "super-secret-value"
    issuer_trailing_slash: bool = True
    token_auth_methods: list[str] = field(default_factory=lambda: ["client_secret_post", "client_secret_basic"])
    claims_override: dict[str, Any] = field(default_factory=dict)
    userinfo_override: dict[str, Any] | None = None
    sign_alg: str = "RS256"
    use_wrong_key: bool = False
    raw_id_token: str | None = None
    base_url: str = ""
    codes: dict[str, dict[str, Any]] = field(default_factory=dict)
    jwks_fetches: int = 0
    userinfo_fetches: int = 0
    token_requests: list[dict[str, Any]] = field(default_factory=list)
    keys: dict[str, tuple[Any, dict[str, Any]]] = field(default_factory=dict)
    active_kid: str = "rsa-1"
    rogue_rsa_priv: Any = None

    def __post_init__(self) -> None:
        self.keys["rsa-1"] = _make_rsa_key("rsa-1")
        self.keys["ec-1"] = _make_ec_key("ec-1")
        self.rogue_rsa_priv, _ = _make_rsa_key("rogue")

    @property
    def issuer(self) -> str:
        base = f"{self.base_url}/application/o/homespeak"
        return base + "/" if self.issuer_trailing_slash else base

    def rotate_rsa(self, new_kid: str) -> None:
        self.keys[new_kid] = _make_rsa_key(new_kid)
        self.active_kid = new_kid
        self.sign_alg = "RS256"

    def issue_code(self, auth_url: str) -> tuple[str, str]:
        """Simulate the IdP approving an authorization request and returning (code, state)."""
        q = parse_qs(urlsplit(auth_url).query)
        code = f"code-{len(self.codes) + 1}"
        self.codes[code] = {
            "client_id": q["client_id"][0],
            "redirect_uri": q["redirect_uri"][0],
            "nonce": q["nonce"][0],
            "code_challenge": q["code_challenge"][0],
            "code_challenge_method": q["code_challenge_method"][0],
            "scope": q["scope"][0],
        }
        return code, q["state"][0]

    def build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/application/o/homespeak/.well-known/openid-configuration", self.handle_discovery)
        app.router.add_get("/jwks", self.handle_jwks)
        app.router.add_post("/token", self.handle_token)
        app.router.add_get("/userinfo", self.handle_userinfo)
        return app

    async def handle_discovery(self, req: web.Request) -> web.Response:
        return web.json_response({
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.base_url}/authorize",
            "token_endpoint": f"{self.base_url}/token",
            "jwks_uri": f"{self.base_url}/jwks",
            "userinfo_endpoint": f"{self.base_url}/userinfo",
            "end_session_endpoint": f"{self.base_url}/logout",
            "token_endpoint_auth_methods_supported": self.token_auth_methods,
        })

    async def handle_jwks(self, req: web.Request) -> web.Response:
        self.jwks_fetches += 1
        return web.json_response({"keys": [jwk for _, jwk in self.keys.values()]})

    async def handle_token(self, req: web.Request) -> web.Response:
        data = dict(await req.post())
        auth_hdr = req.headers.get("Authorization", "")
        self.token_requests.append({"form": data, "authorization": auth_hdr})

        # Verify client authentication
        got_client_id = data.get("client_id", "")
        got_secret = data.get("client_secret", "")
        if auth_hdr.startswith("Basic "):
            dec = base64.b64decode(auth_hdr[6:]).decode()
            got_client_id, _, got_secret = dec.partition(":")
            if "client_id" in data:
                return web.json_response({"error": "invalid_request", "detail": "duplicate client_id"}, status=400)
        if got_client_id != self.client_id:
            return web.json_response({"error": "invalid_client"}, status=401)
        if self.client_secret and got_secret != self.client_secret:
            return web.json_response({"error": "invalid_client"}, status=401)

        code = data.get("code", "")
        entry = self.codes.pop(code, None)
        if not entry:
            return web.json_response({"error": "invalid_grant"}, status=400)
        if data.get("redirect_uri") != entry["redirect_uri"]:
            return web.json_response({"error": "invalid_grant", "detail": "redirect_uri"}, status=400)

        # Strictly verify PKCE S256
        verifier = data.get("code_verifier", "")
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        if entry["code_challenge_method"] != "S256" or challenge != entry["code_challenge"]:
            return web.json_response({"error": "invalid_grant", "detail": "pkce"}, status=400)

        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "sub": "user-sub-42",
            "aud": self.client_id,
            "iat": now,
            "exp": now + 300,
            "nonce": entry["nonce"],
            "preferred_username": "alice",
            "email": "alice@example.com",
            "email_verified": True,
            "groups": ["household", "homespeak-admins"],
        }
        for k, v in self.claims_override.items():
            if v is None:
                claims.pop(k, None)
            else:
                claims[k] = v

        if self.raw_id_token is not None:
            id_token = self.raw_id_token
        else:
            priv = self.rogue_rsa_priv if self.use_wrong_key else self.keys[self.active_kid][0]
            id_token = jwt.encode(claims, priv, algorithm=self.sign_alg, headers={"kid": self.active_kid})

        return web.json_response({
            "access_token": "mock-access-token",
            "token_type": "Bearer",
            "expires_in": 300,
            "id_token": id_token,
        })

    async def handle_userinfo(self, req: web.Request) -> web.Response:
        self.userinfo_fetches += 1
        if req.headers.get("Authorization") != "Bearer mock-access-token":
            return web.json_response({"error": "invalid_token"}, status=401)
        if self.userinfo_override is not None:
            return web.json_response(self.userinfo_override)
        return web.json_response({
            "sub": "user-sub-42",
            "preferred_username": "alice",
            "email": "alice@example.com",
            "email_verified": True,
            "groups": ["household", "homespeak-admins"],
        })


@pytest.fixture
def cfgdir(tmp_path: Path) -> Path:
    import shutil
    dst = tmp_path / "config"
    shutil.copytree(Path(__file__).resolve().parents[1] / "config.example", dst)
    return dst


async def _make_app(aiohttp_client, cfgdir: Path, tmp_path: Path, idp: MockIdP | None, env: dict[str, str]):
    """Build a Core app client wired to an optional MockIdP."""
    full_env = dict(env)
    if idp is not None and "OIDC_ISSUER" not in full_env:
        full_env["OIDC_ISSUER"] = idp.issuer
    if idp is not None and "OIDC_CLIENT_ID" not in full_env:
        full_env["OIDC_CLIENT_ID"] = idp.client_id
    if idp is not None and idp.client_secret and "OIDC_CLIENT_SECRET" not in full_env:
        full_env["OIDC_CLIENT_SECRET"] = idp.client_secret

    secrets = Secrets(tmp_path / "data" / "secrets.yaml", env=full_env)
    oidc_cfg = OIDCConfig.from_env(env=full_env, secrets=secrets)
    oidc_client = OIDCClient(oidc_cfg)
    sessions = Sessions(
        tmp_path / "data" / "core" / "session.key",
        lambda: secrets.get("ADMIN_PASSWORD"),
        allow_without_password=lambda: oidc_client.enabled,
    )
    core = Core(Store(cfgdir), secrets, sessions, oidc=oidc_client)
    client = await aiohttp_client(core.app())
    return client, core


@pytest.fixture
async def idp(aiohttp_server):
    mock = MockIdP()
    srv = await aiohttp_server(mock.build_app())
    mock.base_url = str(srv.make_url("")).rstrip("/")
    return mock


# ------------------------------------------------------------------ unit tests
def test_safe_next_blocks_open_redirects():
    assert safe_next(None) == "/"
    assert safe_next("") == "/"
    assert safe_next("/") == "/"
    assert safe_next("/#agents") == "/#agents"
    assert safe_next("/?tab=talk") == "/?tab=talk"
    assert safe_next("/devices") == "/devices"

    for bad in (
        "https://evil.example/",
        "http://evil.example/foo",
        "//evil.example/",
        "//evil.example/path",
        "/\\evil.example/",
        "\\evil.example",
        "javascript:alert(1)",
        "/signin",
        "/signin?next=/",
        "/auth/oidc/login",
        "/auth/oidc/callback",
        "/foo\r\nSet-Cookie: x=1",
        "/foo\x00bar",
    ):
        assert safe_next(bad) == "/", f"expected safe_next({bad!r}) == '/'"


def test_pkce_pair_rfc7636():
    verifier, challenge = pkce_pair()
    assert 43 <= len(verifier) <= 128
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    assert challenge == expected
    assert "=" not in challenge


def test_oidc_config_defaults_and_scopes():
    cfg = OIDCConfig.from_env(env={})
    assert not cfg.enabled
    assert cfg.display_name == "SSO"
    assert cfg.scopes == "openid profile email"
    assert not cfg.disable_local_login

    # Partial config stays disabled
    assert not OIDCConfig.from_env(env={"OIDC_ISSUER": "https://idp.example.com"}).enabled
    assert not OIDCConfig.from_env(env={"OIDC_CLIENT_ID": "abc"}).enabled

    # Group allowlist automatically includes groups scope if OIDC_SCOPES wasn't explicitly overridden
    cfg_g = OIDCConfig.from_env(env={
        "OIDC_ISSUER": "https://idp.example.com",
        "OIDC_CLIENT_ID": "abc",
        "OIDC_ALLOWED_GROUPS": "admins, family",
    })
    assert cfg_g.enabled
    assert cfg_g.scopes == "openid profile email groups"
    assert cfg_g.allowed_groups == ("admins", "family")

    # Explicit OIDC_SCOPES without openid always prepends openid
    cfg_s = OIDCConfig.from_env(env={
        "OIDC_ISSUER": "https://idp.example.com",
        "OIDC_CLIENT_ID": "abc",
        "OIDC_SCOPES": "profile email",
    })
    assert cfg_s.scopes == "openid profile email"


# ------------------------------------------------------------------ integration tests
async def test_oidc_full_rsa_flow_and_session_lifecycle(aiohttp_client, cfgdir, tmp_path, idp):
    c, _ = await _make_app(
        aiohttp_client, cfgdir, tmp_path, idp,
        env={
            "ADMIN_PASSWORD": "pw",
            "OIDC_DISPLAY_NAME": "ExampleSSO",
            "OIDC_ALLOWED_GROUPS": "homespeak-admins",
            "API_TOKENS": f"bot={hash_token(AGENT_TOKEN)}",
        },
    )

    # /signin renders prominent SSO button AND local fallback form
    r = await c.get("/signin")
    assert r.status == 200
    body = await r.text()
    assert "Sign in with ExampleSSO" in body
    assert 'href="auth/oidc/login"' in body
    assert 'type="password"' in body

    me = await (await c.get("/api/me")).json()
    assert me["user"] is None and me["oidc"] == {"enabled": True, "display_name": "ExampleSSO", "local_login": True}

    # Start OIDC login with relative next target
    r = await c.get("/auth/oidc/login?next=/%23agents", allow_redirects=False)
    assert r.status == 302
    assert TXN_COOKIE in r.cookies
    assert r.cookies[TXN_COOKIE]["httponly"] and r.cookies[TXN_COOKIE]["samesite"] == "Lax"
    auth_url = r.headers["Location"]
    q = parse_qs(urlsplit(auth_url).query)
    assert q["response_type"] == ["code"]
    assert q["client_id"] == [idp.client_id]
    assert q["code_challenge_method"] == ["S256"]
    assert "groups" in q["scope"][0].split()
    assert q["state"][0] and q["nonce"][0] and q["code_challenge"][0]

    # Complete callback
    code, state = idp.issue_code(auth_url)
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303
    assert r.headers["Location"] == "/#agents"
    assert COOKIE in r.cookies
    assert r.cookies[COOKIE]["httponly"] and r.cookies[COOKIE]["samesite"] == "Lax"
    assert r.cookies[TXN_COOKIE]["max-age"] == "0"

    # Verify session works for /api/me, reads, and CSRF-protected writes
    me = await (await c.get("/api/me")).json()
    assert me["user"] == "alice" and me["csrf"]
    assert (await c.get("/api/agents")).status == 200
    put = await c.put(
        "/api/devices/voice-left/agent",
        json={"agent": "rocky"},
        headers={**H, "X-CSRF-Token": me["csrf"]},
    )
    assert put.status == 200
    hist = (await (await c.get("/api/history?path=devices.yaml")).json())["history"]
    assert hist[0]["who"] == "alice"

    # Replaying the exact same callback fails (single-use transaction)
    r_replay = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r_replay.status == 303 and "error=oidc_state_expired" in r_replay.headers["Location"]

    # Clean logout revokes session and returns to /signin without auto-login loop
    old_cookie = c.session.cookie_jar.filter_cookies(c.make_url("/"))[COOKIE].value
    assert (await c.post("/api/logout", headers={**H, "X-CSRF-Token": me["csrf"]})).status == 200
    r_signin = await c.get("/signin", allow_redirects=False)
    assert r_signin.status == 200
    c.session.cookie_jar.update_cookies({COOKIE: old_cookie})
    assert (await c.get("/api/agents")).status == 401

    # Bearer API token still works
    assert (await c.get("/api/agents", headers={"Authorization": f"Bearer {AGENT_TOKEN}"})).status == 200


async def test_oidc_ec_key_and_jwks_rotation_on_unknown_kid(aiohttp_client, cfgdir, tmp_path, idp):
    # First sign-in uses EC ES256 key
    idp.active_kid = "ec-1"
    idp.sign_alg = "ES256"
    c, _ = await _make_app(aiohttp_client, cfgdir, tmp_path, idp, env={"ADMIN_PASSWORD": "pw"})

    r = await c.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/"
    assert idp.jwks_fetches == 1

    # Rotate to a brand new RSA key (unknown kid to cached JWKS) -> triggers JWKS refresh automatically
    idp.rotate_rsa("rsa-2")
    r = await c.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/"
    assert idp.jwks_fetches == 2


async def test_oidc_public_client_and_client_secret_basic(aiohttp_client, cfgdir, tmp_path, idp):
    # Public client (no client_secret)
    idp.client_secret = ""
    c, _ = await _make_app(aiohttp_client, cfgdir, tmp_path, idp, env={"ADMIN_PASSWORD": "pw"})
    r = await c.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/"
    assert "client_secret" not in idp.token_requests[-1]["form"]

    # Confidential client when IdP only supports client_secret_basic
    idp.client_secret = "basic-secret"
    idp.token_auth_methods = ["client_secret_basic"]
    c2, _ = await _make_app(aiohttp_client, cfgdir, tmp_path, idp, env={"ADMIN_PASSWORD": "pw"})
    r = await c2.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c2.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/"
    assert idp.token_requests[-1]["authorization"].startswith("Basic ")
    assert "client_id" not in idp.token_requests[-1]["form"]


async def test_oidc_issuer_without_trailing_slash_matches_discovery(aiohttp_client, cfgdir, tmp_path, idp):
    # Authentik discovery returns trailing slash, but operator omitted it in OIDC_ISSUER
    idp.issuer_trailing_slash = True
    c, _ = await _make_app(
        aiohttp_client, cfgdir, tmp_path, idp,
        env={"ADMIN_PASSWORD": "pw", "OIDC_ISSUER": idp.issuer.rstrip("/")},
    )
    r = await c.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/"


async def test_oidc_state_and_nonce_and_expiry_rejections(aiohttp_client, cfgdir, tmp_path, idp):
    c, core = await _make_app(aiohttp_client, cfgdir, tmp_path, idp, env={"ADMIN_PASSWORD": "pw"})

    # 1. State mismatch
    r = await c.get("/auth/oidc/login", allow_redirects=False)
    code, _state = idp.issue_code(r.headers["Location"])
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': 'wrong-state'})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/signin?error=oidc_state_invalid"
    assert COOKIE not in r.cookies

    # 2. Missing txn cookie
    r = await c.get("/auth/oidc/callback?code=abc&state=xyz", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/signin?error=oidc_state_expired"

    # 3. Expired pending txn
    r = await c.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    for k, v in list(core.oidc._pending.items()):
        core.oidc._pending[k] = v.__class__(**{**v.__dict__, "expires_at": time.monotonic() - 1})
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/signin?error=oidc_state_expired"

    # 4. Nonce mismatch in ID token
    idp.claims_override = {"nonce": "wrong-nonce"}
    r = await c.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/signin?error=oidc_invalid_token"
    assert COOKIE not in r.cookies

    # 5. Provider returned access_denied
    idp.claims_override = {}
    r = await c.get("/auth/oidc/login", allow_redirects=False)
    r = await c.get("/auth/oidc/callback?error=access_denied&error_description=nope", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/signin?error=oidc_denied"

    # 6. Missing code
    r = await c.get("/auth/oidc/login", allow_redirects=False)
    _, state = idp.issue_code(r.headers["Location"])
    r = await c.get(f"/auth/oidc/callback?{urlencode({'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/signin?error=oidc_missing_code"


@pytest.mark.parametrize(
    "case,mutate",
    [
        ("expired", lambda idp: setattr(idp, "claims_override", {"exp": int(time.time()) - 120})),
        ("wrong_aud", lambda idp: setattr(idp, "claims_override", {"aud": "other-client"})),
        ("wrong_iss", lambda idp: setattr(idp, "claims_override", {"iss": "https://evil.example/o/homespeak/"})),
        ("wrong_azp", lambda idp: setattr(idp, "claims_override", {"azp": "other-client"})),
        ("bad_signature", lambda idp: setattr(idp, "use_wrong_key", True)),
        (
            "alg_hs256_confusion",
            lambda idp: setattr(
                idp,
                "raw_id_token",
                jwt.encode(
                    {"iss": idp.issuer, "sub": "u", "aud": idp.client_id, "exp": int(time.time()) + 300, "nonce": "x"},
                    "hmac-secret-at-least-32-bytes-long!!",
                    algorithm="HS256",
                    headers={"kid": "rsa-1"},
                ),
            ),
        ),
        (
            "alg_none",
            lambda idp: setattr(
                idp,
                "raw_id_token",
                jwt.encode(
                    {"iss": idp.issuer, "sub": "u", "aud": idp.client_id, "exp": int(time.time()) + 300, "nonce": "x"},
                    None,
                    algorithm="none",
                ),
            ),
        ),
    ],
)
async def test_oidc_rejects_invalid_id_tokens(aiohttp_client, cfgdir, tmp_path, idp, case, mutate):
    c, _ = await _make_app(aiohttp_client, cfgdir, tmp_path, idp, env={"ADMIN_PASSWORD": "pw"})
    mutate(idp)
    r = await c.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303, case
    assert r.headers["Location"] == "/signin?error=oidc_invalid_token", case
    assert COOKIE not in r.cookies, case


async def test_oidc_allowlists_and_userinfo_fallback(aiohttp_client, cfgdir, tmp_path, idp):
    # 1. groups omitted from ID token -> falls back to userinfo_endpoint and passes
    idp.claims_override = {"groups": None}
    idp.userinfo_override = {"sub": "user-sub-42", "groups": ["homespeak-admins"]}
    c, _ = await _make_app(
        aiohttp_client, cfgdir, tmp_path, idp,
        env={"ADMIN_PASSWORD": "pw", "OIDC_ALLOWED_GROUPS": "homespeak-admins"},
    )
    r = await c.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/"
    assert idp.userinfo_fetches == 1

    # 2. userinfo sub mismatch is rejected
    idp.userinfo_override = {"sub": "different-sub", "groups": ["homespeak-admins"]}
    r = await c.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/signin?error=oidc_invalid_token"

    # 3. group not in OIDC_ALLOWED_GROUPS -> denied
    idp.claims_override = {"groups": ["guests"]}
    idp.userinfo_override = None
    r = await c.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/signin?error=oidc_not_allowed"
    assert COOKIE not in r.cookies

    # 4. OIDC_ALLOWED_EMAILS (case-insensitive, requires email_verified != False)
    idp.claims_override = {"email": "Alice@Example.com", "email_verified": True}
    c_email, _ = await _make_app(
        aiohttp_client, cfgdir, tmp_path, idp,
        env={"ADMIN_PASSWORD": "pw", "OIDC_ALLOWED_EMAILS": "alice@example.com"},
    )
    r = await c_email.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c_email.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/"

    idp.claims_override = {"email": "alice@example.com", "email_verified": False}
    r = await c_email.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c_email.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/signin?error=oidc_not_allowed"

    # 5. OIDC_ALLOWED_SUBJECTS
    idp.claims_override = {"sub": "user-sub-42"}
    c_sub, _ = await _make_app(
        aiohttp_client, cfgdir, tmp_path, idp,
        env={"ADMIN_PASSWORD": "pw", "OIDC_ALLOWED_SUBJECTS": "allowed-sub-only"},
    )
    r = await c_sub.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c_sub.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/signin?error=oidc_not_allowed"


async def test_oidc_redirect_uri_derivation_and_proxy_headers(aiohttp_client, cfgdir, tmp_path, idp):
    # 1. Explicit OIDC_REDIRECT_URI wins over everything
    c1, _ = await _make_app(
        aiohttp_client, cfgdir, tmp_path, idp,
        env={
            "ADMIN_PASSWORD": "pw",
            "OIDC_REDIRECT_URI": "https://explicit.example.com/auth/oidc/callback",
            "PUBLIC_URL": "https://public.example.com",
        },
    )
    r = await c1.get("/auth/oidc/login", allow_redirects=False, headers={"X-Forwarded-Host": "proxy.example.com"})
    assert parse_qs(urlsplit(r.headers["Location"]).query)["redirect_uri"] == [
        "https://explicit.example.com/auth/oidc/callback"
    ]

    # 2. PUBLIC_URL fallback
    c2, _ = await _make_app(
        aiohttp_client, cfgdir, tmp_path, idp,
        env={"ADMIN_PASSWORD": "pw", "PUBLIC_URL": "https://public.example.com/"},
    )
    r = await c2.get("/auth/oidc/login", allow_redirects=False)
    assert parse_qs(urlsplit(r.headers["Location"]).query)["redirect_uri"] == [
        "https://public.example.com/auth/oidc/callback"
    ]

    # 3. X-Forwarded-Proto + X-Forwarded-Host + X-Forwarded-Prefix (and Secure cookie flag)
    c3, _ = await _make_app(aiohttp_client, cfgdir, tmp_path, idp, env={"ADMIN_PASSWORD": "pw"})
    r = await c3.get(
        "/auth/oidc/login",
        allow_redirects=False,
        headers={
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "homespeak.example.com",
            "X-Forwarded-Prefix": "/hs",
        },
    )
    assert r.status == 302
    assert r.cookies[TXN_COOKIE]["secure"]
    assert parse_qs(urlsplit(r.headers["Location"]).query)["redirect_uri"] == [
        "https://homespeak.example.com/hs/auth/oidc/callback"
    ]


async def test_oidc_open_redirect_on_next_is_blocked(aiohttp_client, cfgdir, tmp_path, idp):
    c, _ = await _make_app(aiohttp_client, cfgdir, tmp_path, idp, env={"ADMIN_PASSWORD": "pw"})
    r = await c.get("/auth/oidc/login?next=https://evil.example/phish", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/"


async def test_oidc_disable_local_login_and_no_password_mode(aiohttp_client, cfgdir, tmp_path, idp):
    # 1. OIDC_DISABLE_LOCAL_LOGIN=true hides local form and blocks POST /api/login, but Bearer API_TOKENS still works
    c, _ = await _make_app(
        aiohttp_client, cfgdir, tmp_path, idp,
        env={
            "ADMIN_PASSWORD": "pw",
            "OIDC_DISPLAY_NAME": "Authentik",
            "OIDC_DISABLE_LOCAL_LOGIN": "true",
            "API_TOKENS": f"bot={hash_token(AGENT_TOKEN)}",
        },
    )
    html_text = await (await c.get("/signin")).text()
    assert "Sign in with Authentik" in html_text
    assert 'type="password"' not in html_text
    assert (await c.post("/api/login", json={"password": "pw"}, headers=H)).status == 403
    assert (await c.get("/api/agents", headers={"Authorization": f"Bearer {AGENT_TOKEN}"})).status == 200

    # 2. Pure OIDC without ADMIN_PASSWORD works end-to-end (sessions + CSRF + writes)
    c_nopw, _ = await _make_app(
        aiohttp_client, cfgdir, tmp_path, idp,
        env={"OIDC_DISPLAY_NAME": "SSO"},
    )
    html_nopw = await (await c_nopw.get("/signin")).text()
    assert "Sign in with SSO" in html_nopw
    assert 'type="password"' not in html_nopw
    assert (await (await c_nopw.get("/healthz")).json())["login"] is True

    r = await c_nopw.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c_nopw.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/"
    me = await (await c_nopw.get("/api/me")).json()
    assert me["user"] == "alice" and me["csrf"]
    assert (await c_nopw.get("/api/agents")).status == 200


async def test_oidc_unconfigured_keeps_legacy_behavior(aiohttp_client, cfgdir, tmp_path):
    c, _ = await _make_app(aiohttp_client, cfgdir, tmp_path, idp=None, env={"ADMIN_PASSWORD": "pw"})
    assert (await c.get("/auth/oidc/login")).status == 404
    assert (await c.get("/auth/oidc/callback")).status == 404
    me = await (await c.get("/api/me")).json()
    assert "oidc" not in me and me["password_set"] is True
    html_text = await (await c.get("/signin")).text()
    assert 'id="oidc-box"' not in html_text and 'type="password"' in html_text
    assert (await c.post("/api/login", json={"password": "pw"}, headers=H)).status == 200


async def test_signin_error_rendering_and_xss_safety(aiohttp_client, cfgdir, tmp_path, idp):
    c, _ = await _make_app(
        aiohttp_client, cfgdir, tmp_path, idp,
        env={"ADMIN_PASSWORD": "pw", "OIDC_DISPLAY_NAME": "My <SSO> & IdP"},
    )
    r = await c.get("/signin?error=oidc_not_allowed")
    text = await r.text()
    assert ERROR_MESSAGES["oidc_not_allowed"] in text
    assert "Sign in with My &lt;SSO&gt; &amp; IdP" in text

    # Unknown error codes are ignored (never reflected)
    r2 = await c.get("/signin?error=<script>alert(1)</script>")
    text2 = await r2.text()
    assert "<script>alert(1)</script>" not in text2


async def test_oidc_user_cannot_impersonate_api_token_identity(aiohttp_client, cfgdir, tmp_path, idp):
    idp.claims_override = {"preferred_username": "api:bot|injected\n"}
    c, _ = await _make_app(aiohttp_client, cfgdir, tmp_path, idp, env={"ADMIN_PASSWORD": "pw"})
    r = await c.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303
    me = await (await c.get("/api/me")).json()
    assert me["user"] == "oidc:api:botinjected"
    assert me["csrf"]


async def test_oidc_client_secret_from_secret_store_and_env_precedence(tmp_path):
    store_file = tmp_path / "secrets.yaml"
    s = Secrets(store_file, env={})
    s.set("OIDC_CLIENT_SECRET", "from-store")
    cfg = OIDCConfig.from_env(env={"OIDC_ISSUER": "https://idp.example.com", "OIDC_CLIENT_ID": "cid"}, secrets=s)
    assert cfg.client_secret == "from-store"

    s_env = Secrets(store_file, env={"OIDC_CLIENT_SECRET": "from-env"})
    cfg2 = OIDCConfig.from_env(
        env={"OIDC_ISSUER": "https://idp.example.com", "OIDC_CLIENT_ID": "cid", "OIDC_CLIENT_SECRET": "from-env"},
        secrets=s_env,
    )
    assert cfg2.client_secret == "from-env"


async def test_oidc_discovery_issuer_mismatch_and_token_error(aiohttp_client, aiohttp_server, cfgdir, tmp_path):
    # Discovery returning a different issuer must be rejected
    bad_app = web.Application()

    async def bad_disc(_req: web.Request) -> web.Response:
        return web.json_response({
            "issuer": "https://other.example.com/o/app/",
            "authorization_endpoint": "https://other.example.com/auth",
            "token_endpoint": "https://other.example.com/token",
            "jwks_uri": "https://other.example.com/jwks",
        })

    bad_app.router.add_get("/o/app/.well-known/openid-configuration", bad_disc)
    bad_srv = await aiohttp_server(bad_app)
    bad_issuer = f"{str(bad_srv.make_url('')).rstrip('/')}/o/app/"
    c, _ = await _make_app(
        aiohttp_client, cfgdir, tmp_path, idp=None,
        env={"ADMIN_PASSWORD": "pw", "OIDC_ISSUER": bad_issuer, "OIDC_CLIENT_ID": "cid"},
    )
    r = await c.get("/auth/oidc/login", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/signin?error=oidc_unavailable"


async def test_oidc_token_endpoint_failure_redirects_cleanly(aiohttp_client, cfgdir, tmp_path, idp):
    # Wrong client_secret causes token endpoint 401 -> clean redirect with no secret leaked
    c, _ = await _make_app(
        aiohttp_client, cfgdir, tmp_path, idp,
        env={"ADMIN_PASSWORD": "pw", "OIDC_CLIENT_SECRET": "wrong-secret-never-leak"},
    )
    r = await c.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/signin?error=oidc_token_failed"
    assert "wrong-secret-never-leak" not in r.headers["Location"]
    assert COOKIE not in r.cookies


def test_ui_javascript_modules_parse_cleanly():
    """Every static UI ES module (including screens.js imported by app.js) must parse with zero syntax errors."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    ui_dir = Path(__file__).resolve().parents[1] / "src" / "homespeak" / "core" / "ui"
    for js_file in sorted(ui_dir.glob("*.js")):
        res = subprocess.run(
            [node, "--input-type=module", "--check"],
            input=js_file.read_text(encoding="utf-8"),
            text=True,
            capture_output=True,
        )
        assert res.returncode == 0, f"{js_file.name} syntax error:\n{res.stderr}"

    for js_file in sorted((ui_dir / "preview").glob("*.js")):
        res = subprocess.run([node, "--check", str(js_file)], text=True, capture_output=True)
        assert res.returncode == 0, f"{js_file.name} syntax error:\n{res.stderr}"

    screens_js = ui_dir / "screens.js"
    res = subprocess.run(
        [node, "-e", f'import({json.dumps(screens_js.as_uri())}).then(m => {{ if (typeof m.mountScreens !== "function") process.exit(1); }})'],
        text=True,
        capture_output=True,
    )
    assert res.returncode == 0, f"screens.js module load failed:\n{res.stderr}"


async def test_oidc_session_loads_index_ui_assets_and_api_endpoints(
    aiohttp_client, aiohttp_server, cfgdir, tmp_path, idp, monkeypatch
):
    """After OIDC callback redirects to /, the session loads index.html, UI scripts/CSS, and every initial API."""
    ctl = web.Application()

    async def ctl_status(_req: web.Request) -> web.Response:
        return web.json_response({"devices": {"voice-left": {"connected": True}}, "ha": True, "entities": 10, "screens": [], "uptime_s": 60})

    async def ctl_voices(_req: web.Request) -> web.Response:
        return web.json_response({"available": False, "active": False, "needed": 3, "phrases": [], "people": [], "enrolled": []})

    ctl.router.add_get("/status", ctl_status)
    ctl.router.add_get("/voices", ctl_voices)
    ctl_srv = await aiohttp_server(ctl)
    monkeypatch.setattr("homespeak.core.web.read_token", lambda: "tok")

    full_env = {
        "ADMIN_PASSWORD": "pw",
        "OIDC_ISSUER": idp.issuer,
        "OIDC_CLIENT_ID": idp.client_id,
        "OIDC_CLIENT_SECRET": idp.client_secret,
    }
    secrets = Secrets(tmp_path / "data" / "secrets.yaml", env=full_env)
    oidc_client = OIDCClient(OIDCConfig.from_env(env=full_env, secrets=secrets))
    sessions = Sessions(
        tmp_path / "data" / "core" / "session.key",
        lambda: secrets.get("ADMIN_PASSWORD"),
        allow_without_password=lambda: oidc_client.enabled,
    )
    core = Core(
        Store(cfgdir),
        secrets,
        sessions,
        control_url=str(ctl_srv.make_url("")).rstrip("/"),
        oidc=oidc_client,
    )
    c = await aiohttp_client(core.app())

    r = await c.get("/auth/oidc/login", allow_redirects=False)
    code, state = idp.issue_code(r.headers["Location"])
    r = await c.get(f"/auth/oidc/callback?{urlencode({'code': code, 'state': state})}", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/"

    # Root HTML and static UI assets
    idx = await c.get("/")
    assert idx.status == 200 and 'src="ui/app.js"' in await idx.text()
    for asset in ("/ui/app.js", "/ui/devices.js", "/ui/screens.js", "/ui/signin.js", "/ui/style.css"):
        ar = await c.get(asset)
        assert ar.status == 200, asset

    # All API endpoints the web UI loads on navigation
    me = await (await c.get("/api/me")).json()
    assert me["user"] == "alice" and me["csrf"]
    for ep in ("/api/agents", "/api/devices", "/api/ha/areas", "/api/ha/entities", "/api/screens", "/api/settings/secrets", "/api/settings/voices"):
        er = await c.get(ep)
        assert er.status == 200, ep


