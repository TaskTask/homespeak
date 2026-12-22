# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The direct Rivian provider (D49) on recorded fixtures only (tests/fixtures/rivian.json): nothing here reaches
Rivian. Sign-in with two-factor, the send, how each answer is read, the sealed per-car login in the secrets store,
and the page's car sign-in API."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import stat
from pathlib import Path

import pytest
import yaml
from aiohttp import web

from homespeak.core.auth import Sessions
from homespeak.core.secretstore import Secrets
from homespeak.core.store import Store
from homespeak.core.web import Core
from homespeak.importer import import_voice
from homespeak.voice.cars import login as car_login
from homespeak.voice.cars.base import (LIMITED, NO_VEHICLE, REJECTED, SIGNED_OUT, UNREACHABLE, Car, CarError,
                                       Destination)
from homespeak.voice.cars.garage import Garage
from homespeak.voice.cars.providers import PROVIDERS
from homespeak.voice.cars.rivian import GATEWAY, Rivian, SignInError, pick_vehicle
from homespeak.voice.travel.base import Point

ROOT = Path(__file__).parent.parent
FIX = json.loads((Path(__file__).parent / "fixtures" / "rivian.json").read_text())
CAR = Car("rivian", "rivian", "the Rivian", dry_run=False)
DEST = Destination("Maple Middle School", "100 Maple Ave, Faketown", Point(45.0181234567, -99.9812345678))


class Player:
    """Plays fixture answers in order and keeps what was sent. A name that is an exception is raised instead."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.sent: list[tuple[str, dict, dict]] = []

    async def __call__(self, url, headers, body):
        self.sent.append((url, dict(headers), body))
        a = self.answers.pop(0)
        if isinstance(a, BaseException):
            raise a
        return FIX[a]["status"], json.loads(json.dumps(FIX[a]["body"]))

    def ops(self):
        return [b["operationName"] for _, _, b in self.sent]


# ---------------------------------------------------------------------------------------------- sign-in
async def test_sign_in_with_two_factor_keeps_only_the_session_and_the_vehicles():
    p = Player("csrf", "login_mfa")
    r = Rivian(p)
    got = await r.sign_in("someone@example.com", "hunter2")
    pending = got["pending"]
    assert pending == {"csrf": "fake-csrf", "app_session": "fake-app-session", "email": "someone@example.com",
                       "otp_token": "fake-otp-token"}
    assert p.ops() == ["CreateCSRFToken", "Login"] and all(u == GATEWAY for u, _, _ in p.sent)
    _, h, body = p.sent[1]
    assert h["Csrf-Token"] == "fake-csrf" and h["A-Sess"] == "fake-app-session" and "U-Sess" not in h
    assert body["variables"] == {"email": "someone@example.com", "password": "hunter2"}
    assert h["dc-cid"].startswith("m-ios-")

    p.answers, p.sent = ["otp_ok", "user_info_one"], []
    login = await r.confirm(pending, "123456")
    assert p.ops() == ["LoginWithOTP", "getUserInfo"]
    assert p.sent[0][2]["variables"] == {"email": "someone@example.com", "otpCode": "123456",
                                         "otpToken": "fake-otp-token"}
    assert "loginWithOTP(" in p.sent[0][2]["query"]
    assert p.sent[1][1]["U-Sess"] == "fake-user-session" and "Csrf-Token" not in p.sent[1][1]
    assert login["user_session"] == "fake-user-session" and login["provider"] == "rivian"
    assert login["vehicles"] == [{"id": "fake-vehicle-1", "name": "Big Blue", "model": "2025 R1S"}]
    assert login["vehicle"] == "fake-vehicle-1"                       # the only one is chosen
    flat = json.dumps(login)
    assert "hunter2" not in flat and "someone@example.com" not in flat and "vin" not in flat.lower()


async def test_the_newer_code_step_and_several_vehicles():
    p = Player("otp_v1_gone", "otp_v2_ok", "user_info_two")
    login = await Rivian(p).confirm({"email": "e", "otp_token": "t", "csrf": "", "app_session": ""}, "1")
    assert p.ops() == ["LoginWithOTP", "LoginWithOTP", "getUserInfo"] and "loginWithOTPV2(" in p.sent[1][2]["query"]
    assert login["user_session"] == "fake-user-session-v2" and login["vehicle"] == ""
    assert [v["name"] for v in login["vehicles"]] == ["Big Blue", "Little Green"]


async def test_no_csrf_any_more_and_a_sign_in_without_two_factor():
    p = Player("csrf_gone", "login_direct", "user_info_one")
    got = await Rivian(p).sign_in("e", "pw")
    assert got["login"]["user_session"] == "fake-user-session" and not got["login"]["csrf"]
    assert "Csrf-Token" not in p.sent[1][1] and "A-Sess" not in p.sent[1][1]


@pytest.mark.parametrize("answers, kind", [
    (["csrf", "login_bad_password"], "bad_password"),
    (["csrf", "login_locked"], "locked"),
    (["csrf", "rate_limited"], "limited"),
    (["csrf", "server_error"], "changed"),
    ([OSError("down")], "unreachable"),
    (["csrf", asyncio.TimeoutError()], "unreachable"),
])
async def test_sign_in_failures(answers, kind):
    with pytest.raises(SignInError) as e:
        await Rivian(Player(*answers)).sign_in("e", "pw")
    assert e.value.kind == kind and "pw" not in str(e.value)


async def test_a_wrong_code_is_not_tried_twice():
    p = Player("otp_invalid")
    with pytest.raises(SignInError) as e:
        await Rivian(p).confirm({"email": "e", "otp_token": "t"}, "000000")
    assert e.value.kind == "bad_code" and len(p.sent) == 1


# ---------------------------------------------------------------------------------------------- send
LOGIN = {"provider": "rivian", "csrf": "fake-csrf", "app_session": "fake-app-session",
         "user_session": "fake-user-session", "vehicles": [{"id": "fake-vehicle-1", "name": "Big Blue"}],
         "vehicle": "fake-vehicle-1"}


async def test_send_is_the_coordinates_of_the_place_named():
    p = Player("send_ok")
    await Rivian(p).send(CAR, DEST, LOGIN)
    (url, h, body), = p.sent
    assert url == GATEWAY and body["operationName"] == "parseAndShareLocationToVehicle"
    assert body["variables"] == {"str": "45.018123,-99.981235", "vehicleId": "fake-vehicle-1", "requiresWakeup": True}
    assert h["U-Sess"] == "fake-user-session" and h["Csrf-Token"] == "fake-csrf" and h["A-Sess"] == "fake-app-session"
    assert "Maple" not in json.dumps(body)                       # the place's name and address stay home


@pytest.mark.parametrize("answer, kind", [
    ("send_refused", REJECTED), ("send_bad_input", REJECTED), ("unauthenticated", SIGNED_OUT),
    ("rate_limited", LIMITED), ("server_error", UNREACHABLE), (OSError("no route"), UNREACHABLE),
    (asyncio.TimeoutError(), UNREACHABLE),
])
async def test_send_failures(answer, kind):
    with pytest.raises(CarError) as e:
        await Rivian(Player(answer)).send(CAR, DEST, LOGIN)
    assert e.value.kind == kind
    assert "45.0" not in str(e.value) and "fake-user-session" not in str(e.value)


async def test_send_needs_a_session():
    p = Player()
    with pytest.raises(CarError) as e:
        await Rivian(p).send(CAR, DEST, {"vehicles": []})
    assert e.value.kind == SIGNED_OUT and not p.sent


def test_which_vehicle():
    two = {"vehicles": [{"id": "v1", "name": "Big Blue"}, {"id": "v2", "name": "Little Green"}]}
    assert pick_vehicle(CAR, {**two, "vehicle": "v2"}) == "v2"
    assert pick_vehicle(Car("r", "rivian", "x", vehicle="little green"), two) == "v2"
    assert pick_vehicle(Car("r", "rivian", "x", vehicle="v1"), two) == "v1"
    assert pick_vehicle(CAR, {"vehicles": [{"id": "only"}]}) == "only"
    assert pick_vehicle(Car("r", "rivian", "x", vehicle="raw-id"), {"vehicles": []}) == "raw-id"
    for car, login in ((CAR, two), (Car("r", "rivian", "x", vehicle="v9"), two), (CAR, {"vehicles": []})):
        with pytest.raises(CarError) as e:
            pick_vehicle(car, login)
        assert e.value.kind == NO_VEHICLE


# ---------------------------------------------------------------------------------------------- sealed logins
def test_a_login_is_sealed_and_bound_to_its_car(tmp_path):
    key = car_login.load_key(tmp_path, create=True, env={})
    assert stat.S_IMODE(os.stat(tmp_path / "secrets.key").st_mode) == 0o600
    assert car_login.load_key(tmp_path, env={}) == key
    name = car_login.secret_name("rivian")
    assert name == "CAR_LOGIN_RIVIAN" and car_login.secret_name("the r2") == "CAR_LOGIN_THE_R2"
    text = car_login.seal(key, name, LOGIN)
    assert text.startswith("hsl1:") and "fake-user-session" not in text
    assert car_login.unseal(key, name, text) == LOGIN
    with pytest.raises(car_login.LoginError):
        car_login.unseal(key, "CAR_LOGIN_R2", text)                # another car's login doesn't open
    with pytest.raises(car_login.LoginError):
        car_login.unseal(os.urandom(32), name, text)
    with pytest.raises(car_login.LoginError):
        car_login.unseal(key, name, "plain text")


def test_the_environment_key_wins(tmp_path):
    raw = os.urandom(32)
    env = {car_login.KEY_ENV: base64.urlsafe_b64encode(raw).decode().rstrip("=")}
    assert car_login.load_key(tmp_path, create=True, env=env) == raw and not (tmp_path / "secrets.key").exists()
    with pytest.raises(car_login.LoginError):
        car_login.load_key(tmp_path, env={car_login.KEY_ENV: "c2hvcnQ"})


def test_logins_in_the_secrets_store(tmp_path):
    secrets = Secrets(tmp_path / "secrets.yaml", env={})
    secrets.set("OPENROUTER_API_KEY", "sk-x")
    core_side = car_login.Logins(secrets.path, tmp_path, write=secrets.set, env={})
    voice_side = car_login.Logins(secrets.path, tmp_path, env={})
    assert voice_side.get("rivian") is None and car_login.load_key(tmp_path, env={}) is None
    core_side.put("rivian", LOGIN)
    stored = yaml.safe_load(secrets.path.read_text())
    assert stored["CAR_LOGIN_RIVIAN"].startswith("hsl1:") and "fake-user-session" not in secrets.path.read_text()
    assert voice_side.get("rivian") == LOGIN
    # never in a process's environment: the voice engine reads the file at each send
    assert secrets.child_env() == {"OPENROUTER_API_KEY": "sk-x"}
    assert "CAR_LOGIN_RIVIAN" not in secrets.status()
    with pytest.raises(RuntimeError):
        voice_side.put("rivian", LOGIN)
    with pytest.raises(KeyError):
        secrets.set("CAR_LOGIN_", "x")
    core_side.drop("rivian")
    assert voice_side.get("rivian") is None


async def test_the_garage_sends_with_the_cars_own_login(tmp_path):
    secrets = Secrets(tmp_path / "secrets.yaml", env={})
    logins = car_login.Logins(secrets.path, tmp_path, write=secrets.set, env={})
    p = Player("send_ok")
    garage = Garage(car_login.Logins(secrets.path, tmp_path, env={}), {"rivian": Rivian(p)})
    with pytest.raises(CarError) as e:
        await garage.send(CAR, DEST)
    assert e.value.kind == SIGNED_OUT and not p.sent
    logins.put("rivian", LOGIN)
    await garage.send(CAR, DEST)
    assert p.sent[0][1]["U-Sess"] == "fake-user-session"
    (tmp_path / "secrets.key").write_bytes(os.urandom(32))         # the key changed: sign in again
    with pytest.raises(CarError) as e:
        await garage.send(CAR, DEST)
    assert e.value.kind == SIGNED_OUT and len(p.sent) == 1


def test_the_real_provider_list_has_no_test_transport():
    from homespeak.voice.cars.rivian import http_post
    assert PROVIDERS["rivian"].api.post is http_post


# ---------------------------------------------------------------------------------------------- the page's API
H = {"X-Homespeak": "1"}


@pytest.fixture
async def page(tmp_path, aiohttp_client, monkeypatch):
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path / "data"))
    monkeypatch.delenv(car_login.KEY_ENV, raising=False)
    cfg = tmp_path / "config"
    import_voice(ROOT / "evals" / "house", cfg, env={"HA_URL": "http://x:8123"})
    voice = cfg / "voice" / "voice.yaml"
    voice.write_text(voice.read_text() + "\ncars:\n  vehicles:\n    rivian: { provider: rivian, say: the Rivian }\n")
    monkeypatch.setattr("homespeak.core.web.read_token", lambda: "tok")
    secrets = Secrets(tmp_path / "data" / "secrets.yaml", env={"ADMIN_PASSWORD": "pw"})
    core = Core(Store(cfg), secrets, Sessions(tmp_path / "data" / "key", lambda: secrets.get("ADMIN_PASSWORD")),
                control_url="http://127.0.0.1:9", screens_url="http://127.0.0.1:9")
    player = Player()
    monkeypatch.setattr(PROVIDERS["rivian"].api, "post", player)
    c = await aiohttp_client(core.app())
    r = await c.post("/api/login", json={"password": "pw"}, headers=H)
    c.h = {**H, "X-CSRF-Token": (await r.json())["csrf"]}
    c.player, c.secrets, c.data = player, secrets, tmp_path / "data"
    return c


async def test_signing_a_car_in_from_the_page(page, caplog):
    rows = (await (await page.get("/api/settings/cars", headers=page.h)).json())["cars"]
    assert rows == [{"key": "rivian", "say": "the Rivian", "provider": "rivian", "label": "Rivian", "dry_run": True,
                     "signed_in": False, "code_needed": False}]
    page.player.answers = ["csrf", "login_mfa"]
    r = await page.post("/api/settings/cars/rivian/sign-in", json={"email": "someone@example.com", "password": "pw1"},
                        headers=page.h)
    assert (await r.json()) == {"ok": True, "code_needed": True}
    assert (await (await page.get("/api/settings/cars", headers=page.h)).json())["cars"][0]["code_needed"]
    page.player.answers = ["otp_ok", "user_info_two"]
    r = await page.post("/api/settings/cars/rivian/code", json={"code": "123456"}, headers=page.h)
    body = await r.json()
    assert body["ok"] and body["vehicle"] == "" and len(body["vehicles"]) == 2
    text = (page.data / "secrets.yaml").read_text()
    assert "CAR_LOGIN_RIVIAN: hsl1:" in text and "fake-user-session" not in text and "pw1" not in text
    r = await page.put("/api/settings/cars/rivian/vehicle", json={"vehicle": "nope"}, headers=page.h)
    assert r.status == 400
    r = await page.put("/api/settings/cars/rivian/vehicle", json={"vehicle": "fake-vehicle-2"}, headers=page.h)
    assert (await r.json())["vehicle"] == "fake-vehicle-2"
    row = (await (await page.get("/api/settings/cars", headers=page.h)).json())["cars"][0]
    assert row["signed_in"] and row["vehicle"] == "fake-vehicle-2" and "user_session" not in json.dumps(row)
    # the voice engine's side opens it
    login = car_login.Logins(page.data / "secrets.yaml", page.data, env={}).get("rivian")
    assert login["vehicle"] == "fake-vehicle-2" and login["user_session"] == "fake-user-session"
    assert "someone@example.com" not in caplog.text and "pw1" not in caplog.text
    r = await page.delete("/api/settings/cars/rivian/sign-in", headers=page.h)
    assert (await r.json())["ok"] and "CAR_LOGIN_RIVIAN" not in (page.data / "secrets.yaml").read_text()


async def test_page_sign_in_failures_and_limits(page):
    r = await page.post("/api/settings/cars/rivian/code", json={"code": "1"}, headers=page.h)
    assert r.status == 409
    r = await page.post("/api/settings/cars/tesla/sign-in", json={"email": "e", "password": "p"}, headers=page.h)
    assert r.status == 404
    page.player.answers = ["csrf", "login_bad_password"]
    r = await page.post("/api/settings/cars/rivian/sign-in", json={"email": "e", "password": "p"}, headers=page.h)
    assert r.status == 422 and "didn't accept" in (await r.json())["error"]
    page.player.answers = ["csrf", "login_mfa", "otp_invalid"]
    await page.post("/api/settings/cars/rivian/sign-in", json={"email": "e", "password": "p"}, headers=page.h)
    r = await page.post("/api/settings/cars/rivian/code", json={"code": "0"}, headers=page.h)
    assert r.status == 422 and "code didn't work" in (await r.json())["error"]
    r = await page.post("/api/settings/cars/rivian/code", json={"code": "0"}, headers=page.h)
    assert r.status == 409                                          # a used sign-in can't be tried again
    page.player.answers = ["csrf", "login_bad_password"] * 3
    for _ in range(3):
        await page.post("/api/settings/cars/rivian/sign-in", json={"email": "e", "password": "p"}, headers=page.h)
    r = await page.post("/api/settings/cars/rivian/sign-in", json={"email": "e", "password": "p"}, headers=page.h)
    assert r.status == 429 and not page.player.answers
    assert "CAR_LOGIN" not in ((page.data / "secrets.yaml").read_text()
                               if (page.data / "secrets.yaml").exists() else "")


async def test_an_api_token_cant_reach_car_logins(page):
    page.secrets.set("API_TOKENS", "")
    r = await page.get("/api/settings/cars", headers={**H, "Authorization": "Bearer nope"})
    assert r.status in (401, 403)
