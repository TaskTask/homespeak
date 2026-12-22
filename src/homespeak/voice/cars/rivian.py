# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Rivian, through Rivian's own API, directly (D49): the GraphQL gateway the Rivian app uses. Never through Home
Assistant (D42; the bretterer/home-assistant-rivian path this module used to build is retired).

Rivian publishes no API. The operations and fields here are the ones the open-source client the Home Assistant
integration is built on uses (bretterer/rivian-python-client, MIT, read Dec 21 2026; no code taken from it): they
are unchecked against Rivian until the owner's first sign-in, and the tests run only on recorded fixtures
(tests/fixtures/rivian/). Nothing here is called with `dry_run` on.

Sign-in (core, from the web page): `CreateCSRFToken` (a CSRF token and an app session; carried on without them if
Rivian no longer issues them), `Login` (email and password) which, with two-factor authentication, answers with an
`otpToken`, then `loginWithOTP` (or `loginWithOTPV2`, the newer apps' name) with the code Rivian sent. The answer is
a user session token; `getUserInfo` then lists the account's vehicles. The login kept for the car (sealed, login.py)
is the session tokens and the vehicles' ids and names: never the password, and never the VIN.

Send: `parseAndShareLocationToVehicle` with the coordinates of the place the tool found and said aloud, as
"lat,lon" text (Rivian parses it as coordinates, not as a search, so the car gets the place that was named), and
`requiresWakeup` so a sleeping car still gets it. `publishResponse.result` 0 is accepted. The car starts navigating
there, or adds it as a stop if it is already navigating. Only the signed-in account is needed, not a phone key."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Awaitable, Callable

from .base import LIMITED, NO_VEHICLE, REJECTED, SIGNED_OUT, UNREACHABLE, Car, CarError, Destination

log = logging.getLogger(__name__)

GATEWAY = "https://rivian.com/api/gql/gateway/graphql"
TIMEOUT_S = 10.0
BASE_HEADERS = {
    "User-Agent": "RivianApp/707 CFNetwork/1237 Darwin/20.4.0",
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Apollographql-Client-Name": "com.rivian.ios.consumer-apollo-ios",
}

CSRF = "mutation CreateCSRFToken { createCsrfToken { __typename csrfToken appSessionToken } }"
LOGIN = ("mutation Login($email: String!, $password: String!) { login(email: $email, password: $password) { "
         "__typename ... on MobileLoginResponse { userSessionToken } ... on MobileMFALoginResponse { otpToken } } }")
OTP_FIELDS = ("loginWithOTP", "loginWithOTPV2")          # tried in order, the next only if Rivian lacks the first
OTP = ("mutation LoginWithOTP($email: String!, $otpCode: String!, $otpToken: String!) { "
       "{field}(email: $email, otpCode: $otpCode, otpToken: $otpToken) { __typename "
       "... on MobileLoginResponse { userSessionToken } } }")
VEHICLES = ("query getUserInfo { currentUser { __typename id vehicles { id name vehicle { __typename model "
            "modelYear } } } }")
SEND = ("mutation parseAndShareLocationToVehicle($str: String!, $vehicleId: String!, $requiresWakeup: Boolean) { "
        "parseAndShareLocationToVehicle(str: $str, vehicleId: $vehicleId, requiresWakeup: $requiresWakeup) { "
        "__typename publishResponse { __typename result } } }")

# (status, the JSON answer or None) for a POST of `body` to `url`. Raises OSError/asyncio.TimeoutError when there is
# no answer. Tests pass one that plays recorded fixtures.
Post = Callable[[str, dict[str, str], dict[str, Any]], Awaitable[tuple[int, Any]]]


async def http_post(url: str, headers: dict[str, str], body: dict[str, Any]) -> tuple[int, Any]:
    import aiohttp
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_S)) as s:
            async with s.post(url, json=body, headers=headers) as r:
                try:
                    return r.status, await r.json(content_type=None)
                except ValueError:
                    return r.status, None
    except aiohttp.ClientError as e:
        raise OSError(type(e).__name__) from None


class SignInError(Exception):
    """Why a sign-in didn't work, safe to show on the page (no account details). kind: bad_password, bad_code,
    locked, limited, unreachable, changed (Rivian's API no longer matches this code)."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


class _Answer(Exception):
    """A GraphQL error answer: Rivian's code and reason (never the message, which can hold account details)."""

    def __init__(self, status: int, code: str, reason: str):
        super().__init__(f"{status} {code} {reason}".strip())
        self.status, self.code, self.reason = status, code, reason


def _headers(tokens: dict[str, Any], csrf: bool = True, session: bool = True) -> dict[str, str]:
    h = {**BASE_HEADERS, "dc-cid": f"m-ios-{uuid.uuid4()}"}
    if csrf and tokens.get("csrf"):
        h["Csrf-Token"] = str(tokens["csrf"])
    if tokens.get("app_session"):
        h["A-Sess"] = str(tokens["app_session"])
    if session and tokens.get("user_session"):
        h["U-Sess"] = str(tokens["user_session"])
    return h


class RivianAPI:
    def __init__(self, post: Post | None = None):
        self.post = post or http_post

    async def _gql(self, op: str, query: str, variables: dict[str, Any] | None,
                   headers: dict[str, str]) -> dict[str, Any]:
        """The answer's `data`. Raises _Answer for a GraphQL error or an HTTP error status, OSError or
        asyncio.TimeoutError for no answer."""
        body = {"operationName": op, "query": query, "variables": variables}
        status, js = await asyncio.wait_for(self.post(GATEWAY, headers, body), TIMEOUT_S + 2)
        if not isinstance(js, dict):
            raise _Answer(status, "NOT_JSON", "")
        for err in js.get("errors") or []:
            ext = (err or {}).get("extensions") or {}
            raise _Answer(status, str(ext.get("code") or "ERROR"), str(ext.get("reason") or ""))
        if status >= 400:
            raise _Answer(status, "HTTP", "")
        return js.get("data") or {}

    # ------------------------------------------------------------------ sign-in (core only)
    async def sign_in(self, email: str, password: str) -> dict[str, Any]:
        """{"login": tokens} when Rivian signs in at once, else {"pending": what the code step needs} (two-factor:
        Rivian has sent a code). Raises SignInError."""
        tokens: dict[str, Any] = {"csrf": "", "app_session": ""}
        try:
            try:
                d = (await self._gql("CreateCSRFToken", CSRF, None, _headers({}))).get("createCsrfToken") or {}
                tokens = {"csrf": str(d.get("csrfToken") or ""), "app_session": str(d.get("appSessionToken") or "")}
            except _Answer as e:
                if e.code != "GRAPHQL_VALIDATION_FAILED":
                    raise
                log.info("rivian: no CSRF token any more; signing in without one")
            d = (await self._gql("Login", LOGIN, {"email": email, "password": password},
                                 _headers(tokens, session=False))).get("login") or {}
        except _Answer as e:
            raise SignInError(_sign_in_kind(e, "bad_password")) from None
        except (OSError, asyncio.TimeoutError):
            raise SignInError("unreachable") from None
        if d.get("otpToken"):
            return {"pending": {**tokens, "email": email, "otp_token": str(d["otpToken"])}}
        if not d.get("userSessionToken"):
            raise SignInError("changed")
        return {"login": {**tokens, "user_session": str(d["userSessionToken"])}}

    async def confirm(self, pending: dict[str, Any], code: str) -> dict[str, Any]:
        """The two-factor step: the tokens once Rivian takes the code. Raises SignInError."""
        variables = {"email": pending["email"], "otpCode": code, "otpToken": pending["otp_token"]}
        for field in OTP_FIELDS:
            try:
                d = (await self._gql("LoginWithOTP", OTP.replace("{field}", field), variables,
                                     _headers(pending, session=False))).get(field) or {}
            except _Answer as e:
                if e.code == "GRAPHQL_VALIDATION_FAILED" and field != OTP_FIELDS[-1]:
                    continue                    # Rivian refused the query itself, so the code wasn't used
                raise SignInError(_sign_in_kind(e, "bad_code")) from None
            except (OSError, asyncio.TimeoutError):
                raise SignInError("unreachable") from None
            if not d.get("userSessionToken"):
                raise SignInError("changed")
            return {"csrf": pending.get("csrf", ""), "app_session": pending.get("app_session", ""),
                    "user_session": str(d["userSessionToken"])}
        raise SignInError("changed")

    async def vehicles(self, tokens: dict[str, Any]) -> list[dict[str, str]]:
        """The account's vehicles: [{id, name, model}] (no VIN). Raises SignInError."""
        try:
            d = await self._gql("getUserInfo", VEHICLES, None, _headers(tokens, csrf=False))
        except _Answer as e:
            raise SignInError(_sign_in_kind(e, "bad_password")) from None
        except (OSError, asyncio.TimeoutError):
            raise SignInError("unreachable") from None
        out = []
        for v in ((d.get("currentUser") or {}).get("vehicles") or []):
            if not isinstance(v, dict) or not v.get("id"):
                continue
            about = v.get("vehicle") or {}
            model = " ".join(str(x) for x in (about.get("modelYear"), about.get("model")) if x)
            out.append({"id": str(v["id"]), "name": str(v.get("name") or ""), "model": model})
        return out

    # ------------------------------------------------------------------ send (the voice engine)
    async def send_location(self, tokens: dict[str, Any], vehicle_id: str, lat: float, lon: float) -> None:
        """Raises CarError."""
        variables = {"str": f"{lat:.6f},{lon:.6f}", "vehicleId": vehicle_id, "requiresWakeup": True}
        try:
            d = await self._gql("parseAndShareLocationToVehicle", SEND, variables, _headers(tokens))
        except _Answer as e:
            raise CarError(_send_kind(e), f"{e.code} {e.reason}".strip()) from None
        except (OSError, asyncio.TimeoutError) as e:
            raise CarError(UNREACHABLE, type(e).__name__) from None
        result = ((d.get("parseAndShareLocationToVehicle") or {}).get("publishResponse") or {}).get("result")
        if result != 0:
            raise CarError(REJECTED, f"result {result!r}")


def _sign_in_kind(e: _Answer, unauthenticated: str) -> str:
    if (e.code, e.reason) in (("BAD_USER_INPUT", "INVALID_OTP"), ("UNAUTHENTICATED", "OTP_TOKEN_EXPIRED")):
        return "bad_code"
    if e.code in ("BAD_CURRENT_PASSWORD", "UNAUTHENTICATED") or e.status in (401, 403):
        return unauthenticated
    if e.code == "SESSION_MANAGER_ERROR":
        return "locked"
    if e.code == "RATE_LIMIT" or e.status == 429:
        return "limited"
    if e.code in ("GRAPHQL_VALIDATION_FAILED", "NOT_JSON") or (e.code, e.reason) == ("NOT_FOUND", "INVALID_CLIENT"):
        return "changed"
    return "unreachable"


def _send_kind(e: _Answer) -> str:
    if e.code == "UNAUTHENTICATED" or e.status in (401, 403):
        return SIGNED_OUT
    if e.code == "RATE_LIMIT" or e.status == 429:
        return LIMITED
    if e.code in ("BAD_REQUEST_ERROR", "BAD_USER_INPUT", "DATA_ERROR"):
        return REJECTED
    return UNREACHABLE


def pick_vehicle(car: Car, login: dict[str, Any]) -> str:
    """The vehicle id to send to: the car's `vehicle:` (an id or a name from the login), else the one chosen at
    sign-in, else the account's only vehicle. Raises CarError(NO_VEHICLE)."""
    vehicles = [v for v in login.get("vehicles") or [] if isinstance(v, dict) and v.get("id")]
    if car.vehicle:
        want = car.vehicle.strip().lower()
        for v in vehicles:
            if want in (str(v["id"]).lower(), str(v.get("name") or "").strip().lower()):
                return str(v["id"])
        if vehicles:
            raise CarError(NO_VEHICLE, "the car's vehicle: isn't on the signed-in account")
        return car.vehicle.strip()
    if login.get("vehicle"):
        return str(login["vehicle"])
    if len(vehicles) == 1:
        return str(vehicles[0]["id"])
    raise CarError(NO_VEHICLE, f"the account has {len(vehicles)} vehicles and none is chosen")


class Rivian:
    name = "rivian"
    label = "Rivian"

    def __init__(self, post: Post | None = None):
        self.api = RivianAPI(post)

    async def send(self, car: Car, dest: Destination, login: dict[str, Any]) -> None:
        if not login.get("user_session"):
            raise CarError(SIGNED_OUT, "no session in the login")
        vehicle = pick_vehicle(car, login)
        await self.api.send_location(login, vehicle, dest.point.lat, dest.point.lon)

    async def sign_in(self, email: str, password: str) -> dict[str, Any]:
        """{"pending": …} (a code was sent) or {"login": …} (signed in, vehicles listed)."""
        out = await self.api.sign_in(email, password)
        if "login" in out:
            out["login"] = await self._finish(out["login"])
        return out

    async def confirm(self, pending: dict[str, Any], code: str) -> dict[str, Any]:
        return await self._finish(await self.api.confirm(pending, code))

    async def _finish(self, tokens: dict[str, Any]) -> dict[str, Any]:
        vehicles = await self.api.vehicles(tokens)
        return {"provider": self.name, **tokens, "vehicles": vehicles,
                "vehicle": vehicles[0]["id"] if len(vehicles) == 1 else "", "signed_in": int(time.time())}
