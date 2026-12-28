# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Firmware updates from the Devices page (docs/plans/firmware-updates.md, step 3): one job at a time, each one
approved by a signed-in person on the page, never during a voice turn, the doorbell, a timer or a sleep sound.

A job goes
    waiting      approved; the image is downloaded and checked against the signed manifest; waits (up to 30 minutes)
                 for the device to be quiet
    offered      the voice engine sent `fw.offer` over the device's own link (voice/firmware.py)
    downloading  the device is pulling the image from Homespeak over its pinned https origin
    restarting   it wrote and checked the image (signature, sha256, board) and is restarting into it
    trial        it came back on the new version, not confirmed yet (its rollback is armed)
    confirmed    it confirmed the new version after a minute healthy                       (done)
    rolled_back  it went back to the version it had                                       (done)
    failed, expired, cancelled                                                            (done)

Nothing here can start a job by itself: `approve` is the only way in, and the web page calls it only for a signed-in
person or a whole-API token (D133), for a device whose updates are turned on. Updates off is the whole protection: nothing
updates such a device, by itself or for a token or an agent (D107 took away the per-device lock).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from .firmware import FirmwareError, FirmwareFeed

log = logging.getLogger(__name__)

WAIT_S = 30 * 60                 # waiting for a quiet moment, at most
APPROVAL_S = 30 * 60             # an approval is for now, not for later
OFFER_SILENT_S = 3 * 60          # no word from the device after the offer
RESTART_S = 10 * 60              # offline that long after writing: it didn't come back
TRIAL_S = 8 * 60                 # on trial that long: its own 5-minute deadline should have settled it
DOORBELL_QUIET_S = 120.0
DONE = ("confirmed", "rolled_back", "failed", "expired", "cancelled")
ACTIVE = ("waiting", "offered", "downloading", "restarting", "trial")

Control = Callable[[str, str, dict[str, Any] | None], Awaitable[dict[str, Any] | None]]   # (method, path, body)
Status = Callable[[], Awaitable[dict[str, Any] | None]]


class UpdateRefused(Exception):
    pass


class FirmwareUpdates:
    def __init__(self, root: Path | None, feed: FirmwareFeed, control: Control, voice_status: Status,
                 screens_status: Status, clock: Callable[[], float] = time.time):
        self.root = root
        self.feed = feed
        self.control = control
        self.voice_status = voice_status
        self.screens_status = screens_status
        self.clock = clock
        self.jobs: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()
        self._load()

    # ------------------------------------------------------------------ persistence
    def _path(self) -> Path | None:
        return self.root / "jobs.json" if self.root else None

    def _load(self) -> None:
        p = self._path()
        if p and p.exists():
            try:
                self.jobs = [j for j in json.loads(p.read_text()) if isinstance(j, dict)]
                for j in self.jobs:
                    j.pop("locked", None)       # jobs from before D107 said whether the device was locked
            except (OSError, ValueError) as e:
                log.warning("firmware: %s unreadable (%s)", p, e)

    def _save(self) -> None:
        p = self._path()
        if not p:
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.jobs[-30:], indent=1))
        os.replace(tmp, p)

    def active(self) -> dict[str, Any] | None:
        return next((j for j in self.jobs if j["state"] in ACTIVE), None)

    def for_device(self, device: str) -> dict[str, Any] | None:
        return next((j for j in reversed(self.jobs) if j["device"] == device), None)

    def _set(self, job: dict[str, Any], state: str, note: str = "", **fields: Any) -> None:
        job.update(fields)
        job["state"], job["updated"] = state, self.clock()
        if note:
            job["note"] = note
        job.setdefault("log", []).append({"at": self.clock(), "state": state, "note": note})
        log.info("firmware: %s %s -> %s%s", job["device"], job["version"], state, f" ({note})" if note else "")
        self._save()

    # ------------------------------------------------------------------ approval
    async def approve(self, dev: dict[str, Any], version: str, who: str) -> dict[str, Any]:
        """Start one update, if every rule allows it. `dev` is the Devices page's row with its `firmware` and its
        `firmware_settings` ({updates})."""
        async with self._lock:
            settings = dev.get("firmware_settings") or {}
            fw = dev.get("firmware") or {}
            name = dev["id"]
            if not who:   # a person signed in or a whole-API token (D133); never nobody (the updater's own call)
                raise UpdateRefused("only someone signed in or an API token can approve an update")
            if not settings.get("updates"):
                raise UpdateRefused(f"updates from Homespeak are off for {name}; turn them on first")
            if (busy := self.active()) is not None:
                raise UpdateRefused(f"{busy['device']} is updating now; one device at a time")
            if fw.get("state") != "update_available" or not fw.get("live"):
                raise UpdateRefused(f"{name} has no newer release to take (or isn't connected)")
            newest = fw.get("newest") or {}
            if not version or version != newest.get("version"):
                raise UpdateRefused("that isn't the newest release for this device; reload the page")
            link = fw.get("link") or {}
            if link.get("kind") not in ("screen", "voice") or not link.get("name"):
                raise UpdateRefused(f"{name} has no link Homespeak can update it over")
            image = next((i for i in self.feed._images(fw["board"], fw["variant"]) if i["version"] == version), None)
            if image is None:
                raise UpdateRefused("the release is gone; check again")
            if fw["variant"] == "std" and fw["board"] != "satellite1" and not image.get("app_rollback", True):
                raise UpdateRefused("that image can't roll itself back")
            try:
                path = await self.feed.fetch_image(image)
            except (FirmwareError, OSError) as e:
                raise UpdateRefused(f"couldn't get the image: {e}") from None
            now = self.clock()
            job = {"id": secrets.token_hex(8), "device": name, "kind": link["kind"], "link": link["name"],
                   "board": fw["board"], "variant": fw["variant"], "from": fw.get("running") or "",
                   "version": version, "sha256": image["sha256"], "size": image["size"], "path": str(path),
                   "manifest": image["manifest_raw"], "sig": image["sig"], "approved_by": who,
                   "approved_at": now, "created": now, "pct": 0,
                   "offer": "", "blocker": "", "log": []}
            self.jobs.append(job)
            self._set(job, "waiting", f"approved by {who}")
            return job

    async def cancel(self, job_id: str, who: str) -> dict[str, Any]:
        async with self._lock:
            job = next((j for j in self.jobs if j["id"] == job_id), None)
            if job is None or job["state"] not in ("waiting", "offered", "downloading"):
                raise UpdateRefused("no update to stop (once the device is restarting it can't be stopped)")
            if job.get("offer"):
                res = await self.control("POST", "/firmware/cancel", {"id": job["offer"], "why": f"stopped by {who}"})
                if res is None:
                    raise UpdateRefused("the voice engine didn't answer; the update may still be going, try again")
                if not res.get("ok"):
                    # The offer had already ended: written (the device is restarting into it), failed, or expired.
                    # The next tick reads which; the job stays until then.
                    raise UpdateRefused("too late to stop it: the device has already finished with the offer")
            self._set(job, "cancelled", f"stopped by {who}")
            return job

    # ------------------------------------------------------------------ the loop
    async def run(self, stop: asyncio.Event, every_s: float = 2.0) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except Exception as e:  # noqa: BLE001 - never kill the loop; the next tick tries again
                log.warning("firmware: update tick failed: %s", e)
            try:
                await asyncio.wait_for(stop.wait(), every_s)
            except asyncio.TimeoutError:
                pass

    async def tick(self) -> None:
        async with self._lock:
            job = self.active()
            if job is None:
                return
            voice, screens = await asyncio.gather(self.voice_status(), self.screens_status())
            fwst = (voice or {}).get("firmware") or {}
            now = self.clock()
            doorbell = self._doorbell(screens, now)
            key = f"{job['kind']} {job['link']}"
            state = job["state"]
            if state == "waiting":
                if now - job["approved_at"] > WAIT_S:
                    self._set(job, "expired", "the device wasn't quiet for 30 minutes; approve it again")
                    return
                why = doorbell or (fwst.get("blockers") or {}).get(key, "not connected" if voice else "voice engine down")
                if why:
                    if why != job.get("blocker"):
                        job["blocker"] = why
                        self._save()
                    return
                res = await self.control("POST", "/firmware/offer", {
                    "kind": job["kind"], "device": job["link"], "path": job["path"], "sha256": job["sha256"],
                    "size": job["size"], "version": job["version"], "board": job["board"], "variant": job["variant"],
                    "manifest": job["manifest"], "sig": job["sig"], "job": job["id"]})
                if res and res.get("ok"):
                    self._set(job, "offered", "", offer=res["offer"]["id"], blocker="")
                elif res and res.get("busy"):
                    job["blocker"] = res["busy"]
                elif res is None:
                    # No answer: the offer may have gone out all the same. Asking again with the same job gets that
                    # offer back (voice/firmware.py), so keep waiting and ask on the next tick.
                    job["blocker"] = "the voice engine didn't answer; trying again"
                    self._save()
                else:
                    self._set(job, "failed", f"couldn't offer it: {res.get('error') or 'refused'}")
                return
            offer = ((fwst.get("offers") or {}).get(job.get("offer") or "")) or {}
            if state in ("offered", "downloading"):
                # The last word from the device: its offer's last change, or the job's own (the offer, a progress).
                heard = max(float(offer.get("updated") or 0), float(job.get("heard") or job["updated"]))
                if voice is None:
                    # The voice engine didn't answer this once: keep the job, unless the device has been quiet too
                    # long (the next tick that reaches the voice engine cancels the offer).
                    if now - heard > OFFER_SILENT_S:
                        self._set(job, "failed", "no answer from the device (the voice engine isn't answering)")
                    return
                if doorbell and offer.get("state") in ("offered", "downloading"):
                    res = await self.control("POST", "/firmware/cancel", {"id": job["offer"], "why": doorbell})
                    if res and res.get("ok"):
                        self._set(job, "cancelled", f"{doorbell}; approve it again later")
                    return   # not cancelled (already written, or no answer): the next tick sees what it is
                o = offer.get("state")
                if o == "written":
                    self._set(job, "restarting", "written and checked; restarting", pct=100, written_at=now)
                elif o in ("failed", "cancelled"):
                    self._set(job, "failed" if o == "failed" else "cancelled", offer.get("error") or o)
                elif not offer:
                    self._set(job, "failed", "the voice engine no longer has the offer (did it restart?)")
                elif now - heard > OFFER_SILENT_S:
                    # Quiet for too long, offered or part way through: stop the offer so the device can be updated
                    # again, and free the one-at-a-time slot.
                    await self.control("POST", "/firmware/cancel", {"id": job["offer"], "why": "no answer"})
                    self._set(job, "failed", "no answer from the device")
                elif o == "downloading" and (state != "downloading" or offer.get("pct", 0) != job.get("pct")):
                    job["pct"] = offer.get("pct", 0)
                    job["heard"] = now
                    if state != "downloading":
                        self._set(job, "downloading")
                    else:
                        self._save()
                return
            # Only what the device said after it was told to restart counts: an older fw.state, or the screen engine's
            # cached announcement of a screen whose relay hasn't come back yet, is from before the update.
            seen = (fwst.get("states") or {}).get(key) or {}
            if float(seen.get("at") or 0) < float(job.get("written_at") or job["updated"]):
                seen = {}
            if state == "restarting":
                if seen.get("fw") == job["version"]:
                    if seen.get("ota") == "valid":
                        self._set(job, "confirmed", f"running {job['version']}")
                    else:
                        self._set(job, "trial", "back on the new version; confirms after a minute healthy")
                elif seen.get("rolled_back_from") == job["version"] or (seen.get("fw") and seen["fw"] == job["from"]):
                    self._set(job, "rolled_back", f"came back on {seen['fw']}")
                elif now - job["updated"] > RESTART_S:
                    self._set(job, "failed", "didn't come back within 10 minutes")
                return
            if state == "trial":
                if seen.get("fw") == job["version"] and seen.get("ota") == "valid":
                    self._set(job, "confirmed", f"running {job['version']}")
                elif seen.get("rolled_back_from") == job["version"] or (seen.get("fw") and seen["fw"] == job["from"]):
                    self._set(job, "rolled_back", f"{job['version']} didn't confirm; back on {seen['fw']}")
                elif seen.get("fw") == job["version"] and seen.get("ota") in ("", "unknown") and \
                        now - job["updated"] > 90:
                    self._set(job, "confirmed", f"running {job['version']} (the device doesn't say more)")
                elif now - job["updated"] > TRIAL_S:
                    self._set(job, "failed", "on trial for 8 minutes without confirming")

    @staticmethod
    def _doorbell(screens: dict[str, Any] | None, now: float) -> str:
        if not screens:
            return ""
        if any(s.get("doorbell") for s in screens.get("screens") or []):
            return "the doorbell is on a screen"
        at = screens.get("doorbell_at")
        if at and now - float(at) < DOORBELL_QUIET_S:
            return "the doorbell rang a moment ago"
        return ""

    def public(self, job: dict[str, Any] | None) -> dict[str, Any] | None:
        if job is None:
            return None
        keep = ("id", "device", "kind", "version", "from", "state", "note", "pct", "blocker", "approved_by",
                "approved_at", "updated")
        return {k: job.get(k) for k in keep} | {"log": job.get("log", [])[-12:]}
