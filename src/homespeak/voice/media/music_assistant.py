# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The real Music Assistant behind MusicBackend: one Sendspin player per Homespeak device (D120, item 272).

Music Assistant 2.10 plays to its own players over Sendspin, the Open Home Foundation's audio protocol: a player
dials `ws://<music assistant>:8927/sendspin` and Music Assistant pushes it the stream (`stream/start` with the
format, then audio frames, `stream/end`). Homespeak is that player, one per device that says `caps.media`: a
Sendspin client (aiosendspin) named after the device, with a key of its own kept in the data directory, so the
device stays the same player in Music Assistant across restarts. Homespeak plays to that player's queue: in
Music Assistant 2.10 a "universal player" (`up…`) wrapped around it, in 2.11 the native Sendspin player (`up…`)
itself (`is_ours`).

- **Music goes to the device as one FLAC stream.** Sendspin's FLAC frames, after the STREAMINFO header Music
  Assistant sends with `stream/start`, are a FLAC file as it streams: the relay (relay.py) serves them at
  `/media/<id>` as they come, and the device plays it like any other URL. PCM (for a device that lists only WAV)
  goes out behind a WAV header.
- **Every stream is a new play.** Music Assistant ends the stream on pause, skip and stop, and starts a new one on
  resume, skip and play. A start is a `play` to the controller (a fresh `/media/` id, so the device drops what it
  had buffered and a skip is heard at once). An end that no start follows within END_GRACE is a pause or a stop:
  the queue's state says which. On a skip (an end and a start, or a `stream/clear`) the old stream isn't cut: it
  goes on SWITCH_LINGER more, so the device's player stops it itself on the new play. A stream that ends under it
  is a track that finished, and ESPHome's player then moves its playlist past the new URL and plays nothing (the
  Satellite1, Dec 24 2026).
- **Searching and the queue** go over Music Assistant's HTTP API (`POST /api`, the token as a Bearer): music/search,
  player_queues/play_media, pause, resume, next, previous, stop.
- **Volume** is the player's: Music Assistant's volume slider is a Sendspin `server/command`, passed on as a
  `volume` command; the device's level is reported back in the player's state.

Nothing secret is logged. The token comes from the environment (MUSIC_ASSISTANT_TOKEN) and goes only in the
Authorization header to MUSIC_ASSISTANT_URL; the Sendspin port needs no login (Music Assistant lets any player on
the LAN connect, as its web player does).
"""
from __future__ import annotations

import asyncio
import collections
import difflib
import logging
import os
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout

from .backend import NO_NEXT, NO_PREVIOUS, NO_SKIP_RADIO, BackendError, OnCommand
from .formats import Format

log = logging.getLogger(__name__)

SENDSPIN_PORT = 8927
END_GRACE = 1.0              # s: a stream/end followed by a start this soon is a skip, not a pause or stop
SWITCH_LINGER = 1.0          # s: on a skip the old stream goes on this long (the device stops it itself)
PAUSE_WINDOW = 10.0          # s: an end this soon after Homespeak asked for a pause is that pause
FEED_MAX = 8 * 1024 * 1024   # bytes held for a device that isn't reading (then the oldest go)
BUFFER_CAPACITY = 512_000    # bytes Music Assistant may send ahead (about 4 s of FLAC)
DISCONNECT_S = 1.5           # s: a Sendspin goodbye that takes longer is dropped (under app.SHUTDOWN_STEP_S)
PLAYER_WAIT = 20.0           # s: how long a new player waits for Music Assistant's universal player
RETRY = (2, 5, 15, 30, 60)   # s between Sendspin reconnects
KINDS = {"artist": "artist", "album": "album", "track": "track", "playlist": "playlist", "radio": "radio"}
ANY_ORDER = ("artist", "album", "playlist", "track", "radio")   # an exact name match, in this order, for kind "any"
GENRE_ORDER = ("playlist", "album", "track")   # a genre or mood ("some jazz"): music that can skip, not a station
UNREACHABLE = "I can't reach Music Assistant right now."
NOT_LINKED = "That speaker isn't connected to Music Assistant yet."


def sendspin_url(url: str) -> str:
    """ws://<Music Assistant's host>:8927/sendspin, from its API URL."""
    u = urlsplit(url)
    host = u.hostname or "localhost"
    h = f"[{host}]" if ":" in host else host
    return f"ws://{h}:{SENDSPIN_PORT}/sendspin"


def is_ours(p: dict[str, Any], peer_id: str) -> bool:
    """Whether Music Assistant's player `p` is the one to play to for the Sendspin client `peer_id`.

    - Music Assistant 2.10: a universal player (`up…`, made about 15 s after a new client first connects) whose
      `output_protocols` list the client. The client's own protocol player (its id is the peer id) takes no
      play_media (a 500), so it is never the one.
    - Music Assistant 2.11: the client is a native Sendspin player (`up…`, provider `sendspin`): the client is its
      `protocols` entry with role `native`, and its device identifier. No universal player is made.
    """
    if not peer_id or not p.get("player_id") or p.get("player_id") == peer_id:
        return False
    if p.get("provider") == "universal_player":
        return any(isinstance(o, dict) and o.get("output_protocol_id") == peer_id
                   for o in p.get("output_protocols") or [])
    if p.get("provider") == "sendspin":
        if any(isinstance(x, dict) and x.get("protocol_id") == peer_id and x.get("role") == "native"
               for x in p.get("protocols") or []):
            return True
        ids = (p.get("device_info") or {}).get("identifiers") or {}
        return isinstance(ids, dict) and ids.get("uuid") == peer_id
    return False


def wav_header(rate: int, channels: int, bits: int) -> bytes:
    """A WAV header for a stream with no known length (the sizes at their maximum)."""
    block = channels * bits // 8
    return (b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * block, block, bits) +
            b"data" + struct.pack("<I", 0xFFFFFFFF))


class Feed:
    """One Sendspin stream, as the bytes of a file: the header, then the frames as they come. The relay reads it
    (`source`); a second read (the device refetched) starts again at the header and goes on from where the frames
    are now."""

    def __init__(self, content_type: str):
        self.content_type = content_type
        self.header: bytes | None = None
        self.chunks: collections.deque[bytes] = collections.deque()
        self.size = 0
        self.pushed = 0
        self.dropped = 0
        self.ended = False
        self._wake = asyncio.Event()

    def push(self, data: bytes, header: bytes | None = None) -> None:
        if self.ended:
            return
        if self.header is None and header:
            self.header = header
        self.chunks.append(data)
        self.size += len(data)
        self.pushed += len(data)
        while self.size > FEED_MAX and len(self.chunks) > 1:      # nobody is reading: keep the newest
            old = self.chunks.popleft()
            self.size -= len(old)
            self.dropped += len(old)
        self._wake.set()

    def end(self) -> None:
        self.ended = True
        self._wake.set()

    async def source(self) -> AsyncIterator[bytes]:
        sent_header = False
        while True:
            if self.chunks and (sent_header or self.header is not None):
                if not sent_header:
                    sent_header = True
                    yield self.header or b""
                    continue
                data = self.chunks.popleft()
                self.size -= len(data)
                yield data
                continue
            if self.ended:
                return
            self._wake.clear()
            await self._wake.wait()


@dataclass
class Link:
    """A device's Sendspin player."""
    device: str
    name: str
    fmt: Format
    want: bool = True                       # the device is linked: keep the player connected
    client: Any = None
    peer_id: str = ""                       # its Sendspin id: Music Assistant's protocol player
    player_id: str = ""                     # Music Assistant's universal player (its queue)
    task: asyncio.Task | None = None
    down: asyncio.Event = field(default_factory=asyncio.Event)
    feed: Feed | None = None
    end_task: asyncio.Task | None = None
    volume: int = 40                        # 0-100, as Music Assistant shows it
    meta: dict[str, str] = field(default_factory=dict)
    up: bool = False                        # connected to Music Assistant now
    paused_at: float = -1e9                 # when Homespeak last asked for a pause (loop time)


def make_sendspin_client(link: Link, key_path: Path) -> Any:
    """The aiosendspin client for a device's player, with its own key (made the first time, kept 0600)."""
    from aiosendspin.client import SendspinClient
    from aiosendspin.models.core import DeviceInfo
    from aiosendspin.models.player import ClientHelloPlayerSupport, SupportedAudioFormat
    from aiosendspin.models.types import AudioCodec, PlayerCommand, Roles
    from aiosendspin.noise.keys import Identity, b64url_decode
    from aiosendspin.noise.trust_store import InMemoryClientPairingStore

    try:
        identity = Identity.from_private_bytes(b64url_decode(key_path.read_text().strip()))
    except FileNotFoundError:
        identity = Identity.generate()
        key_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(key_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(identity.private_b64u)
    codec = AudioCodec.FLAC if link.fmt.codec == "flac" else AudioCodec.PCM
    return SendspinClient(
        identity=identity, client_name=link.name, roles=[Roles.PLAYER, Roles.METADATA],
        pairing_store=InMemoryClientPairingStore(),
        device_info=DeviceInfo(product_name="Homespeak device", manufacturer="Homespeak"),
        player_support=ClientHelloPlayerSupport(
            supported_formats=[SupportedAudioFormat(codec=codec, channels=link.fmt.channels,
                                                    sample_rate=link.fmt.rate, bit_depth=16)],
            buffer_capacity=BUFFER_CAPACITY),
        initial_volume=link.volume, state_supported_commands=[PlayerCommand.VOLUME, PlayerCommand.MUTE])


def _s(v: Any) -> str:
    return v if isinstance(v, str) else ""


class MusicAssistant:
    """MusicBackend on a real Music Assistant (2.10, Sendspin players)."""

    codecs = ("flac", "wav")        # what Sendspin makes that a device plays (no MP3)

    def __init__(self, url: str, token: str, key_dir: Path, sendspin: str | None = None,
                 session: Callable[[], ClientSession] | None = None,
                 client_factory: Callable[[Link, Path], Any] = make_sendspin_client,
                 end_grace: float = END_GRACE, retry: tuple[float, ...] = RETRY,
                 switch_linger: float = SWITCH_LINGER):
        self.url = url.rstrip("/")
        self._token = token
        self.sendspin = sendspin or sendspin_url(url)
        self.key_dir = key_dir
        self._session_factory = session
        self._session: ClientSession | None = None
        self.client_factory = client_factory
        self.end_grace = end_grace
        self.switch_linger = switch_linger
        self.retry = retry
        self.on_command: OnCommand | None = None
        self.links: dict[str, Link] = {}
        self._ok = True
        self._tasks: set[asyncio.Task] = set()

    # ---- the HTTP API ----
    @property
    def connected(self) -> bool:
        return self._ok

    def session(self) -> ClientSession:
        if self._session_factory is not None:
            return self._session_factory()
        if self._session is None or self._session.closed:
            self._session = ClientSession()
        return self._session

    async def api(self, command: str, **args: Any) -> Any:
        try:
            async with self.session().post(f"{self.url}/api", json={"command": command, "args": args},
                                           headers={"Authorization": f"Bearer {self._token}"},
                                           timeout=ClientTimeout(total=20)) as r:
                if r.status in (401, 403):
                    self._ok = True
                    log.warning("Music Assistant refused %s (%d): check MUSIC_ASSISTANT_TOKEN", command, r.status)
                    raise BackendError("Music Assistant refused Homespeak's login.")
                if r.status != 200:
                    text = (await r.text())[:120]
                    log.warning("Music Assistant %s: %d %s", command, r.status, text)
                    raise BackendError("Music Assistant couldn't do that.")
                self._ok = True
                return await r.json(content_type=None)
        except (ClientError, asyncio.TimeoutError, OSError) as e:
            self._ok = False
            log.warning("Music Assistant %s: %s", command, type(e).__name__)
            raise BackendError(UNREACHABLE) from None

    # ---- each device's player ----
    def _spawn(self, coro: Any) -> asyncio.Task:
        t = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    async def _send(self, device: str, cmd: dict[str, Any]) -> None:
        if self.on_command is not None:
            await self.on_command(device, cmd)

    async def register(self, device: str, name: str, room: str, fmt: Format) -> None:
        link = self.links.get(device)
        if link is None:
            link = self.links[device] = Link(device, name, fmt)
        elif link.fmt != fmt or link.name != name:
            link.fmt, link.name = fmt, name
            if link.client is not None:      # a new format or name: the player says hello again
                await self._disconnect(link)
        link.want = True
        if link.task is None or link.task.done():
            link.task = self._spawn(self._run(link))

    async def unavailable(self, device: str) -> None:
        link = self.links.get(device)
        if link is None:
            return
        link.want = False
        if link.task is not None:
            link.task.cancel()
        self._end_feed(link)
        await self._disconnect(link)

    async def _disconnect(self, link: Link) -> None:
        c, link.client, link.up = link.client, None, False
        link.down.set()
        if c is not None:
            try:
                # its goodbye waits for Music Assistant's close: never longer than this (the server's shutdown)
                await asyncio.wait_for(c.disconnect(), DISCONNECT_S)
            except Exception as e:  # noqa: BLE001 - it is going anyway (a timeout too)
                log.debug("%s: Sendspin disconnect: %s", link.device, type(e).__name__)

    async def _run(self, link: Link) -> None:
        """Keep the device's player connected while the device is linked."""
        attempt = 0
        while link.want:
            link.down.clear()
            try:
                await self._connect(link)
                attempt = 0
                await link.down.wait()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - Music Assistant away or restarting: try again later
                log.info("%s: Music Assistant player didn't connect: %s", link.device, type(e).__name__)
            link.up = False
            if link.client is not None:
                await self._disconnect(link)
            if not link.want:
                return
            await asyncio.sleep(self.retry[min(attempt, len(self.retry) - 1)])
            attempt += 1

    async def _connect(self, link: Link) -> None:
        c = self.client_factory(link, self.key_dir / f"{link.device}.key")
        link.client = c
        link.peer_id = c.identity.peer_id
        c.add_stream_start_listener(lambda m: self._on_start(link, c, m))
        c.add_audio_chunk_listener(lambda ts, data, fmt, ahead: self._on_chunk(link, c, data, fmt))
        c.add_stream_end_listener(lambda roles: self._on_end(link, c, roles))
        c.add_stream_clear_listener(lambda roles: self._on_clear(link, c, roles))
        c.add_metadata_listener(lambda p: self._on_metadata(link, p))
        c.add_server_command_listener(lambda p: self._on_server_command(link, c, p))
        c.add_disconnect_listener(lambda: link.down.set() if link.client is c else None)
        await c.set_unpaired_access(enabled=True)     # Music Assistant hasn't paired with us, and needn't
        await c.connect(self.sendspin)
        link.up = True
        log.info("%s: Music Assistant player %r connected", link.device, link.name)
        if not link.player_id:
            self._spawn(self._find_player(link, wait=PLAYER_WAIT))

    async def _find_player(self, link: Link, wait: float = 0.0) -> str:
        """The Music Assistant player whose queue plays to the device's Sendspin client (`is_ours`)."""
        loop = asyncio.get_running_loop()
        until = loop.time() + wait
        while True:
            try:
                players = await self.api("players/all")
            except BackendError:
                players = []
            for p in players if isinstance(players, list) else []:
                if isinstance(p, dict) and is_ours(p, link.peer_id):
                    link.player_id = str(p.get("player_id") or "")
                    log.info("%s: Music Assistant player %s", link.device, link.player_id)
                    return link.player_id
            if loop.time() >= until or not link.want:
                return ""
            await asyncio.sleep(2)

    # ---- what Music Assistant sends the player ----
    def _on_start(self, link: Link, c: Any, msg: Any) -> None:
        if link.client is not c:
            return
        player = getattr(getattr(msg, "payload", None), "player", None)
        if player is None:
            return
        log.info("%s: Sendspin stream start%s", link.device, " (a skip)" if link.end_task is not None else "")
        if link.end_task is not None:                 # an end and then a start: a skip
            link.end_task.cancel()
            link.end_task = None
        link.paused_at = -1e9
        self._new_feed(link)

    def _new_feed(self, link: Link) -> None:
        old = link.feed
        if old is not None and not old.ended:        # a skip: the device stops the old one on the new play
            asyncio.get_running_loop().call_later(self.switch_linger, old.end)
        feed = link.feed = Feed(link.fmt.content_type)
        self._spawn(self._send(link.device, {"cmd": "play", "source": feed.source,
                                             "content_type": feed.content_type, **link.meta}))

    def _on_chunk(self, link: Link, c: Any, data: bytes, fmt: Any) -> None:
        if link.client is not c or link.feed is None:
            return
        header = None
        if link.feed.header is None:
            codec = getattr(getattr(fmt, "codec", None), "value", "")
            if codec == "flac":
                header = getattr(fmt, "codec_header", None) or None
            elif codec == "pcm":
                pcm = fmt.pcm_format
                header = wav_header(pcm.sample_rate, pcm.channels, pcm.bit_depth)
        link.feed.push(data, header)

    def _end_feed(self, link: Link) -> None:
        if link.end_task is not None:
            link.end_task.cancel()
            link.end_task = None
        if link.feed is not None:
            link.feed.end()
            link.feed = None

    def _on_end(self, link: Link, c: Any, roles: list[str] | None) -> None:
        if link.client is not c or (roles is not None and "player" not in roles):
            return
        f = link.feed
        log.info("%s: Sendspin stream end (%s)", link.device,
                 f"{f.pushed} bytes, {f.dropped} dropped" if f is not None else "no stream")
        # the feed stays open: a start within END_GRACE is a skip (the old stream lingers, _new_feed); none, and
        # _ended ends it
        if link.end_task is None:
            link.end_task = self._spawn(self._ended(link))

    async def _ended(self, link: Link) -> None:
        """No new stream came: Music Assistant paused or stopped this player. It pauses a Sendspin player by
        stopping it (the queue goes idle and keeps the position for a resume), so a pause Homespeak asked for just
        before is a pause; otherwise the queue's state says (a pause from Music Assistant's app is a stop here,
        and a resume from either side starts a new stream all the same)."""
        await asyncio.sleep(self.end_grace)
        link.end_task = None
        if link.feed is not None:
            link.feed.end()
            link.feed = None
        if asyncio.get_running_loop().time() - link.paused_at < PAUSE_WINDOW:
            await self._send(link.device, {"cmd": "pause"})
            return
        state = ""
        if link.player_id:
            try:
                q = await self.api("player_queues/get", queue_id=link.player_id)
                state = _s((q or {}).get("state"))
            except BackendError:
                pass
        if state != "paused":
            link.meta = {}
        await self._send(link.device, {"cmd": "pause" if state == "paused" else "stop"})

    def _on_clear(self, link: Link, c: Any, roles: list[str] | None) -> None:
        """A seek: what the device holds is from before it, so it gets a fresh stream."""
        if link.client is c and link.feed is not None and (roles is None or "player" in roles):
            self._new_feed(link)

    def _on_metadata(self, link: Link, payload: Any) -> None:
        md = getattr(payload, "metadata", None)
        if md is None or not hasattr(md, "title"):
            return
        meta = {k: _s(getattr(md, k, None)) for k in ("title", "artist", "album")}
        if meta.get("title"):
            link.meta = {k: v for k, v in meta.items() if v}

    def _on_server_command(self, link: Link, c: Any, payload: Any) -> None:
        p = getattr(payload, "player", None)
        if link.client is not c or p is None:
            return
        cmd = getattr(getattr(p, "command", None), "value", "")
        if cmd == "volume" and isinstance(p.volume, int):
            link.volume = max(0, min(100, p.volume))
            self._spawn(self._send(link.device, {"cmd": "volume", "level": link.volume}))
            self._spawn(self._state(link))
        elif cmd == "mute" and isinstance(p.mute, bool):
            self._spawn(self._send(link.device, {"cmd": "volume", "level": 0 if p.mute else link.volume}))

    async def _state(self, link: Link) -> None:
        if link.client is None or not link.up:
            return
        try:
            await link.client.send_player_state(available=True, volume=link.volume, muted=False)
        except Exception as e:  # noqa: BLE001 - it went: the next connect says it again
            log.debug("%s: Sendspin state: %s", link.device, e)

    # ---- the tools' requests ----
    async def _player(self, device: str) -> Link:
        link = self.links.get(device)
        if link is None or not link.up:
            raise BackendError(NOT_LINKED)
        if not link.player_id and not await self._find_player(link):
            raise BackendError(NOT_LINKED)
        return link

    async def find(self, query: str, kind: str, by: str | None) -> dict[str, Any] | None:
        if kind == "genre":
            return await self._find_genre(query)
        types = [KINDS[kind]] if kind in KINDS else list(ANY_ORDER)
        q = " ".join(p for p in (query, by if kind in ("album", "track") else None) if p)
        res = await self.api("music/search", search_query=q, media_types=types, limit=8)
        if not isinstance(res, dict):
            return None
        want = query.lower().strip()
        found: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        for t in types:
            for i, item in enumerate(res.get("radio" if t == "radio" else t + "s") or []):
                if not isinstance(item, dict) or not item.get("uri") or item.get("is_playable") is False:
                    continue
                name = _s(item.get("name")).lower()
                artists = " ".join(_s(a.get("name")) for a in item.get("artists") or [] if isinstance(a, dict))
                by_ok = not by or by.lower() in artists.lower() or t == "artist"
                ratio = difflib.SequenceMatcher(None, want, name).ratio()
                found.append(((by_ok, name == want, ratio, -ANY_ORDER.index(t), -i), item))
        if not found:
            return None
        key, best = max(found, key=lambda f: f[0])
        if kind == "any" and _s(best.get("media_type")) == "radio" and not key[1]:
            # a station only when it's the name asked for: other music that matches can skip, a station can't
            rest = [f for f in found if _s(f[1].get("media_type")) != "radio" and f[0][0] == key[0]
                    and (f[0][1] or f[0][2] >= 0.5)]
            if rest:
                key, best = max(rest, key=lambda f: f[0])
        if not key[1] and key[2] < 0.5 and kind == "any":
            return None
        return best

    async def _find_genre(self, query: str) -> dict[str, Any] | None:
        """A genre or mood: a playlist with it in the name (else Music Assistant's first playlist for it), then an
        album or a track; a radio station only when there's nothing else, since a station can't skip."""
        want = query.lower().strip()
        res = await self.api("music/search", search_query=query, media_types=list(GENRE_ORDER), limit=8)
        res = res if isinstance(res, dict) else {}
        by_kind = {t: [i for i in res.get(t + "s") or []
                       if isinstance(i, dict) and i.get("uri") and i.get("is_playable") is not False]
                   for t in GENRE_ORDER}
        for t in GENRE_ORDER:                  # one with the genre in its name, a playlist first
            named = [i for i in by_kind[t] if want and want in _s(i.get("name")).lower()]
            if named:
                return max(named, key=lambda i: difflib.SequenceMatcher(None, want, _s(i.get("name")).lower()).ratio())
        for t in GENRE_ORDER:                  # else what Music Assistant ranked first for it
            if by_kind[t]:
                return by_kind[t][0]
        res = await self.api("music/search", search_query=query, media_types=["radio"], limit=8)
        stations = [i for i in (res.get("radio") or [] if isinstance(res, dict) else [])
                    if isinstance(i, dict) and i.get("uri") and i.get("is_playable") is not False]
        return stations[0] if stations else None

    async def play(self, device: str, query: str, kind: str, by: str | None) -> dict[str, Any]:
        link = await self._player(device)
        item = await self.find(query, kind, by)
        if item is None:
            return {"error": f"I couldn't find {query} to play."}
        link.meta = {}                  # the old titles aren't this music's (Sendspin's come just after the start)
        await self.api("player_queues/play_media", queue_id=link.player_id, media=item["uri"], option="replace")
        artists = [_s(a.get("name")) for a in item.get("artists") or [] if isinstance(a, dict)]
        return {"title": _s(item.get("name")) or query, "kind": _s(item.get("media_type")) or kind,
                **({"artist": artists[0]} if artists and artists[0] else {})}

    async def command(self, device: str, action: str, level: int | None = None) -> None:
        link = self.links.get(device)
        if action == "volume":
            if link is not None and level is not None:
                link.volume = max(0, min(100, int(level)))
                await self._state(link)
            return
        link = await self._player(device)
        if action == "pause":
            link.paused_at = asyncio.get_running_loop().time()
            await self._send(device, {"cmd": "pause"})     # now, not after the seconds the device holds
        if action not in ("pause", "resume", "next", "previous", "stop"):
            raise BackendError(f"unknown action {action}")
        if action in ("next", "previous"):
            await self._can_skip(link, action)
        await self.api(f"player_queues/{action}", queue_id=link.player_id)

    async def _can_skip(self, link: Link, action: str) -> None:
        """A skip Music Assistant can't make says so (it would take it and do nothing): a radio station, or nothing
        after (or before) what plays. The queue unknown: try it."""
        try:
            q = await self.api("player_queues/get", queue_id=link.player_id)
        except BackendError:
            return
        if not isinstance(q, dict):
            return
        cur = q.get("current_item") if isinstance(q.get("current_item"), dict) else {}
        media = cur.get("media_item") if isinstance(cur.get("media_item"), dict) else {}
        if _s(media.get("media_type") or cur.get("media_type")) == "radio":
            raise BackendError(NO_SKIP_RADIO)
        items, index = q.get("items"), q.get("current_index")
        if not isinstance(items, int) or _s(q.get("repeat_mode")) == "all":      # all goes round; one doesn't
            return
        if action == "next" and (q.get("dont_stop_the_music_enabled") or q.get("radio_source")):
            return                             # Music Assistant adds more music at the end: let it
        if items <= 0:
            raise BackendError(NO_NEXT if action == "next" else NO_PREVIOUS)
        if not isinstance(index, int):
            return
        if action == "next" and index >= items - 1:
            raise BackendError(NO_NEXT)
        if action == "previous" and index <= 0:
            raise BackendError(NO_PREVIOUS)

    async def report(self, device: str, state: dict[str, Any]) -> None:
        link = self.links.get(device)
        v = state.get("volume")
        if link is not None and isinstance(v, int) and v != link.volume:
            link.volume = max(0, min(100, v))
            await self._state(link)

    def now_playing(self, device: str) -> dict[str, Any] | None:
        link = self.links.get(device)
        return dict(link.meta) if link is not None and link.meta else None

    async def close(self) -> None:
        try:
            await asyncio.gather(*(self.unavailable(d) for d in list(self.links)), return_exceptions=True)
        finally:                                   # even when the shutdown's limit cut the goodbyes short
            for t in list(self._tasks):
                t.cancel()
            if self._session is not None:
                await self._session.close()
