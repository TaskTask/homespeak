# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Firmware updates from the Devices page (docs/plans/firmware-updates.md step 3): the voice engine's offer relay
(voice/firmware.py) and core's one-at-a-time jobs with Ryan's approval (core/firmware_updates.py)."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from homespeak.core.firmware_updates import FirmwareUpdates, UpdateRefused
from homespeak.core.web import TOKEN_DENIED, firmware_by_token
from homespeak.voice.firmware import OFFER_TTL_S, FirmwareOfferError, FirmwareRelay, blocker

IMAGE = b"\xe9NSBOARD=sunton-4.3;NSAPPROLLBACK=1;1a2b3c4" + bytes(1000)
SHA = hashlib.sha256(IMAGE).hexdigest()


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


# ------------------------------------------------------------------ the voice engine's relay
async def test_offer_sends_the_signed_manifest_and_tracks_the_device(tmp_path):
    sent = []

    async def send(kind, name, m):
        sent.append((kind, name, m))
        return name == "nightstand-d1b804"
    clock = Clock()
    relay = FirmwareRelay(send, clock=clock)
    img = tmp_path / "x.bin"
    img.write_bytes(IMAGE)
    with pytest.raises(FirmwareOfferError, match="sha256"):
        await relay.offer("screen", "nightstand-d1b804", img, "0" * 64, len(IMAGE), "1a2b3c4", "sunton-4.3", "std",
                          b"{}", "c2ln")
    with pytest.raises(FirmwareOfferError, match="isn't connected"):
        await relay.offer("screen", "other", img, SHA, len(IMAGE), "1a2b3c4", "sunton-4.3", "std", b"{}", "c2ln")
    o = await relay.offer("screen", "nightstand-d1b804", img, SHA, len(IMAGE), "1a2b3c4", "sunton-4.3", "std",
                          b'{"schema":1}', "c2ln")
    kind, name, m = sent[-1]
    assert m["t"] == "fw.offer" and m["path"] == f"/v1/firmware/{o.id}.bin" and m["sha256"] == SHA
    assert base64.b64decode(m["manifest"]) == b'{"schema":1}' and m["sig"] == "c2ln"
    with pytest.raises(FirmwareOfferError, match="already"):
        await relay.offer("screen", "nightstand-d1b804", img, SHA, len(IMAGE), "1a2b3c4", "sunton-4.3", "std", b"{}", "c2ln")
    assert relay.for_download(o.id) is o and relay.for_download("../etc/passwd") is None

    assert relay.on_message("screen", "nightstand-d1b804", {"t": "fw.progress", "id": o.id, "pct": 40})
    assert o.state == "downloading" and o.pct == 40
    relay.on_message("screen", "someone-else", {"t": "fw.result", "id": o.id, "ok": False, "error": "x"})
    assert o.state == "downloading"                       # another device can't speak for this offer
    relay.on_message("screen", "nightstand-d1b804", {"t": "fw.result", "id": o.id, "ok": True})
    assert o.state == "written" and relay.for_download(o.id) is None
    relay.on_message("screen", "nightstand-d1b804", {"t": "fw.state", "fw": "1a2b3c4", "ota": "pending"})
    assert relay.states["screen nightstand-d1b804"]["ota"] == "pending"
    assert not relay.on_message("screen", "nightstand-d1b804", {"t": "tap_listen"})


async def test_an_offer_expires_and_a_turn_cancels_it(tmp_path):
    sent = []

    async def send(kind, name, m):
        sent.append(m)
        return True
    clock = Clock()
    relay = FirmwareRelay(send, clock=clock)
    img = tmp_path / "x.bin"
    img.write_bytes(IMAGE)
    o = await relay.offer("voice", "satellite1-d1b804", img, SHA, len(IMAGE), "satellite1-1a2b3c4", "satellite1",
                          "std", b"{}", "c2ln")
    clock.t += 16 * 60
    assert relay.for_download(o.id) is None
    clock.t -= 16 * 60
    await relay.turn_started("satellite1-d1b804")
    assert o.state == "cancelled" and sent[-1] == {"t": "fw.cancel", "id": o.id}
    s = await relay.offer("screen", "nightstand-d1b804", img, SHA, len(IMAGE), "1a2b3c4", "sunton-4.3", "std", b"{}", "c")
    await relay.turn_started("voice_dev", screen="nightstand-d1b804")       # the screen's satellite: its screen stops
    assert s.state == "cancelled"


def _hub(turn=None, ringing=(), running=(), playing=False, screen_sat="voice_dev"):
    sat = SimpleNamespace(turn=turn)
    timers = SimpleNamespace(ringing=lambda d: list(ringing), running=lambda d: list(running))
    sounds = SimpleNamespace(dev=lambda d: SimpleNamespace(playing=playing))
    return SimpleNamespace(satellites={"voice_dev": sat}, screens={"nightstand-d1b804": SimpleNamespace(satellite=screen_sat)},
                           services=SimpleNamespace(timers=timers, sounds=sounds), turn_ended_at={})


def test_blocker_says_why_a_device_must_wait():
    now = 10_000.0
    assert blocker(_hub(), "screen", "nightstand-d1b804", now) == ""
    assert blocker(_hub(), "screen", "gone", now) == "not connected"
    assert "turn" in blocker(_hub(turn=object()), "screen", "nightstand-d1b804", now)
    assert "ringing" in blocker(_hub(ringing=[1]), "voice", "voice_dev", now)
    assert "15 minutes" in blocker(_hub(running=[SimpleNamespace(ends_at=now + 600)]), "voice", "voice_dev", now)
    assert blocker(_hub(running=[SimpleNamespace(ends_at=now + 3600)]), "voice", "voice_dev", now) == ""
    assert "sleep sound" in blocker(_hub(playing=True), "screen", "nightstand-d1b804", now)
    assert blocker(_hub(screen_sat=None, playing=True), "screen", "nightstand-d1b804", now) == ""   # no satellite


# ------------------------------------------------------------------ core's jobs
class FakeFeed:
    def __init__(self, root: Path):
        self.root = root
        self.image = {"board": "sunton-4.3", "variant": "std", "version": "1a2b3c4", "sha256": SHA,
                      "size": len(IMAGE), "app_rollback": True, "manifest_raw": "e30=", "sig": "c2ln", "url": "u"}

    def _images(self, board, variant):
        return [self.image] if (board, variant) == ("sunton-4.3", "std") else []

    async def fetch_image(self, image):
        p = self.root / "img.bin"
        p.write_bytes(IMAGE)
        return p


class Engines:
    """The voice and screen engines as core sees them."""

    def __init__(self):
        self.blocker = ""
        self.offers: dict = {}
        self.states: dict = {}
        self.screen = {"name": "nightstand-d1b804", "online": True, "firmware": "9a567cc", "doorbell": False}
        self.doorbell_at = None
        self.calls: list = []
        self.voice_down = False
        self.lose_offer_answer = False

    async def control(self, method, path, body):
        self.calls.append((path, body))
        if path == "/firmware/offer":
            if self.blocker:
                return {"ok": False, "busy": self.blocker}
            if "o1" not in self.offers or self.offers["o1"].get("job") != body.get("job"):
                self.offers["o1"] = {"id": "o1", "state": "offered", "pct": 0, "updated": 1000.0, "job": body.get("job")}
            if self.lose_offer_answer:
                self.lose_offer_answer = False
                return None
            return {"ok": True, "offer": self.offers["o1"]}
        if path == "/firmware/cancel":
            o = self.offers[body["id"]]
            if o["state"] not in ("offered", "downloading"):
                return {"ok": False}
            o["state"] = "cancelled"
            return {"ok": True}
        return None

    async def voice(self):
        if self.voice_down:
            return None
        return {"devices": {}, "firmware": {"offers": self.offers, "states": self.states,
                                            "blockers": {"screen nightstand-d1b804": self.blocker}}}

    async def screens(self):
        return {"screens": [self.screen], "doorbell_at": self.doorbell_at}


def _dev(updates=True, state="update_available", live=True, **settings):
    return {"id": "nightstand-d1b804", "firmware_settings": {"updates": updates, **settings},
            "firmware": {"state": state, "live": live, "board": "sunton-4.3", "variant": "std", "running": "9a567cc",
                         "newest": {"version": "1a2b3c4"}, "link": {"kind": "screen", "name": "nightstand-d1b804"}}}


@pytest.fixture
def jobs(tmp_path):
    eng = Engines()
    clock = Clock()
    u = FirmwareUpdates(tmp_path, FakeFeed(tmp_path), eng.control, eng.voice, eng.screens, clock=clock)
    return u, eng, clock


async def test_only_ryan_and_only_by_the_rules(jobs):
    u, eng, clock = jobs
    with pytest.raises(UpdateRefused, match="off"):
        await u.approve(_dev(updates=False), "1a2b3c4", "api:agent")   # a token is held to the same rules (D133)
    with pytest.raises(UpdateRefused, match="off"):
        await u.approve(_dev(updates=False), "1a2b3c4", "ryan")
    with pytest.raises(UpdateRefused, match="signed in"):
        await u.approve(_dev(), "1a2b3c4", "")   # nobody: not an agent's or the updater's own call
    with pytest.raises(UpdateRefused, match="newest"):
        await u.approve(_dev(), "0000000", "ryan")
    with pytest.raises(UpdateRefused, match="no newer"):
        await u.approve(_dev(state="up_to_date"), "1a2b3c4", "ryan")
    # a `locked` left in a device's settings from before D107 changes nothing: no name to type, no flag on the job
    job = await u.approve(_dev(locked=True), "1a2b3c4", "ryan")
    assert job["state"] == "waiting" and "locked" not in job and job["approved_by"] == "ryan"
    assert "locked" not in u.public(job)
    other = {**_dev(), "id": "voice-office"}
    with pytest.raises(UpdateRefused, match="one device at a time"):
        await u.approve(other, "1a2b3c4", "ryan")
    assert eng.calls == []                     # nothing offered before the next tick


async def test_an_api_token_can_approve_an_update_and_is_named_on_the_job(jobs):
    u, eng, clock = jobs
    job = await u.approve(_dev(), "1a2b3c4", "api:agent")
    assert job["state"] == "waiting" and job["approved_by"] == "api:agent"


def test_only_a_whole_api_token_and_only_to_start_an_update_or_set_updates():
    """D133: a whole-API token may POST /api/firmware/update and PUT /api/firmware/settings; stopping and checking
    stay a person's, and a scoped token never gets past TOKEN_DENIED there."""
    for p in ("/api/firmware/update", "/api/firmware/settings", "/api/firmware/jobs/x/cancel", "/api/firmware/check"):
        assert p.startswith(TOKEN_DENIED)
    assert not "/api/firmware".startswith(TOKEN_DENIED)
    assert firmware_by_token({"*"}, "POST", "/api/firmware/update")
    assert firmware_by_token({"*"}, "PUT", "/api/firmware/settings")
    assert not firmware_by_token({"*"}, "GET", "/api/firmware/update")
    assert not firmware_by_token({"*"}, "POST", "/api/firmware/settings")
    assert not firmware_by_token({"*"}, "PUT", "/api/firmware/update")
    for p in ("/api/firmware/jobs/x/cancel", "/api/firmware/check", "/api/firmware/update/x",
              "/api/firmware/settings/x"):
        assert not firmware_by_token({"*"}, "POST", p), p
        assert not firmware_by_token({"*"}, "PUT", p), p
    for scopes in ({"screens"}, {"agents"}, {"events"}, {"timers"}, {"conversations"}, set(),
                   {"screens", "agents", "events", "timers", "conversations"}):
        assert not firmware_by_token(scopes, "POST", "/api/firmware/update"), scopes
        assert not firmware_by_token(scopes, "PUT", "/api/firmware/settings"), scopes


async def test_the_update_endpoint_through_the_guard(tmp_path, monkeypatch, aiohttp_client):
    """The whole way through core's guard: a whole-API token starts an update (named on it), a scoped token, no
    sign-in and a bad token don't, and the other /api/firmware/ paths still refuse every token."""
    from homespeak.core.auth import Sessions
    from homespeak.core.secretstore import Secrets
    from homespeak.core.store import Store
    from homespeak.core.web import Core
    from homespeak.voice.auth import hash_token
    import shutil

    shutil.copytree(Path(__file__).resolve().parents[1] / "config.example", tmp_path / "config")
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path / "data"))
    whole, scoped = "whole-api-token-for-tests-0123456", "screens-token-for-tests-0123456"
    secrets = Secrets(tmp_path / "data" / "secrets.yaml", env={
        "ADMIN_PASSWORD": "pw", "API_TOKENS": f"ci={hash_token(whole)},panel={hash_token(scoped)}:screens"})
    core = Core(Store(tmp_path / "config"), secrets, Sessions(tmp_path / "data" / "key", lambda: "pw"),
                control_url="http://127.0.0.1:9", screens_url="http://127.0.0.1:9")
    approvals = []

    class Updates:
        async def approve(self, dev, version, who):
            approvals.append((dev["id"], version, who))
            return {"id": "j1", "device": dev["id"], "approved_by": who}

        def public(self, job):
            return job

    async def same(d):
        return d

    async def empty():
        return {}
    core.updates = Updates()
    monkeypatch.setattr(core, "_device_or_404", lambda d: {"id": d})
    monkeypatch.setattr(core, "_enrich_device", lambda row, v, s: row)
    monkeypatch.setattr(core, "_with_caps", lambda d: d)
    monkeypatch.setattr(core, "_with_firmware", same)
    monkeypatch.setattr(core, "voice_status", empty)
    monkeypatch.setattr(core, "screens_status", empty)
    api = await aiohttp_client(core.app())
    body = {"device": "voice-left", "version": "1a2b3c4"}

    r = await api.post("/api/firmware/update", json=body, headers={"Authorization": f"Bearer {whole}"})
    assert r.status == 200 and (await r.json())["job"]["approved_by"] == "api:ci"
    assert approvals == [("voice-left", "1a2b3c4", "api:ci")]
    r = await api.post("/api/firmware/update", json=body, headers={"Authorization": f"Bearer {scoped}"})
    assert r.status == 403
    r = await api.post("/api/firmware/update", json=body, headers={"Authorization": "Bearer not-a-token"})
    assert r.status == 401
    r = await api.post("/api/firmware/update", json=body, headers={"X-Homespeak": "1"})
    assert r.status == 401                                     # no sign-in: nobody unauthenticated starts one
    for method, path in (("POST", "/api/firmware/jobs/j1/cancel"), ("POST", "/api/firmware/check")):
        r = await api.request(method, path, json=body, headers={"Authorization": f"Bearer {whole}"})
        assert r.status == 403, path
    assert len(approvals) == 1


async def test_a_whole_api_token_turns_updates_back_on_after_a_move(tmp_path, monkeypatch, aiohttp_client):
    """D133 as amended (Dec 28 2026): a move to other hardware still turns a device's updates off, and a whole-API
    token turns them on again with PUT /api/firmware/settings, the Devices page's own call, named on the save. A
    scoped token, a bad token and no sign-in can't; a whole-API token can turn them off too."""
    from homespeak.core.auth import Sessions
    from homespeak.core.secretstore import Secrets
    from homespeak.core.store import DEVICES_FILE, Store
    from homespeak.core.web import Core
    from homespeak.voice.auth import hash_token
    import shutil

    shutil.copytree(Path(__file__).resolve().parents[1] / "config.example", tmp_path / "config")
    (tmp_path / "config" / "devices.yaml").write_text(
        "devices:\n  voice-left: { capabilities: [voice], room: bedroom }\n")
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path / "data"))
    whole, scoped = "whole-api-token-for-tests-0123456", "agents-token-for-tests-0123456"
    secrets = Secrets(tmp_path / "data" / "secrets.yaml", env={
        "ADMIN_PASSWORD": "pw", "API_TOKENS": f"ci={hash_token(whole)},helper={hash_token(scoped)}:agents"})
    st = Store(tmp_path / "config")
    core = Core(st, secrets, Sessions(tmp_path / "data" / "key", lambda: "pw"),
                control_url="http://127.0.0.1:9", screens_url="http://127.0.0.1:9")
    api = await aiohttp_client(core.app())

    def updates():
        return next(r for r in st.logical_devices() if r["id"] == "voice-left")["firmware_settings"]

    st.set_device_firmware("voice-left", "ryan", updates=True)
    st.save_device("voice-left", {"voice": {"enabled": True, "id": "voice-elsewhere"}}, "api:ci")
    assert updates() == {"updates": False}                   # the move still switches them off

    on = {"device": "voice-left", "updates": True}
    for headers, status in (({"Authorization": f"Bearer {scoped}"}, 403),
                            ({"Authorization": "Bearer not-a-token"}, 401),
                            ({"X-Homespeak": "1"}, 401)):
        r = await api.put("/api/firmware/settings", json=on, headers=headers)
        assert r.status == status, headers
        assert updates() == {"updates": False}
    r = await api.put("/api/firmware/settings", json=on, headers={"Authorization": f"Bearer {whole}"})
    assert r.status == 200 and (await r.json())["ok"] is True
    assert updates() == {"updates": True}
    last = st.history(str(DEVICES_FILE))[0]
    assert last["who"] == "api:ci" and "updates on" in last["what"]
    r = await api.put("/api/firmware/settings", json={"device": "voice-left", "updates": False},
                      headers={"Authorization": f"Bearer {whole}"})
    assert r.status == 200 and updates() == {"updates": False}
    r = await api.put("/api/firmware/settings", json={"device": "no-such-device", "updates": True},
                      headers={"Authorization": f"Bearer {whole}"})
    assert r.status == 404
    for bad in ({"device": "voice-left"}, {"device": "voice-left", "updates": "true"},
                {"device": "voice-left", "updates": 1}, {"device": "voice-left", "update": True}):
        r = await api.put("/api/firmware/settings", json=bad, headers={"Authorization": f"Bearer {whole}"})
        assert r.status == 400, bad
    assert updates() == {"updates": False} and st.history(str(DEVICES_FILE))[0]["who"] == "api:ci"
    for method in ("GET", "POST", "DELETE"):                 # only PUT, as the page does
        r = await api.request(method, "/api/firmware/settings", json=on, headers={"Authorization": f"Bearer {whole}"})
        assert r.status == 403, method
    assert updates() == {"updates": False}

    # A person signed in on the page: the same call, with the page's CSRF token, and refused without it.
    r = await api.post("/api/login", json={"password": "pw"}, headers={"X-Homespeak": "1"})
    assert r.status == 200
    page = {"X-Homespeak": "1", "X-CSRF-Token": (await r.json())["csrf"]}
    r = await api.put("/api/firmware/settings", json=on, headers={"X-Homespeak": "1"})
    assert r.status == 403 and updates() == {"updates": False}
    r = await api.put("/api/firmware/settings", json=on, headers=page)
    assert r.status == 200 and updates() == {"updates": True}
    assert st.history(str(DEVICES_FILE))[0]["who"] == "admin"


async def test_a_job_waits_for_quiet_then_follows_the_device_to_confirmed(jobs, tmp_path):
    u, eng, clock = jobs
    job = await u.approve(_dev(), "1a2b3c4", "ryan")
    eng.blocker = "a sleep sound is playing"
    await u.tick()
    assert job["state"] == "waiting" and job["blocker"] == "a sleep sound is playing"
    eng.blocker = ""
    eng.doorbell_at = clock.t - 30
    await u.tick()
    assert job["state"] == "waiting" and "doorbell" in job["blocker"]
    eng.doorbell_at = None
    await u.tick()
    assert job["state"] == "offered" and eng.calls[-1][1]["manifest"] == "e30=" and eng.calls[-1][1]["sha256"] == SHA
    eng.offers["o1"].update(state="downloading", pct=55)
    await u.tick()
    assert job["state"] == "downloading" and job["pct"] == 55
    eng.offers["o1"]["state"] = "written"
    await u.tick()
    assert job["state"] == "restarting"
    eng.screen.update(online=True, firmware="1a2b3c4")
    eng.states["screen nightstand-d1b804"] = {"fw": "1a2b3c4", "ota": "pending", "at": clock.t}
    await u.tick()
    assert job["state"] == "trial"
    eng.states["screen nightstand-d1b804"]["ota"] = "valid"
    await u.tick()
    assert job["state"] == "confirmed" and u.active() is None
    saved = json.loads((tmp_path / "jobs.json").read_text())
    assert saved[-1]["state"] == "confirmed" and [e["state"] for e in saved[-1]["log"]][:2] == ["waiting", "offered"]


async def test_a_doorbell_stops_a_download_and_a_rollback_is_seen(jobs):
    u, eng, clock = jobs
    job = await u.approve(_dev(), "1a2b3c4", "ryan")
    await u.tick()
    eng.offers["o1"]["state"] = "downloading"
    eng.screen["doorbell"] = True
    await u.tick()
    assert job["state"] == "cancelled" and eng.calls[-1][0] == "/firmware/cancel"

    eng.screen["doorbell"] = False
    job = await u.approve(_dev(), "1a2b3c4", "ryan")
    eng.offers.clear()
    await u.tick()
    eng.offers["o1"]["state"] = "written"
    await u.tick()
    eng.screen["firmware"] = "1a2b3c4"
    eng.states["screen nightstand-d1b804"] = {"fw": "1a2b3c4", "ota": "pending", "at": clock.t}
    await u.tick()
    assert job["state"] == "trial"
    eng.screen["firmware"] = "9a567cc"
    eng.states["screen nightstand-d1b804"] = {"fw": "9a567cc", "ota": "valid", "rolled_back_from": "1a2b3c4",
                                             "at": clock.t}
    await u.tick()
    assert job["state"] == "rolled_back"


async def test_waiting_expires_and_can_be_stopped(jobs):
    u, eng, clock = jobs
    eng.blocker = "a voice turn is under way"
    job = await u.approve(_dev(), "1a2b3c4", "ryan")
    clock.t += 31 * 60
    await u.tick()
    assert job["state"] == "expired"
    clock.t += 1
    job = await u.approve(_dev(), "1a2b3c4", "ryan")
    await u.cancel(job["id"], "ryan")
    assert job["state"] == "cancelled"
    with pytest.raises(UpdateRefused):
        await u.cancel(job["id"], "ryan")


def test_the_store_keeps_update_settings(tmp_path):
    import shutil
    from homespeak.core.store import Store
    shutil.copytree(Path(__file__).resolve().parents[1] / "config.example", tmp_path / "config")
    st = Store(tmp_path / "config")
    row = next(r for r in st.logical_devices() if r["id"] == "voice-left")
    assert row["firmware_settings"] == {"updates": False}
    st.set_device_firmware("voice-left", "ryan", updates=True)
    row = next(r for r in st.logical_devices() if r["id"] == "voice-left")
    assert row["firmware_settings"] == {"updates": True}


def _devices_yaml(st):
    import yaml
    from homespeak.core.store import DEVICES_FILE
    return yaml.safe_load((st.root / DEVICES_FILE).read_text())


def test_a_leftover_lock_is_read_as_nothing_and_dropped_on_the_next_save(tmp_path):
    """devices.yaml from before D107 can still say `firmware: {updates: ..., locked: true}`: it reads as the updates
    setting alone, and the next save of devices.yaml leaves the lock out."""
    import shutil
    import yaml
    from homespeak.core.store import DEVICES_FILE, Store
    shutil.copytree(Path(__file__).resolve().parents[1] / "config.example", tmp_path / "config")
    st = Store(tmp_path / "config")
    doc = _devices_yaml(st)
    doc["devices"]["voice-left"]["firmware"] = {"updates": False, "locked": True}
    (st.root / DEVICES_FILE).write_text(yaml.safe_dump(doc))
    row = next(r for r in st.logical_devices() if r["id"] == "voice-left")
    assert row["firmware_settings"] == {"updates": False}
    st.set_device_firmware("voice-left", "ryan", updates=True)
    assert _devices_yaml(st)["devices"]["voice-left"]["firmware"] == {"updates": True}


def test_a_token_restore_cannot_turn_updates_on(tmp_path):
    import shutil
    from homespeak.core.store import Store, StoreError
    shutil.copytree(Path(__file__).resolve().parents[1] / "config.example", tmp_path / "config")
    st = Store(tmp_path / "config")
    first = st.set_device_firmware("voice-left", "ryan", updates=True)
    st.set_device_firmware("voice-left", "ryan", updates=False)
    with pytest.raises(StoreError, match="firmware settings"):
        st.restore(first["id"], "api:agent", people=False, signed_in=False)
    row = next(r for r in st.logical_devices() if r["id"] == "voice-left")
    assert row["firmware_settings"] == {"updates": False}
    st.restore(first["id"], "ryan")   # signed in: allowed
    row = next(r for r in st.logical_devices() if r["id"] == "voice-left")
    assert row["firmware_settings"] == {"updates": True}


def test_moving_an_opted_in_device_to_other_hardware_turns_its_updates_off(tmp_path):
    """D133: an opt-in holds for the hardware it was made for, so pointing an opted-in device at another voice board
    (or screen) through a device save turns its updates off until someone turns them on again. Anything else saved
    keeps updates on."""
    import shutil
    from homespeak.core.store import Store
    shutil.copytree(Path(__file__).resolve().parents[1] / "config.example", tmp_path / "config")
    (tmp_path / "config" / "devices.yaml").write_text(
        "devices:\n  voice-left: { capabilities: [voice], room: bedroom }\n")
    st = Store(tmp_path / "config")
    st.set_device_firmware("voice-left", "ryan", updates=True)
    st.save_device("voice-left", {"name": "Left nightstand"}, "api:agent")
    row = next(r for r in st.logical_devices() if r["id"] == "voice-left")
    assert row["firmware_settings"] == {"updates": True}
    st.save_device("voice-left", {"voice": {"enabled": True, "id": "voice-elsewhere"}}, "api:agent")
    row = next(r for r in st.logical_devices() if r["id"] == "voice-left")
    assert row["voice"]["id"] == "voice-elsewhere" and row["firmware_settings"] == {"updates": False}
    st.set_device_firmware("voice-left", "ryan", updates=True)
    st.save_device("voice-left", {"display": {"enabled": True, "screen_id": "screen-spare", "board": "sunton-4.3"}}, "api:agent")
    row = next(r for r in st.logical_devices() if r["id"] == "voice-left")
    assert row["firmware_settings"] == {"updates": False}


def test_a_token_restore_cannot_move_an_opted_in_device_to_other_hardware(tmp_path):
    import shutil
    import yaml
    from homespeak.core.store import DEVICES_FILE, Store, StoreError
    shutil.copytree(Path(__file__).resolve().parents[1] / "config.example", tmp_path / "config")
    st = Store(tmp_path / "config")
    doc = _devices_yaml(st)
    doc["devices"]["voice-left"].update(voice_id="voice-elsewhere", firmware={"updates": True})
    old = st.commit({str(DEVICES_FILE): yaml.safe_dump(doc)}, "ryan", "voice-left on another board, updates on")
    doc["devices"]["voice-left"].pop("voice_id")
    st.commit({str(DEVICES_FILE): yaml.safe_dump(doc)}, "ryan", "voice-left back on its own board, updates on")
    with pytest.raises(StoreError, match="firmware settings"):
        st.restore(old["id"], "api:agent", people=False, signed_in=False)
    st.restore(old["id"], "ryan")   # signed in: allowed


def test_a_leftover_lock_alone_does_not_stop_a_token_restore(tmp_path):
    """Only `updates` is guarded: a devices.yaml that differs from today's only by a pre-D107 `locked:` restores."""
    import shutil
    import yaml
    from homespeak.core.store import DEVICES_FILE, Store
    shutil.copytree(Path(__file__).resolve().parents[1] / "config.example", tmp_path / "config")
    st = Store(tmp_path / "config")
    doc = _devices_yaml(st)
    doc["devices"]["voice-left"]["firmware"] = {"updates": False, "locked": True}
    old = st.commit({str(DEVICES_FILE): yaml.safe_dump(doc)}, "ryan", "an old devices.yaml with a lock")
    st.set_device_firmware("voice-left", "ryan", updates=False)   # today's: the same, without the lock
    st.restore(old["id"], "api:agent", people=False, signed_in=False)
    row = next(r for r in st.logical_devices() if r["id"] == "voice-left")
    assert row["firmware_settings"] == {"updates": False}


def test_old_jobs_lose_their_lock_flag(tmp_path):
    (tmp_path / "jobs.json").write_text(json.dumps([{"id": "j1", "device": "nightstand-d1b804", "version": "1a2b3c4",
                                                     "state": "confirmed", "locked": True, "log": []}]))
    u = FirmwareUpdates(tmp_path, FakeFeed(tmp_path), None, None, None, clock=Clock())
    assert u.jobs and "locked" not in u.jobs[0] and "locked" not in u.public(u.jobs[0])


async def test_a_stalled_download_fails_and_a_missed_status_does_not(jobs):
    u, eng, clock = jobs
    job = await u.approve(_dev(), "1a2b3c4", "ryan")
    await u.tick()
    eng.offers["o1"].update(state="downloading", pct=10, updated=clock.t)
    await u.tick()
    assert job["state"] == "downloading"
    eng.voice_down = True                      # one status request that times out
    clock.t += 30
    await u.tick()
    assert job["state"] == "downloading" and u.active() is job
    eng.voice_down = False
    clock.t += 200                             # then nothing from the device for over 3 minutes
    await u.tick()
    assert job["state"] == "failed" and eng.calls[-1][0] == "/firmware/cancel" and u.active() is None


async def test_an_abandoned_offer_does_not_block_the_next(tmp_path):
    sent = []

    async def send(kind, name, m):
        sent.append(m)
        return True

    clock = Clock()
    relay = FirmwareRelay(send, clock=clock)
    img = tmp_path / "i.bin"
    img.write_bytes(IMAGE)
    await relay.offer("screen", "s1", img, SHA, len(IMAGE), "v2", "sunton-4.3", "std", b"{}", "c2ln")
    assert relay.active("screen", "s1") is not None
    clock.t += OFFER_TTL_S + 1
    assert relay.active("screen", "s1") is None
    await relay.offer("screen", "s1", img, SHA, len(IMAGE), "v2", "sunton-4.3", "std", b"{}", "c2ln")
    assert len([m for m in sent if m["t"] == "fw.offer"]) == 2


async def test_stop_after_the_image_is_written_keeps_following_the_job(jobs):
    u, eng, clock = jobs
    job = await u.approve(_dev(), "1a2b3c4", "ryan")
    await u.tick()
    eng.offers["o1"]["state"] = "written"      # the device finished before core's next tick
    with pytest.raises(UpdateRefused, match="too late"):
        await u.cancel(job["id"], "ryan")
    assert u.active() is job
    await u.tick()
    assert job["state"] == "restarting"


def test_a_screen_only_device_takes_update_settings(tmp_path):
    import shutil
    from homespeak.core.store import Store
    shutil.copytree(Path(__file__).resolve().parents[1] / "config.example", tmp_path / "config")
    st = Store(tmp_path / "config")
    import yaml
    from homespeak.core.store import default_screen_doc
    name = "nightstand-0000aa"   # a screen file no device lists (a screen-only row on the Devices page)
    (tmp_path / "config" / "screens").mkdir(exist_ok=True)
    (tmp_path / "config" / "screens" / f"{name}.yaml").write_text(yaml.safe_dump(default_screen_doc(name)))
    row = next(r for r in st.logical_devices() if r["id"] == name)
    assert row["firmware_settings"] == {"updates": False}
    st.set_device_firmware(name, "ryan", updates=True)
    row = next(r for r in st.logical_devices() if r["id"] == name)
    assert row["firmware_settings"] == {"updates": True} and not row["from_screen_only"]
    assert row["display"]["enabled"] and row["display"]["screen_id"] == name


async def test_a_stale_announcement_is_not_a_rollback_and_a_lost_answer_is_asked_again(jobs):
    u, eng, clock = jobs
    eng.lose_offer_answer = True
    job = await u.approve(_dev(), "1a2b3c4", "ryan")
    await u.tick()
    assert job["state"] == "waiting" and "didn't answer" in job["blocker"]   # the offer went out; the answer didn't
    await u.tick()
    assert job["state"] == "offered" and job["offer"] == "o1"
    assert [c[0] for c in eng.calls].count("/firmware/offer") == 2 and eng.offers["o1"]["job"] == job["id"]
    eng.offers["o1"]["state"] = "written"
    await u.tick()
    assert job["state"] == "restarting"
    # The screen engine still shows the old version, and an fw.state from before the restart is still there.
    eng.states["screen nightstand-d1b804"] = {"fw": "9a567cc", "ota": "valid", "at": clock.t - 5}
    clock.t += 120
    await u.tick()
    assert job["state"] == "restarting"
    eng.states["screen nightstand-d1b804"] = {"fw": "1a2b3c4", "ota": "pending", "at": clock.t}
    await u.tick()
    assert job["state"] == "trial"


async def test_the_relay_gives_the_same_job_its_offer_back(tmp_path):
    async def send(kind, name, m):
        return True

    relay = FirmwareRelay(send, clock=Clock())
    img = tmp_path / "i.bin"
    img.write_bytes(IMAGE)
    a = await relay.offer("screen", "s1", img, SHA, len(IMAGE), "v2", "sunton-4.3", "std", b"{}", "c2ln", job="j1")
    b = await relay.offer("screen", "s1", img, SHA, len(IMAGE), "v2", "sunton-4.3", "std", b"{}", "c2ln", job="j1")
    assert a is b
    with pytest.raises(FirmwareOfferError):
        await relay.offer("screen", "s1", img, SHA, len(IMAGE), "v2", "sunton-4.3", "std", b"{}", "c2ln", job="j2")
