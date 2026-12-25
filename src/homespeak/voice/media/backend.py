# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""What Homespeak needs from Music Assistant, behind one interface, and the fake the tests and evals use.

Music Assistant finds the music, keeps the queue and skips, decodes Apple Music and encodes in the format asked for
on each player. Homespeak is one Music Assistant player per device with a speaker (`caps.media`): registered while
the device is linked, unavailable while it is offline, named and placed from devices.yaml. Music Assistant drives
the player the way it drives any player: it says "play this stream URL", "pause", "stop", "volume 40", and
Homespeak passes that on to the device (controller.py) and the device's `media.state` back.

How Homespeak becomes a Music Assistant player (its Sendspin player API, or a renderer it finds by itself) is
settled with the Music Assistant login; that client goes behind this interface. Until it is set up the server has
no backend: device music says so, and music on Home Assistant's speakers works as before.

Commands to the player (`on_command(device, cmd)`):
  {"cmd": "play", "url": <the upstream stream>, "title"?, "artist"?, "album"?}, {"cmd": "pause"}, {"cmd": "resume"},
  {"cmd": "stop"}, {"cmd": "volume", "level": 0-100}
"""
from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

from .formats import Format

OnCommand = Callable[[str, dict[str, Any]], Awaitable[None]]
ACTIONS = ("pause", "resume", "next", "previous", "stop", "volume")


# a skip Music Assistant can't make: said, not taken and ignored (a station, the end of the queue)
NO_SKIP_RADIO = "It's a radio station: it can't skip."
NO_NEXT = "That's the last thing in the queue: there's nothing after it."
NO_PREVIOUS = "That's the first thing in the queue: there's nothing before it."


class BackendError(Exception):
    """Music Assistant didn't do it (unreachable, refused): the message is safe to say."""


class MusicBackend(Protocol):
    on_command: OnCommand | None

    @property
    def connected(self) -> bool: ...

    async def register(self, device: str, name: str, room: str, fmt: Format) -> None:
        """The device's player is there and available, taking `fmt` (registers it the first time)."""

    async def unavailable(self, device: str) -> None:
        """The device's link went: its player shows unavailable (it isn't removed)."""

    async def play(self, device: str, query: str, kind: str, by: str | None) -> dict[str, Any]:
        """Find `query` and play it on the device's player, replacing its queue. {"title", "artist"?, "kind"}, or
        {"error": ...} when nothing matches. Raises BackendError when Music Assistant can't be asked."""

    async def command(self, device: str, action: str, level: int | None = None) -> None:
        """pause, resume, next, previous, stop on the device's queue; volume with level 0-100."""

    async def report(self, device: str, state: dict[str, Any]) -> None:
        """The device's media.state, so Music Assistant's player (and its app) show the truth."""

    def now_playing(self, device: str) -> dict[str, Any] | None:
        """{"title", "artist"?, "album"?} of the queue's current item, or None."""


@dataclass
class FakeItem:
    name: str
    kind: str                                  # artist | album | track | playlist | radio
    artist: str = ""
    tracks: list[str] = field(default_factory=list)


FAKE_LIBRARY = [
    FakeItem("Norah Jones", "artist", "Norah Jones", ["Don't Know Why", "Come Away with Me", "Sunrise"]),
    FakeItem("Come Away with Me", "track", "Norah Jones", ["Come Away with Me"]),
    FakeItem("Kind of Blue", "album", "Miles Davis", ["So What", "Freddie Freeloader", "Blue in Green"]),
    FakeItem("Miles Davis", "artist", "Miles Davis", ["So What", "All Blues"]),
    FakeItem("Chill Evening", "playlist", "", ["Weightless", "Night Owl"]),
    FakeItem("KEXP", "radio", "", ["KEXP live"]),
]


@dataclass
class FakeQueue:
    item: FakeItem
    index: int = 0
    state: str = "playing"


class FakeMusicAssistant:
    """A Music Assistant that keeps a queue per player and drives the players like the real one: play_media sends
    the player a stream URL (`stream_base`/<device>/<n>.<codec>), skip sends the next one, pause/stop are passed on.
    `calls` records what Homespeak asked; `reports` what it passed on from the devices."""

    def __init__(self, library: list[FakeItem] | None = None, stream_base: str = "http://music-assistant.invalid:8097",
                 connected: bool = True):
        self.library = list(FAKE_LIBRARY if library is None else library)
        self.stream_base = stream_base.rstrip("/")
        self._connected = connected
        self.on_command: OnCommand | None = None
        self.players: dict[str, dict[str, Any]] = {}      # device -> {name, room, format, available}
        self.queues: dict[str, FakeQueue] = {}
        self.calls: list[tuple[Any, ...]] = []
        self.reports: list[tuple[str, dict[str, Any]]] = []
        self.volume: dict[str, int] = {}
        self._n = 0

    @property
    def connected(self) -> bool:
        return self._connected

    def set_connected(self, on: bool) -> None:
        self._connected = on

    def _need(self) -> None:
        if not self._connected:
            raise BackendError("I can't reach Music Assistant right now.")

    async def register(self, device: str, name: str, room: str, fmt: Format) -> None:
        self.calls.append(("register", device, fmt.codec))
        self.players[device] = {"name": name, "room": room, "format": fmt, "available": True}

    async def unavailable(self, device: str) -> None:
        self.calls.append(("unavailable", device))
        if device in self.players:
            self.players[device]["available"] = False

    def _find(self, query: str, kind: str, by: str | None) -> FakeItem | None:
        q = query.lower().strip()
        if kind == "genre":            # as Music Assistant's: the genre in the name, a playlist first; a station last
            order = {"playlist": 0, "album": 1, "track": 2, "artist": 3, "radio": 4}
            named = [i for i in self.library if q and q in i.name.lower()]
            return min(named, key=lambda i: order.get(i.kind, 5), default=None)
        items = [i for i in self.library if kind in ("any", "") or i.kind == kind] or self.library
        if by:
            items = [i for i in items if by.lower() in i.artist.lower()] or items
        best = max(items, key=lambda i: (i.name.lower() == q,
                                         difflib.SequenceMatcher(None, q, i.name.lower()).ratio()), default=None)
        if best is None or (best.name.lower() != q and difflib.SequenceMatcher(None, q, best.name.lower()).ratio()
                            < 0.75):
            return None
        return best

    async def _send(self, device: str, cmd: dict[str, Any]) -> None:
        if self.on_command is not None:
            await self.on_command(device, cmd)

    async def _play_current(self, device: str) -> None:
        qu = self.queues[device]
        fmt = self.players[device]["format"]
        self._n += 1
        await self._send(device, {"cmd": "play", "url": f"{self.stream_base}/{device}/{self._n}.{fmt.codec}",
                                  "title": qu.item.tracks[qu.index] if qu.item.tracks else qu.item.name,
                                  **({"artist": qu.item.artist} if qu.item.artist else {}),
                                  **({"album": qu.item.name} if qu.item.kind == "album" else {})})

    async def play(self, device: str, query: str, kind: str, by: str | None) -> dict[str, Any]:
        self._need()
        self.calls.append(("play", device, query, kind, by))
        if device not in self.players or not self.players[device]["available"]:
            raise BackendError("That speaker isn't connected to Music Assistant.")
        item = self._find(query, kind, by)
        if item is None:
            return {"error": f"I couldn't find {query} to play."}
        self.queues[device] = FakeQueue(item)
        await self._play_current(device)
        return {"title": item.name, "kind": item.kind, **({"artist": item.artist} if item.artist else {})}

    async def command(self, device: str, action: str, level: int | None = None) -> None:
        self._need()
        self.calls.append(("command", device, action, *([level] if level is not None else [])))
        qu = self.queues.get(device)
        if action == "volume":
            self.volume[device] = int(level or 0)
            await self._send(device, {"cmd": "volume", "level": int(level or 0)})
        elif qu is None:
            return
        elif action in ("next", "previous"):
            if qu.item.kind == "radio":
                raise BackendError(NO_SKIP_RADIO)
            if action == "next" and qu.index >= len(qu.item.tracks) - 1:
                raise BackendError(NO_NEXT)
            if action == "previous" and qu.index <= 0:
                raise BackendError(NO_PREVIOUS)
            qu.index += 1 if action == "next" else -1
            qu.state = "playing"
            await self._play_current(device)
        elif action == "stop":
            qu.state = "stopped"
            await self._send(device, {"cmd": "stop"})
        elif action == "pause":
            qu.state = "paused"
            await self._send(device, {"cmd": "pause"})
        elif action == "resume":
            qu.state = "playing"
            await self._send(device, {"cmd": "resume"})

    async def report(self, device: str, state: dict[str, Any]) -> None:
        self.reports.append((device, dict(state)))

    def now_playing(self, device: str) -> dict[str, Any] | None:
        qu = self.queues.get(device)
        if qu is None or qu.state == "stopped":
            return None
        return {"title": qu.item.tracks[qu.index] if qu.item.tracks else qu.item.name,
                **({"artist": qu.item.artist} if qu.item.artist else {}),
                **({"album": qu.item.name} if qu.item.kind == "album" else {})}
