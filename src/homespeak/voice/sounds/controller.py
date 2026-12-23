# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Server side of sleep sounds: decides play vs fetch, tracks what each device reports, remembers the last sound.

The device owns the actual playing state and reports it with sound.state; the server only asks.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .catalog import DEFAULT_VOLUME, MAX_VOLUME, Catalog

Send = Callable[[str, dict[str, Any]], Awaitable[bool]]   # (device, message) -> delivered


@dataclass
class DeviceSound:
    online: bool = False
    holds: dict[str, str] = field(default_factory=dict)     # sound id -> hash
    generated: set[str] = field(default_factory=set)
    playing: bool = False
    sound: str | None = None
    volume: int = DEFAULT_VOLUME
    ends_at: float | None = None
    last: str | None = None


MAX_SLEEP_MIN = 12 * 60


class SoundError(Exception):
    pass


class SoundController:
    def __init__(self, catalog: Catalog, send: Send, public_url: str = "", fetch_timeout: float = 6.0,
                 now: Callable[[], float] | None = None):
        self.catalog = catalog
        self.send = send
        self.public_url = public_url.rstrip("/")
        self.bases: dict[str, str] = {}     # device -> https base for a device on wss:// (its own origin)
        self.fetch_timeout = fetch_timeout
        self.devices: dict[str, DeviceSound] = {}
        self._fetch_waiters: dict[tuple[str, str], asyncio.Future] = {}
        self.on_state: Callable[[str, DeviceSound], Awaitable[None] | None] | None = None
        # a sleep sound is about to start on a device: its music stops (media.controller; they replace each other)
        self.before_play: Callable[[str], Awaitable[None]] | None = None
        import time
        self.now = now or time.time

    def set_base(self, name: str, base: str | None) -> None:
        """Where `name` downloads sounds from: the origin its link came in on (protocol 1.8: clients fetch only from
        there). A device on wss:// gets https://<the host it connected to>, so the file comes over the same pinned
        TLS as its link; one on plain ws:// gets http://<the host it connected to>. None means public_url (the
        evals, and a link whose origin isn't known)."""
        if base:
            self.bases[name] = base.rstrip("/")
        else:
            self.bases.pop(name, None)

    def base_for(self, name: str) -> str:
        return self.bases.get(name) or self.public_url

    def dev(self, name: str) -> DeviceSound:
        return self.devices.setdefault(name, DeviceSound())

    # ---- from the device ----
    def device_hello(self, name: str, caps: dict[str, Any], sound: dict[str, Any] | None) -> None:
        d = self.dev(name)
        d.online = True
        d.holds = {s["id"]: s.get("hash", "") for s in caps.get("sounds", []) if "id" in s}
        d.generated = set(caps.get("generated") or [])
        if sound:
            self._apply_state(d, sound)

    def device_offline(self, name: str) -> None:
        self.dev(name).online = False

    async def device_state(self, name: str, m: dict[str, Any]) -> None:
        d = self.dev(name)
        self._apply_state(d, m)
        if self.on_state:
            r = self.on_state(name, d)
            if asyncio.iscoroutine(r):
                await r

    def device_fetched(self, name: str, m: dict[str, Any]) -> None:
        sid = m.get("id")
        fut = self._fetch_waiters.get((name, sid))
        if fut and not fut.done():
            fut.set_result(m)
        if m.get("ok") and sid:
            self.dev(name).holds[sid] = self.catalog.file_hash(sid) or ""

    def device_dropped(self, name: str, m: dict[str, Any]) -> None:
        """The device let go of downloaded sounds to make room (1.2): the next play of one fetches it again."""
        holds = self.dev(name).holds
        for sid in m.get("ids") or []:
            if isinstance(sid, str):
                holds.pop(sid, None)

    def _apply_state(self, d: DeviceSound, m: dict[str, Any]) -> None:
        d.playing = bool(m.get("playing"))
        if m.get("sound"):
            d.sound = m["sound"]
            if d.playing:
                d.last = m["sound"]
        if m.get("volume") is not None:
            d.volume = int(m["volume"])
        d.ends_at = m.get("ends_at")

    # ---- requests (tools and the screen) ----
    def pick(self, name: str, spoken: str | None) -> str:
        sid = self.catalog.match(spoken) if spoken else None
        if sid:
            return sid
        if spoken and not self.catalog.is_generic(spoken):
            raise SoundError(f"There's no sleep sound called {spoken}. "
                             f"Available: {', '.join(s.display for s in self.catalog.sounds.values())}.")
        return self.dev(name).last or self.catalog.default

    async def play(self, name: str, spoken: str | None = None, minutes: float | None = None,
                   volume: int | None = None) -> dict[str, Any]:
        d = self.dev(name)
        sid = self.pick(name, spoken)
        s = self.catalog.sounds[sid]
        if not d.online:
            raise SoundError("The nightstand speaker is offline.")
        vol = None if volume is None else max(0, min(MAX_VOLUME, int(volume)))
        if self.before_play is not None:
            await self.before_play(name)
        play = {"sound": sid, **({"volume": vol} if vol is not None else {}),
                **({"minutes": float(minutes)} if minutes else {})}
        need_fetch = s.kind == "loop" and sid not in d.holds
        if s.kind == "generated" and d.generated and sid not in d.generated:
            need_fetch = False
        if need_fetch:
            full = self.catalog.file_sha256(sid)
            p = self.catalog.nsnd_path(sid)
            base = self.base_for(name)
            if not full or not base:
                raise SoundError(f"I can't get the {s.display.lower()} sound right now.")
            fut = asyncio.get_running_loop().create_future()
            self._fetch_waiters[(name, sid)] = fut
            try:
                # 1.8: `sha256` is the whole hash; `hash` stays the 16-hex prefix for older clients. The URL is
                # always on the origin the device's link came in on (set_base): clients refuse any other.
                await self.send(name, {"t": "sound.fetch", "id": sid, "url": f"{base}/sounds/{sid}.nsnd",
                                       "size": p.stat().st_size, "hash": full[:16], "sha256": full,
                                       "then_play": play})
                try:
                    res = await asyncio.wait_for(fut, self.fetch_timeout)
                except asyncio.TimeoutError:
                    raise SoundError(f"I couldn't download the {s.display.lower()} sound.") from None
            finally:
                self._fetch_waiters.pop((name, sid), None)
            if not res.get("ok"):
                raise SoundError(f"I couldn't download the {s.display.lower()} sound.")
        elif await self.send(name, {"t": "sound.play", **play}) is False:
            # the link dropped after the online check: nothing started, so it must not end the turn quietly (#143)
            raise SoundError("The nightstand speaker didn't get that. Try again in a moment.")
        d.last = sid
        return {"ok": True, "sound": s.display, **({"minutes": minutes} if minutes else {}),
                **({"volume": vol} if vol is not None else {})}

    async def sleep_timer(self, name: str, minutes: float | None) -> dict[str, Any]:
        """Set, change or clear (minutes None) the sleep timer of the sound that is playing, without restarting
        it: the device keeps the sound and its volume, and fades it out at the end (protocol: sound.play with the
        sound already playing)."""
        d = self.dev(name)
        if not d.online:
            raise SoundError("The nightstand speaker is offline.")
        if not d.playing or not d.sound:
            raise SoundError("No sleep sound is playing.")
        if minutes is not None:
            minutes = float(minutes)
            if not 0 < minutes <= MAX_SLEEP_MIN:
                raise SoundError(f"A sleep timer can be 1 minute to {MAX_SLEEP_MIN // 60} hours.")
        await self.send(name, {"t": "sound.play", "sound": d.sound, **({"minutes": minutes} if minutes else {})})
        d.ends_at = self.now() + minutes * 60 if minutes else None
        s = self.catalog.sounds.get(d.sound)
        return {"ok": True, "sound": s.display if s else d.sound,
                **({"minutes": minutes} if minutes else {"all_night": True})}

    async def stop(self, name: str) -> dict[str, Any]:
        d = self.dev(name)
        if not d.online:
            raise SoundError("The nightstand speaker is offline.")
        was = d.playing
        await self.send(name, {"t": "sound.stop"})
        return {"ok": True, "was_playing": was}

    async def volume(self, name: str, level: int | None = None, change: int | None = None) -> dict[str, Any]:
        d = self.dev(name)
        if not d.online:
            raise SoundError("The nightstand speaker is offline.")
        if level is None:
            level = d.volume + int(change or 0)
        level = max(0, min(MAX_VOLUME, int(level)))
        await self.send(name, {"t": "sound.volume", "level": level})
        d.volume = level
        return {"ok": True, "volume": level, **({"capped": True} if level == MAX_VOLUME else {})}
