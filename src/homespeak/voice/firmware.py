# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Firmware updates, the voice engine's part (docs/plans/firmware-updates.md, step 3).

Core decides what to update and when (core/firmware_updates.py: Ryan's approval, one device at a time, waiting for a
quiet moment). This side holds the device links, so it
- says whether a device is busy (`blocker`): a turn, a ringing timer or one due soon, a sleep sound;
- sends the offer (`fw.offer`) over the device's own authenticated, pinned link: the signed manifest, and the path of
  the image on this server's own https origin;
- serves the image at `/v1/firmware/<offer id>.bin`, only over TLS, only to that device's own token, only for 15
  minutes;
- passes the device's `fw.progress`, `fw.result` and `fw.state` on to core (status);
- cancels the offer (`fw.cancel`) when a turn starts on the device.

The device checks the manifest's Ed25519 signature against the release key built into it, and the image's sha256 and
board, before it boots anything: this server is trusted with the timing, not with what the image is.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)

OFFER_TTL_S = 15 * 60
TIMER_SOON_S = 15 * 60          # a timer or alarm due within this blocks an update (a restart could miss it)
TURN_QUIET_S = 60.0             # and so does a turn that ended less than this ago
MAX_MANIFEST = 64 * 1024
_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")

Send = Callable[[str, str, dict[str, Any]], Awaitable[bool]]     # (kind, link name, message) -> delivered


class FirmwareOfferError(Exception):
    pass


@dataclass
class Offer:
    id: str
    kind: str                   # "screen" (its /v1/screen link) or "voice" (/v1/device)
    device: str                 # the link name: the token must be this device's
    path: Path
    size: int
    sha256: str
    version: str
    created: float
    state: str = "offered"      # offered, downloading, written (restarting), failed, cancelled
    pct: int = 0
    error: str = ""
    updated: float = 0.0
    job: str = ""               # core's job id: the same job asking again gets this offer back

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "device": self.device, "version": self.version, "state": self.state,
                "pct": self.pct, "error": self.error, "created": self.created, "updated": self.updated or self.created}


@dataclass
class FirmwareRelay:
    send: Send
    clock: Callable[[], float] = time.time
    offers: dict[str, Offer] = field(default_factory=dict)
    states: dict[str, dict[str, Any]] = field(default_factory=dict)   # "kind name" -> the device's last fw.state
    sending: set[tuple[str, str]] = field(default_factory=set)        # (kind, device): an offer on its way

    def active(self, kind: str, device: str) -> Offer | None:
        """The device's standing offer: offered or downloading, and not past its TTL (an abandoned offer, one
        the device never answered, mustn't block the next)."""
        now = self.clock()
        return next((o for o in self.offers.values() if o.kind == kind and o.device == device
                     and o.state in ("offered", "downloading") and now - o.created <= OFFER_TTL_S), None)

    async def offer(self, kind: str, device: str, path: Path, sha256: str, size: int, version: str, board: str,
                    variant: str, manifest: bytes, sig: str, job: str = "") -> Offer:
        """Send `fw.offer`. The image is checked against its sha256 here too, so a damaged file is never offered."""
        if kind not in ("screen", "voice"):
            raise FirmwareOfferError(f"kind {kind!r}")
        standing = self.active(kind, device)
        if standing is not None:
            if job and standing.job == job:
                return standing      # core asking again after an answer it didn't get: the same offer
            raise FirmwareOfferError(f"{device} already has an offer")
        if len(manifest) > MAX_MANIFEST:
            raise FirmwareOfferError("manifest too large")
        try:
            data = path.read_bytes()
        except OSError as e:
            raise FirmwareOfferError(f"no image: {e}") from None
        if len(data) != size or hashlib.sha256(data).hexdigest() != sha256:
            raise FirmwareOfferError("the image's size or sha256 doesn't match the manifest")
        now = self.clock()
        o = Offer(id=secrets.token_urlsafe(24), kind=kind, device=device, path=path, size=size, sha256=sha256,
                  version=version, created=now, job=job)
        self.sending.add((kind, device))
        try:
            sent = await self.send(kind, device, {
                "t": "fw.offer", "id": o.id, "version": version, "path": f"/v1/firmware/{o.id}.bin", "size": size,
                "sha256": sha256, "board": board, "variant": variant,
                "manifest": base64.b64encode(manifest).decode(), "sig": sig.strip()})
        finally:
            self.sending.discard((kind, device))
        if not sent:
            raise FirmwareOfferError(f"{device} isn't connected")
        self.offers[o.id] = o
        self._prune(now)
        log.info("firmware: offered %s to %s %s (offer %s…)", version, kind, device, o.id[:6])
        return o

    async def cancel(self, oid: str, why: str = "cancelled") -> bool:
        o = self.offers.get(oid)
        if o is None or o.state not in ("offered", "downloading"):
            return False
        o.state, o.error, o.updated = "cancelled", why, self.clock()
        await self.send(o.kind, o.device, {"t": "fw.cancel", "id": oid})
        log.info("firmware: offer to %s cancelled (%s)", o.device, why)
        return True

    async def turn_started(self, satellite: str, screen: str = "") -> None:
        """A turn on a device (or the satellite of a screen) stops its download: never during a voice turn."""
        for o in list(self.offers.values()):
            if o.state in ("offered", "downloading") and (
                    (o.kind == "voice" and o.device == satellite) or (o.kind == "screen" and screen and o.device == screen)):
                await self.cancel(o.id, "a voice turn started")

    def updating(self, satellite: str, screen: str = "") -> bool:
        """An update is on its way to, offered to or downloading on the device (or its screen), within the offer's
        TTL as active() counts it: what turn_started would stop."""
        if ("voice", satellite) in self.sending or (screen and ("screen", screen) in self.sending):
            return True
        return self.active("voice", satellite) is not None or bool(screen and self.active("screen", screen))

    def on_message(self, kind: str, device: str, m: dict[str, Any]) -> bool:
        """A device's fw.* message; True if it was one."""
        t = m.get("t")
        if t == "fw.state":
            self.states[f"{kind} {device}"] = {
                "fw": str(m.get("fw") or "")[:64], "ota": str(m.get("ota") or "")[:16],
                "rolled_back_from": str(m.get("rolled_back_from") or "")[:64], "at": self.clock()}
            return True
        if t not in ("fw.progress", "fw.result"):
            return False
        o = self.offers.get(str(m.get("id") or ""))
        if o is None or o.kind != kind or o.device != device:
            return True
        o.updated = self.clock()
        if t == "fw.progress" and o.state in ("offered", "downloading"):
            o.state = "downloading"
            try:
                o.pct = max(0, min(100, int(m.get("pct") or 0)))
            except (TypeError, ValueError):
                pass
        elif t == "fw.result":
            if m.get("ok"):
                o.state, o.pct = "written", 100
                log.info("firmware: %s wrote %s and is restarting", device, o.version)
            elif o.state != "cancelled":
                o.state, o.error = "failed", str(m.get("error") or "failed")[:200]
                log.warning("firmware: %s refused or failed %s: %s", device, o.version, o.error)
        return True

    def for_download(self, oid: str) -> Offer | None:
        """The offer whose image this request may have, while it may (the token is checked by the caller)."""
        if not _ID.fullmatch(oid):
            return None
        o = self.offers.get(oid)
        if o is None or o.state not in ("offered", "downloading") or self.clock() - o.created > OFFER_TTL_S:
            return None
        return o

    def _prune(self, now: float) -> None:
        for oid, o in list(self.offers.items()):
            if now - (o.updated or o.created) > 24 * 3600:
                del self.offers[oid]

    def status(self) -> dict[str, Any]:
        return {"offers": {o.id: o.public() for o in self.offers.values()}, "states": dict(self.states)}


def blocker(hub: Any, kind: str, device: str, now: float) -> str:
    """Why `device` can't take an update right now ("" when it can): its own satellite (or a screen's) has a turn
    under way or just ended, a timer ringing or due within 15 minutes, or a sleep sound playing."""
    if kind == "screen":
        scr = hub.screens.get(device)
        if scr is None:
            return "not connected"
        sat_name = scr.satellite or ""
    else:
        if device not in hub.satellites:
            return "not connected"
        sat_name = device
    if not sat_name:
        return ""
    sat = hub.satellites.get(sat_name)
    if sat is not None and sat.turn is not None:
        return "a voice turn is under way"
    ended = getattr(hub, "turn_ended_at", {}).get(sat_name)
    if ended is not None and time.monotonic() - ended < TURN_QUIET_S:
        return "a voice turn just ended"
    timers = hub.services.timers
    if timers.ringing(sat_name):
        return "a timer is ringing"
    if any(t.ends_at - now < TIMER_SOON_S for t in timers.running(sat_name)):
        return "a timer or alarm is due within 15 minutes"
    if hub.services.sounds.dev(sat_name).playing:
        return "a sleep sound is playing"
    return ""
