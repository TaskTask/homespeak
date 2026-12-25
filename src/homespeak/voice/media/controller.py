# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Each Homespeak device's music player (protocol 1.9, D120): what it plays, its state and volume, and `media.*`.

A device that says `caps.media` in its hello gets a player: the server picks its format (formats.py) and registers
it with Music Assistant (backend.py) while the link is up. Music Assistant drives it ("play this URL", "pause",
"volume 40"); the controller passes that on as `media.play{url, format, rate, channels, kbps?, title?}`,
`media.pause`, `media.resume`, `media.stop` and `media.volume{level 0-10}`, the URL under the device's own server
(relay.py). The device answers with `media.state{state, volume, error?}`, which goes back to Music Assistant.

Music and the sleep sound replace each other on a device: music starting stops the sleep sound, and a sleep sound
starting stops the music (sounds.controller's before_play). Stop always works on the device itself, even with Music
Assistant unreachable. Titles come from the music service: outside text, cut short, never trusted (tools/music.py).
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .backend import BackendError, MusicBackend
from .formats import FORMATS, Format, MediaCaps, choose, parse_media_caps
from .relay import MediaRelay

log = logging.getLogger(__name__)

Send = Callable[[str, dict[str, Any]], Awaitable[bool]]   # (device, message) -> delivered
STATES = ("playing", "paused", "buffering", "stopped", "error")
MAX_VOLUME = 10
SWITCH_LINGER = 1.0   # s: on a skip the old stream goes on this long, for the device to stop it itself
DEFAULT_VOLUME = 4
WAKE_VOLUME = 3       # a play at volume 0 with no audible level known: this, not silence (Dec 25 2026)
LOWEST_NOTE = "It's at the lowest level now. Say 'volume 0' to turn it off."
LOWEST_ALREADY = "It's already at the lowest level. Say 'volume 0' to turn it off."
OFF_NOTE = "The music is off at volume 0. Say a volume, like 'volume 3', to hear it."
MAX_TEXT = 80
NO_BACKEND = "Music on this speaker isn't set up yet: it needs Music Assistant."
OFFLINE = "That speaker is offline."


def _text(v: Any) -> str:
    return " ".join(str(v).split())[:MAX_TEXT] if v else ""


@dataclass
class DevicePlayer:
    online: bool = False
    caps: MediaCaps | None = None
    fmt: Format | None = None
    state: str = "stopped"
    volume: int = DEFAULT_VOLUME     # 0-10
    audible: int = 0                 # the last volume above 0 it had (0: none known), for a play at volume 0
    title: str = ""                  # outside text (the music service's)
    artist: str = ""
    album: str = ""
    error: str = ""
    label: str = ""                  # its player's name in Music Assistant
    room: str = ""
    since: float = 0.0               # when the state last changed

    @property
    def sounding(self) -> bool:
        """Music is coming out (or about to): what a bare "stop" stops."""
        return self.state in ("playing", "buffering")

    @property
    def active(self) -> bool:
        """Playing or paused: what "stop the music" or "resume" acts on."""
        return self.state in ("playing", "buffering", "paused")


class MediaController:
    def __init__(self, send: Send | None, relay: MediaRelay | None = None, backend: MusicBackend | None = None,
                 sounds: Any = None, now: Callable[[], float] | None = None):
        self.send = send
        self.relay = relay or MediaRelay()
        self.backend: MusicBackend | None = None
        self.sounds = sounds
        self.now = now or time.time
        self.switch_linger = SWITCH_LINGER
        self.devices: dict[str, DevicePlayer] = {}
        self.bases: dict[str, str] = {}       # device -> where it fetches /media/ from (the host its link came in on)
        self.remotes: dict[str, str] = {}     # device -> the address its link came from (only it may fetch)
        self.relay.on_end = self._stream_ended
        if sounds is not None:
            sounds.before_play = self.stop_for_sound
        self.set_backend(backend)

    def set_backend(self, backend: MusicBackend | None) -> None:
        self.backend = backend
        if backend is not None:
            backend.on_command = self.on_command

    def set_base(self, name: str, base: str | None, remote: str = "") -> None:
        if base:
            self.bases[name] = base.rstrip("/")
        else:
            self.bases.pop(name, None)
        self.remotes[name] = remote

    def dev(self, name: str) -> DevicePlayer:
        return self.devices.setdefault(name, DevicePlayer())

    def has_media(self, name: str) -> bool:
        """The device can play music (it said caps.media and the server has a format for it) and is linked."""
        d = self.devices.get(name)
        return bool(d and d.online and d.fmt is not None)

    def can_play(self, name: str) -> bool:
        """Music can start on it now: it has media and Music Assistant is there."""
        return self.has_media(name) and self.backend is not None and self.backend.connected

    def media_devices(self) -> dict[str, DevicePlayer]:
        return {n: d for n, d in self.devices.items() if d.online and d.fmt is not None}

    async def _send(self, name: str, m: dict[str, Any]) -> bool:
        if self.send is None:
            return False
        return await self.send(name, m)

    # ---- from the device ----
    async def device_hello(self, name: str, media: Any, diag: dict[str, Any] | None = None, label: str = "",
                           room: str = "") -> Format | None:
        d = self.dev(name)
        d.online = True
        d.caps = parse_media_caps(media)
        d.fmt = choose(d.caps, diag, getattr(self.backend, "codecs", FORMATS)) if d.caps else None
        d.label, d.room = label or name, room
        d.state, d.error = "stopped", ""      # a device that just linked plays nothing (a restart stops the music)
        self.relay.cancel(name)
        if d.fmt is None:
            return None
        log.info("%s: music player, %s %d Hz %d ch%s (%s)", name, d.fmt.codec, d.fmt.rate, d.fmt.channels,
                 f" {d.fmt.kbps} kbit/s" if d.fmt.kbps else "", d.fmt.why)
        if self.backend is not None:
            try:
                await self.backend.register(name, d.label, room, d.fmt)
            except Exception as e:  # noqa: BLE001 - Music Assistant being away never stops a link
                log.warning("%s: couldn't register the music player: %s", name, e)
        return d.fmt

    async def device_offline(self, name: str) -> None:
        d = self.devices.get(name)
        if d is None:
            return
        d.online = False
        self.relay.cancel(name)
        if d.state != "stopped":
            d.state, d.since = "stopped", self.now()
        if d.fmt is not None and self.backend is not None:
            try:
                await self.backend.unavailable(name)
            except Exception as e:  # noqa: BLE001
                log.warning("%s: couldn't mark the music player unavailable: %s", name, e)

    async def device_state(self, name: str, m: dict[str, Any]) -> None:
        """media.state{state, volume, error?} from the device."""
        d = self.dev(name)
        st = m.get("state")
        if st not in STATES:
            log.info("%s: media.state with an unknown state %r", name, str(st)[:20])
            return
        v = m.get("volume")
        vol = max(0, min(MAX_VOLUME, int(round(v)))) if isinstance(v, (int, float)) and not isinstance(v, bool) \
            else d.volume
        if st != d.state or vol != d.volume:
            log.info("%s: music %s at volume %d", name, st, vol)
        if st != d.state:
            d.state, d.since = st, self.now()
        d.volume = vol
        if vol > 0:
            d.audible = vol
        d.error = _text(m.get("error")) if st == "error" else ""
        if st == "error":
            log.warning("%s: music error: %s", name, d.error or "?")
        if self.backend is not None:
            try:
                await self.backend.report(name, {"state": d.state, "volume": d.volume * 10,
                                                 **({"error": d.error} if d.error else {})})
            except Exception as e:  # noqa: BLE001
                log.info("%s: couldn't pass media.state on: %s", name, e)

    # ---- from Music Assistant ----
    async def on_command(self, name: str, cmd: dict[str, Any]) -> None:
        d = self.dev(name)
        c = cmd.get("cmd")
        if not d.online or d.fmt is None:
            log.info("%s: music %s for a player that is offline; ignored", name, c)
            return
        if c == "play":
            # the stream: an upstream URL, or (Sendspin) a source that yields the bytes as Music Assistant pushes them
            src = cmd.get("source") if callable(cmd.get("source")) else cmd.get("url")
            base = self.bases.get(name)
            if not (callable(src) or isinstance(src, str) and src.startswith(("http://", "https://"))) or not base:
                log.warning("%s: music play without a usable stream (%s)", name, "no base" if not base else "url")
                return
            await self.stop_sleep_sound(name)          # music replaces the sleep sound
            # a skip (a new stream while one plays): no media.stop first, and the old stream isn't cut at once. The
            # device's player stops the old one itself on the new URL; a stop, or the old stream ending, just
            # before is a track that finished, and ESPHome's player then moves past the new URL and plays nothing
            # (the Satellite1, Dec 24 2026: "the stream didn't start").
            linger = self.switch_linger if d.active else 0.0
            ctype = cmd.get("content_type") if isinstance(cmd.get("content_type"), str) else d.fmt.content_type
            sid = self.relay.open(name, src, ctype, self.remotes.get(name, ""), linger=linger)
            d.title, d.artist, d.album = _text(cmd.get("title")), _text(cmd.get("artist")), _text(cmd.get("album"))
            d.state, d.error, d.since = "buffering", "", self.now()
            await self._send(name, {"t": "media.play", "url": f"{base}/media/{sid}", **d.fmt.as_msg(),
                                    **({"title": d.title} if d.title else {})})
            log.info("%s: music media.play %s… (%s %d Hz)", name, sid[:6], d.fmt.codec, d.fmt.rate)
        elif c == "pause":
            log.info("%s: music media.pause", name)
            await self._send(name, {"t": "media.pause"})
        elif c == "resume":
            log.info("%s: music media.resume", name)
            await self._send(name, {"t": "media.resume"})
        elif c == "stop":
            log.info("%s: music media.stop", name)
            await self._stop_here(name)
        elif c == "volume":
            lv = cmd.get("level")
            if isinstance(lv, (int, float)) and not isinstance(lv, bool):
                level = max(0, min(MAX_VOLUME, int(round(lv / 10))))
                if level != d.volume:
                    d.volume = level
                    if level > 0:
                        d.audible = level
                    log.info("%s: music media.volume %d", name, level)
                    await self._send(name, {"t": "media.volume", "level": level})
        else:
            log.info("%s: unknown music command %r", name, str(c)[:20])

    async def _stream_ended(self, name: str, why: str) -> None:
        if why != "ended":
            log.info("%s: the music stream ended: %s", name, why)

    async def _stop_here(self, name: str) -> bool:
        d = self.dev(name)
        was = d.active
        self.relay.cancel(name)
        await self._send(name, {"t": "media.stop"})
        if d.state != "stopped":
            d.state, d.since = "stopped", self.now()
        return was

    async def stop_sleep_sound(self, name: str) -> bool:
        s = self.sounds
        if s is None or not s.dev(name).playing:
            return False
        try:
            await s.stop(name)
            return True
        except Exception as e:  # noqa: BLE001 - SoundError: offline; the music goes ahead
            log.info("%s: couldn't stop the sleep sound for music: %s", name, e)
            return False

    async def stop_for_sound(self, name: str) -> None:
        """A sleep sound is about to start here: the music stops (they replace each other)."""
        if self.dev(name).active:
            await self.stop(name)

    # ---- requests (the tools) ----
    def _check(self, name: str) -> str:
        d = self.devices.get(name)
        if d is None or d.fmt is None:
            return "That device can't play music."
        if not d.online:
            return OFFLINE
        return ""

    async def play(self, name: str, query: str, kind: str = "any", by: str | None = None) -> dict[str, Any]:
        if (e := self._check(name)):
            return {"error": e}
        if self.backend is None:
            return {"error": NO_BACKEND}
        try:
            r = await self.backend.play(name, query, kind, by)
        except BackendError as e:
            return {"error": str(e)}
        except Exception as e:  # noqa: BLE001
            log.warning("%s: music play failed: %s", name, e)
            return {"error": "Music Assistant didn't answer."}
        if r.get("error"):
            return {"error": str(r["error"])}
        out = {"ok": True, "title": _text(r.get("title") or query), "kind": r.get("kind") or kind,
               **({"artist": _text(r["artist"])} if r.get("artist") else {})}
        d = self.dev(name)
        if d.volume == 0:
            # a new play at volume 0 would be silent (Dec 25 2026, the Satellite1): back to the last level it was
            # heard at, else WAKE_VOLUME, and the reply says so
            level = d.audible or WAKE_VOLUME
            v = await self.control(name, "volume", level)
            if v.get("ok"):
                out.update(volume=level, note=f"The volume was at 0, so I turned it up to {level}.")
        return out

    async def stop(self, name: str) -> dict[str, Any]:
        """Stop the music here: on the device at once, and on Music Assistant's queue when it can be reached."""
        if (e := self._check(name)):
            return {"error": e}
        was = await self._stop_here(name)
        if self.backend is not None and self.backend.connected:
            try:
                await self.backend.command(name, "stop")
            except Exception as e:  # noqa: BLE001
                log.info("%s: Music Assistant didn't take the stop: %s", name, e)
        return {"ok": True, "was_playing": was}

    async def step(self, name: str, change: int) -> dict[str, Any]:
        """Louder or quieter by `change` levels: never below 1 (you can still hear it; 0 only when asked for by
        level) or above MAX_VOLUME, and at either end it says so (Dec 25 2026: "turn it down" at 1 went to 0)."""
        if (e := self._check(name)):
            return {"error": e}
        d = self.dev(name)
        if change < 0 and d.volume <= 1:
            return {"ok": True, "volume": d.volume, "lowest": True,
                    "note": OFF_NOTE if d.volume == 0 else LOWEST_ALREADY}
        if change > 0 and d.volume >= MAX_VOLUME:
            return {"ok": True, "volume": d.volume, "loudest": True, "note": "It's already as loud as it goes."}
        new = max(1 if d.volume >= 1 else 0, min(MAX_VOLUME, d.volume + change))
        r = await self.control(name, "volume", new)
        if r.get("ok") and change < 0 and new == 1:
            r = {**r, "lowest": True, "note": LOWEST_NOTE}
        return r

    async def control(self, name: str, action: str, level: float | None = None) -> dict[str, Any]:
        """pause, resume, next, previous, stop, louder, quieter, volume (level 0-10)."""
        if (e := self._check(name)):
            return {"error": e}
        d = self.dev(name)
        if action == "stop":
            return await self.stop(name)
        if action in ("volume", "louder", "quieter"):
            if action != "volume":
                return await self.step(name, 1 if action == "louder" else -1)
            if level is None:
                return {"error": "volume needs a level from 0 to 10"}
            new = max(0, min(MAX_VOLUME, int(round(float(level)))))
            d.volume = new
            if new > 0:
                d.audible = new
            log.info("%s: music media.volume %d", name, new)
            await self._send(name, {"t": "media.volume", "level": new})
            if self.backend is not None and self.backend.connected:
                try:
                    await self.backend.command(name, "volume", new * 10)
                except Exception as e:  # noqa: BLE001
                    log.info("%s: Music Assistant didn't take the volume: %s", name, e)
            return {"ok": True, "volume": new}
        if action not in ("pause", "resume", "next", "previous"):
            return {"error": f"unknown action {action}"}
        if not d.active and action != "resume":
            return {"error": "No music is playing here."}
        if self.backend is None or not self.backend.connected:
            if action in ("pause", "resume"):        # the device can do these by itself
                await self._send(name, {"t": f"media.{action}"})
                return {"ok": True, "action": action}
            return {"error": "I can't reach Music Assistant right now." if self.backend else NO_BACKEND}
        try:
            await self.backend.command(name, action)
        except BackendError as e:
            return {"error": str(e)}
        except Exception as e:  # noqa: BLE001
            log.warning("%s: music %s failed: %s", name, action, e)
            return {"error": "Music Assistant didn't answer."}
        return {"ok": True, "action": action}

    def now_playing(self, name: str) -> dict[str, Any]:
        """{"state", "volume", "title"?, "artist"?, "album"?}: the device's state, the queue's titles (outside
        text)."""
        d = self.dev(name)
        out: dict[str, Any] = {"state": d.state if d.online else "unavailable", "volume": d.volume}
        np = None
        if self.backend is not None and d.active:
            try:
                np = self.backend.now_playing(name)
            except Exception:  # noqa: BLE001
                np = None
        src = np or ({"title": d.title, "artist": d.artist, "album": d.album} if d.active else {})
        for k in ("title", "artist", "album"):
            if src.get(k):
                out[k] = _text(src[k])
        return out

    async def close(self) -> None:
        try:
            if self.backend is not None and hasattr(self.backend, "close"):
                try:
                    await self.backend.close()
                except Exception as e:  # noqa: BLE001 - shutting down anyway
                    log.info("music backend close: %s", e)
        finally:
            await self.relay.close()      # the device's /media streams end, even if the backend's close was cut
