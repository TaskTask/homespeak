# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The real Music Assistant backend (media/music_assistant.py): each device a Sendspin player, the queue over the
HTTP API, Sendspin's stream turned into the device's /media/ stream. Music Assistant is played here by a small
aiohttp app (its /api) and a fake Sendspin client; the live check against Music Assistant 2.10 is in the PR."""
from __future__ import annotations

import asyncio
import contextlib
import os
import struct
from types import SimpleNamespace

import pytest
from aiohttp import ClientSession, web

from homespeak.voice.app import music_assistant_from_env
from homespeak.voice.media.backend import BackendError
from homespeak.voice.media.controller import MediaController
from homespeak.voice.media.formats import choose, parse_media_caps
from homespeak.voice.media.music_assistant import (Feed, MusicAssistant, UNREACHABLE, is_ours, make_sendspin_client,
                                                   sendspin_url, wav_header)

SAT1 = {"formats": ["flac", "mp3", "wav"], "rates": [16000, 44100, 48000], "channels": 2, "buffer_s": 7}
FLAC_HEADER = b"fLaC\x80\x00\x00\x22" + bytes(34)
TOKEN = "test-token-not-a-secret"


class FakeSendspin:
    """What MusicAssistant uses of aiosendspin's SendspinClient, with the server's side as methods."""

    def __init__(self, link, key_path, peer="peer-1"):
        self.link, self.key_path = link, key_path
        self.identity = SimpleNamespace(peer_id=peer)
        self.listeners: dict[str, list] = {}
        self.connected_to = ""
        self.unpaired = None
        self.states: list[dict] = []
        self.disconnected = False

    def _add(self, kind, cb):
        self.listeners.setdefault(kind, []).append(cb)
        return lambda: None

    def __getattr__(self, name):
        if name.startswith("add_") and name.endswith("_listener"):
            return lambda cb: self._add(name[4:-9], cb)
        raise AttributeError(name)

    async def set_unpaired_access(self, *, enabled):
        self.unpaired = enabled

    async def connect(self, url):
        self.connected_to = url

    async def disconnect(self):
        self.disconnected = True
        if getattr(self, "hang", False):              # Music Assistant never answers the goodbye
            await asyncio.sleep(3600)

    async def send_player_state(self, **kw):
        self.states.append(kw)

    # the server's side
    def fire(self, kind, *args):
        for cb in self.listeners.get(kind, []):
            cb(*args)

    def start(self, codec="flac"):
        self.fire("stream_start", SimpleNamespace(payload=SimpleNamespace(player=SimpleNamespace(codec=codec))))

    def chunk(self, data, codec="flac"):
        fmt = SimpleNamespace(codec=SimpleNamespace(value=codec), codec_header=FLAC_HEADER if codec == "flac" else None,
                              pcm_format=SimpleNamespace(sample_rate=48000, channels=2, bit_depth=16))
        self.fire("audio_chunk", 0, data, fmt, 0)


class FakeMA:
    """Music Assistant's /api: records commands; answers players/all, music/search, player_queues/*."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.auth: list[str] = []
        self.queue_state = "paused"
        self.players = [{"player_id": "upabc", "provider": "universal_player",
                         "output_protocols": [{"output_protocol_id": "peer-1"}]},
                        {"player_id": "peer-1", "provider": "sendspin", "output_protocols": []}]
        self.status = 200
        self.queue: dict = {}           # player_queues/get beyond its state (items, current_index, current_item)
        self.search: dict | None = None     # music/search's answer, by kind, instead of the default

    async def handle(self, req):
        self.auth.append(req.headers.get("Authorization", ""))
        if self.status != 200:
            return web.Response(status=self.status, text="no")
        body = await req.json()
        cmd, args = body["command"], body.get("args", {})
        self.calls.append((cmd, args))
        if cmd == "players/all":
            return web.json_response(self.players)
        if cmd == "music/search" and self.search is not None:
            return web.json_response({k: v for k, v in self.search.items()
                                      if k.rstrip("s") in args["media_types"] or k in args["media_types"]})
        if cmd == "music/search":
            return web.json_response({
                "artists": [{"uri": "am://artist/1", "name": "Norah Jones", "media_type": "artist"}],
                "albums": [{"uri": "am://album/2", "name": "Kind of Blue", "media_type": "album",
                            "artists": [{"name": "Miles Davis"}]},
                           {"uri": "am://album/3", "name": "Kind of Blue (Legacy)", "media_type": "album",
                            "artists": [{"name": "Someone Else"}]}],
                "tracks": [{"uri": "am://track/4", "name": "Come Away with Me", "media_type": "track",
                            "artists": [{"name": "Norah Jones"}]},
                           {"uri": "am://track/5", "name": "Unplayable", "is_playable": False}],
                "playlists": [], "radio": []})
        if cmd == "player_queues/get":
            return web.json_response({"state": self.queue_state, **self.queue})
        return web.json_response(None)

    def commands(self):
        return [c for c, _ in self.calls if c != "players/all"]


@pytest.fixture
async def ma_api(aiohttp_server):
    fake = FakeMA()
    app = web.Application()
    app.router.add_post("/api", fake.handle)
    server = await aiohttp_server(app)
    fake.url = str(server.make_url("")).rstrip("/")
    return fake


class Device:
    def __init__(self):
        self.sent: list[dict] = []

    async def __call__(self, name, m):
        self.sent.append(m)
        return True

    def types(self):
        return [m["t"] for m in self.sent]


@pytest.fixture
async def rig(ma_api, tmp_path):
    clients: list[FakeSendspin] = []

    def factory(link, key_path):
        c = FakeSendspin(link, key_path)
        clients.append(c)
        return c
    session = ClientSession()
    ma = MusicAssistant(ma_api.url, TOKEN, tmp_path / "keys", session=lambda: session, client_factory=factory,
                        end_grace=0.05, retry=(0.01,))
    dev = Device()
    mc = MediaController(dev, backend=ma)
    mc.set_base("sat", "http://hs.lan:8765")
    await mc.device_hello("sat", SAT1, {}, "Office speaker", "office")
    await asyncio.sleep(0.05)
    yield SimpleNamespace(ma=ma, api=ma_api, mc=mc, dev=dev, clients=clients, client=clients[0])
    await ma.close()
    await session.close()


async def settle(t=0.02):
    await asyncio.sleep(t)


# ------------------------------------------------------------------ the player
async def test_a_device_with_media_becomes_a_sendspin_player(rig):
    c = rig.client
    assert c.connected_to == sendspin_url(rig.api.url) and c.unpaired is True
    assert c.link.name == "Office speaker" and c.link.fmt.codec == "flac" and c.link.fmt.rate == 48000
    assert c.key_path.name == "sat.key"
    assert rig.ma.links["sat"].player_id == "upabc"          # Music Assistant's universal player, found
    assert all(a == f"Bearer {TOKEN}" for a in rig.api.auth)


# Music Assistant 2.11.2's players/all for a Homespeak client (seen Dec 24 2026): the client is a native Sendspin
# player, with no universal player around it
MA_211_PLAYERS = [
    {"player_id": "media_player.sat1", "provider": "hass_players", "type": "player",
     "output_protocols": [{"output_protocol_id": "native", "protocol_domain": "hass_players", "is_native": True}]},
    {"player_id": "upold", "provider": "sendspin", "type": "player", "available": False,
     "protocols": [{"protocol_id": "peer-old", "domain": "sendspin", "role": "audio"}],
     "device_info": {"identifiers": {}},
     "output_protocols": [{"output_protocol_id": "peer-old", "protocol_domain": "sendspin", "is_native": False}]},
    {"player_id": "up91d3deaf", "provider": "sendspin", "type": "player", "available": True,
     "protocols": [{"protocol_id": "peer-1", "domain": "sendspin", "provider": "sendspin", "role": "native"}],
     "device_info": {"model": "Homespeak device", "identifiers": {"uuid": "peer-1"}},
     "output_protocols": [{"output_protocol_id": "native", "protocol_domain": "sendspin", "is_native": True}]},
]


@pytest.mark.parametrize("players,want", [
    (MA_211_PLAYERS, "up91d3deaf"),                                                       # 2.11: native
    ([{"player_id": "peer-1", "provider": "sendspin", "output_protocols": []},          # 2.10: never the
      {"player_id": "upabc", "provider": "universal_player",                            # protocol player
       "output_protocols": [{"output_protocol_id": "peer-1"}]}], "upabc"),
    ([{"player_id": "peer-1", "provider": "sendspin",                                   # its own protocol
       "protocols": [{"protocol_id": "peer-1", "role": "native"}]}], ""),               # player: not it
    ([{"player_id": "upx", "provider": "sendspin", "device_info": {"identifiers": {"uuid": "peer-1"}}}], "upx"),
    ([{"player_id": "upy", "provider": "sendspin",
       "protocols": [{"protocol_id": "peer-1", "role": "audio"}]}], ""),                # another's output
    ([{"player_id": "upz", "provider": "airplay",
       "output_protocols": [{"output_protocol_id": "peer-1"}]}], ""),
])
def test_which_music_assistant_player_is_the_devices(players, want):
    got = [p["player_id"] for p in players if is_ours(p, "peer-1")]
    assert got == ([want] if want else [])


async def test_on_music_assistant_211_the_native_sendspin_player_is_found(rig):
    rig.api.players = MA_211_PLAYERS
    link = rig.ma.links["sat"]
    link.player_id = ""
    assert await rig.ma._find_player(link) == "up91d3deaf"
    await rig.mc.play("sat", "Kind of Blue", "album", None)
    assert ("player_queues/play_media", {"queue_id": "up91d3deaf", "media": "am://album/2",
                                         "option": "replace"}) in rig.api.calls


def test_the_sendspin_url_comes_from_the_api_url():
    assert sendspin_url("http://10.0.2.206:8095") == "ws://10.0.2.206:8927/sendspin"
    assert sendspin_url("https://ma.lan/") == "ws://ma.lan:8927/sendspin"
    assert sendspin_url("http://[fd00::2]:8095") == "ws://[fd00::2]:8927/sendspin"


async def test_the_players_key_is_kept_and_private(tmp_path):
    from homespeak.voice.media.formats import Format
    from homespeak.voice.media.music_assistant import Link
    link = Link("sat", "Office speaker", Format("flac", 48000, 2))
    key = tmp_path / "k" / "sat.key"
    a = make_sendspin_client(link, key)
    assert oct(os.stat(key).st_mode & 0o777) == "0o600"
    b = make_sendspin_client(link, key)
    assert a.identity.peer_id == b.identity.peer_id        # the same player in Music Assistant after a restart


def test_sendspin_makes_no_mp3_so_a_weak_link_gets_flac():
    caps = parse_media_caps(SAT1)
    assert choose(caps, {"rssi": -80}).codec == "mp3"
    f = choose(caps, {"rssi": -80}, MusicAssistant.codecs)
    assert f.codec == "flac" and "Wi-Fi" in f.why
    assert choose(parse_media_caps({"formats": ["mp3"]}), {}, MusicAssistant.codecs) is None
    assert choose(parse_media_caps({"formats": ["mp3", "wav"]}), {}, MusicAssistant.codecs).codec == "wav"


# ------------------------------------------------------------------ playing, and the stream
async def test_play_searches_and_replaces_the_queue(rig):
    r = await rig.mc.play("sat", "Kind of Blue", "album", "Miles Davis")
    assert r["ok"] and r["title"] == "Kind of Blue" and r["artist"] == "Miles Davis" and r["kind"] == "album"
    cmd, args = rig.api.calls[-1]
    assert cmd == "player_queues/play_media"
    assert args == {"queue_id": "upabc", "media": "am://album/2", "option": "replace"}
    search = [a for c, a in rig.api.calls if c == "music/search"][-1]
    assert search["media_types"] == ["album"] and "Miles Davis" in search["search_query"]


async def test_finding_takes_the_exact_name_then_the_closest(rig):
    assert (await rig.ma.find("norah jones", "any", None))["uri"] == "am://artist/1"
    assert (await rig.ma.find("come away with me", "any", None))["uri"] == "am://track/4"
    assert (await rig.ma.find("Kind of Blue", "album", "someone else"))["uri"] == "am://album/3"
    assert await rig.ma.find("zzzz qqqq", "any", None) is None
    r = await rig.mc.play("sat", "zzzz qqqq", "any", None)
    assert r == {"error": "I couldn't find zzzz qqqq to play."}


async def test_a_sendspin_stream_is_the_devices_flac_stream(rig, aiohttp_client):
    app = web.Application()
    app.router.add_get("/media/{mid}", rig.mc.relay.handle)
    http = await aiohttp_client(app)
    c = rig.client
    c.fire("metadata", SimpleNamespace(metadata=SimpleNamespace(title="So What", artist="Miles Davis",
                                                                album="Kind of Blue")))
    c.start()
    c.chunk(b"frame1")
    await settle()
    play = rig.dev.sent[-1]
    assert play["t"] == "media.play" and play["format"] == "flac" and play["rate"] == 48000
    assert play["title"] == "So What"
    sid = play["url"].rsplit("/", 1)[1]
    assert play["url"] == f"http://hs.lan:8765/media/{sid}"
    r = await http.get(f"/media/{sid}")
    assert r.status == 200 and r.headers["Content-Type"] == "audio/flac"
    assert await r.content.readexactly(len(FLAC_HEADER) + 6) == FLAC_HEADER + b"frame1"
    c.chunk(b"frame2")
    assert await r.content.readexactly(6) == b"frame2"
    c.fire("stream_end", ["player"])
    assert await r.content.read() == b""                    # the stream ends with Music Assistant's
    assert rig.mc.now_playing("sat")["title"] == "So What"
    await rig.mc.play("sat", "Come Away with Me", "track", None)
    assert rig.ma.now_playing("sat") is None              # no stale title on the next play


async def test_an_end_then_a_start_is_a_skip(rig):
    c = rig.client
    c.start(); c.chunk(b"a")
    await settle()
    first = rig.dev.sent[-1]["url"]
    c.fire("stream_end", ["player"])
    c.start(); c.chunk(b"b")
    await settle(0.1)
    plays = [m for m in rig.dev.sent if m["t"] == "media.play"]
    assert len(plays) == 2 and plays[1]["url"] != first     # a fresh id: the device drops what it held
    # no media.stop before the new play: ESPHome's player counts a stop just before it as a track that finished
    # and moves its playlist past the new URL (the Satellite1, Dec 24 2026: "the stream didn't start")
    assert rig.dev.types()[-2:] == ["media.play", "media.play"]
    assert "media.stop" not in rig.dev.types() and "media.pause" not in rig.dev.types()
    assert "player_queues/get" not in rig.api.commands()


@pytest.mark.parametrize("how", ["clear", "end_start"])
async def test_on_a_skip_the_old_stream_goes_on_a_moment(rig, aiohttp_client, how):
    # the device's player stops the old stream itself on the new URL; cut under it, the old track has finished
    # and ESPHome's player skips past the new one. Music Assistant 2.10.16 skips with a stream/clear (seen live).
    rig.ma.switch_linger = rig.mc.switch_linger = 0.3
    app = web.Application()
    app.router.add_get("/media/{mid}", rig.mc.relay.handle)
    http = await aiohttp_client(app)
    c = rig.client
    c.start(); c.chunk(b"old1")
    await settle()
    sid = rig.dev.sent[-1]["url"].rsplit("/", 1)[1]
    r = await http.get(f"/media/{sid}")
    assert await r.content.readexactly(len(FLAC_HEADER) + 4) == FLAC_HEADER + b"old1"
    if how == "clear":
        c.chunk(b"old2")
        await settle()
        c.fire("stream_clear", ["player"])
    else:
        c.chunk(b"old2")
        await settle()
        c.fire("stream_end", ["player"])
        c.start()
    c.chunk(b"new1")
    await settle(0.05)
    assert rig.dev.types()[-1] == "media.play" and "media.stop" not in rig.dev.types()
    assert rig.dev.sent[-1]["url"].rsplit("/", 1)[1] != sid
    assert await r.content.readexactly(4) == b"old2"         # still open just after the new play
    assert not r.content.at_eof()
    t0 = asyncio.get_running_loop().time()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(r.content.read(), 2)          # then it ends
    assert 0.15 < asyncio.get_running_loop().time() - t0 < 1.5
    assert (await http.get(f"/media/{sid}")).status == 404   # and its id stopped working at once


async def test_a_pause_homespeak_asked_for_stays_a_pause(rig):
    # Music Assistant 2.10 pauses a Sendspin player by stopping it: its queue goes idle (seen live)
    rig.api.queue_state = "idle"
    c = rig.client
    c.start(); c.chunk(b"a")
    await settle()
    assert (await rig.mc.control("sat", "pause"))["ok"]
    c.fire("stream_end", ["player"])
    await settle(0.15)
    assert rig.dev.types()[-2:] == ["media.pause", "media.pause"] and "media.stop" not in rig.dev.types()
    c.start(); c.chunk(b"b")                                # the resume: a new stream
    await settle()
    assert rig.dev.types()[-1] == "media.play"


@pytest.mark.parametrize("queue,want", [("paused", "media.pause"), ("idle", "media.stop")])
async def test_an_end_alone_is_a_pause_or_a_stop(rig, queue, want):
    rig.api.queue_state = queue
    c = rig.client
    c.start(); c.chunk(b"a")
    await settle()
    c.fire("stream_end", ["player"])
    await settle(0.15)
    assert rig.dev.types()[-1] == want
    assert ("player_queues/get", {"queue_id": "upabc"}) in rig.api.calls


async def test_a_seek_gives_the_device_a_fresh_stream(rig):
    c = rig.client
    c.start(); c.chunk(b"a")
    await settle()
    c.fire("stream_clear", ["player"])
    await settle()
    assert [m["t"] for m in rig.dev.sent].count("media.play") == 2


async def test_pcm_goes_out_behind_a_wav_header():
    h = wav_header(48000, 2, 16)
    assert h[:4] == b"RIFF" and h[8:16] == b"WAVEfmt " and h[36:40] == b"data" and len(h) == 44
    assert struct.unpack("<HHIIHH", h[20:36]) == (1, 2, 48000, 192000, 4, 16)
    f = Feed("audio/wav")
    f.push(b"pcm", h)
    f.end()
    assert b"".join([b async for b in f.source()]) == h + b"pcm"


async def test_a_feed_nobody_reads_keeps_the_newest(monkeypatch):
    import homespeak.voice.media.music_assistant as m
    monkeypatch.setattr(m, "FEED_MAX", 10)
    f = Feed("audio/flac")
    for i in range(5):
        f.push(bytes([i]) * 4, b"H")
    assert f.size <= 10 and f.dropped == 12 and f.chunks[-1] == bytes([4]) * 4


# ------------------------------------------------------------------ commands, volume, the device going
async def test_the_queue_commands_go_to_music_assistant(rig):
    rig.client.start(); rig.client.chunk(b"a")
    await settle()
    for action in ("pause", "resume", "next", "previous"):
        assert (await rig.mc.control("sat", action))["ok"]
    assert [c for c in rig.api.commands() if c.startswith("player_queues/") and c != "player_queues/get"][-4:] == [
        "player_queues/pause", "player_queues/resume", "player_queues/next", "player_queues/previous"]
    assert "media.pause" in rig.dev.types()                 # paused at once, not after what the device holds
    assert (await rig.mc.stop("sat"))["ok"]
    assert rig.api.commands()[-1] == "player_queues/stop" and rig.dev.types()[-1] == "media.stop"


async def test_volume_both_ways(rig):
    c = rig.client
    c.fire("server_command", SimpleNamespace(player=SimpleNamespace(command=SimpleNamespace(value="volume"),
                                                                   volume=70, mute=None)))
    await settle()
    assert rig.dev.sent[-1] == {"t": "media.volume", "level": 7}
    assert c.states[-1] == {"available": True, "volume": 70, "muted": False}
    await rig.mc.control("sat", "volume", 3)
    assert c.states[-1]["volume"] == 30
    await rig.mc.device_state("sat", {"state": "playing", "volume": 5})
    assert c.states[-1]["volume"] == 50


async def test_a_goodbye_music_assistant_never_answers_doesnt_hold_the_shutdown(rig, monkeypatch):
    import homespeak.voice.media.music_assistant as mod
    monkeypatch.setattr(mod, "DISCONNECT_S", 0.2)
    rig.client.hang = True
    t0 = asyncio.get_running_loop().time()
    await asyncio.wait_for(rig.mc.close(), 5)
    assert rig.client.disconnected and asyncio.get_running_loop().time() - t0 < 1


def _queue(kind="track", items=3, index=1, repeat="off"):
    return {"items": items, "current_index": index, "repeat_mode": repeat,
            "current_item": {"name": "x", "media_item": {"media_type": kind, "uri": f"am://{kind}/1"}}}


@pytest.mark.parametrize("queue,action,error", [
    (_queue("radio", 1, 0), "next", "It's a radio station: it can't skip."),
    (_queue("radio", 1, 0), "previous", "It's a radio station: it can't skip."),
    (_queue("track", 3, 2), "next", "That's the last thing in the queue: there's nothing after it."),
    (_queue("track", 3, 0), "previous", "That's the first thing in the queue: there's nothing before it."),
    (_queue("track", 1, 0, repeat="one"), "next", "That's the last thing in the queue: there's nothing after it."),
    ({"items": 0, "current_index": None, "repeat_mode": "off"}, "next",
     "That's the last thing in the queue: there's nothing after it."),
    ({"items": 0, "current_index": None, "repeat_mode": "all", "dont_stop_the_music_enabled": True}, "next",
     "That's the last thing in the queue: there's nothing after it."),
])
async def test_a_skip_music_assistant_cant_make_says_so(rig, queue, action, error):
    # Music Assistant takes "next" on a station and does nothing (Dec 25 2026: "Skipped to the next song." on
    # TuneIn's One Jazz, and nothing changed)
    rig.client.start(); rig.client.chunk(b"a")
    await settle()
    rig.api.queue = queue
    assert await rig.mc.control("sat", action) == {"error": error}
    assert f"player_queues/{action}" not in rig.api.commands()


@pytest.mark.parametrize("queue,action", [
    (_queue("track", 3, 1), "next"), (_queue("track", 3, 1), "previous"),
    (_queue("track", 3, 2, repeat="all"), "next"), ({}, "next"),          # repeat goes round; unknown: try it
    ({**_queue("track", 1, 0), "dont_stop_the_music_enabled": True}, "next"),   # autoplay adds more
    ({**_queue("track", 3, None)}, "next"),
])
async def test_a_skip_it_can_make_goes_ahead(rig, queue, action):
    rig.client.start(); rig.client.chunk(b"a")
    await settle()
    rig.api.queue = queue
    assert (await rig.mc.control("sat", action))["ok"]
    assert rig.api.commands()[-1] == f"player_queues/{action}"


JAZZ = {  # Music Assistant's answer for "jazz" (Dec 25 2026), shortened
    "artists": [{"uri": "am://artist/9", "name": "Jazz", "media_type": "artist"}],
    "albums": [{"uri": "am://album/9", "name": "Lava Jazz", "media_type": "album"}],
    "playlists": [{"uri": "am://playlist/1", "name": "Smooth Jazz Essentials", "media_type": "playlist"},
                  {"uri": "am://playlist/2", "name": "Jazz Chill", "media_type": "playlist"}],
    "tracks": [{"uri": "am://track/9", "name": "JazzMaze", "media_type": "track"}],
    "radio": [{"uri": "tunein://radio/1", "name": "One Jazz", "media_type": "radio"}],
}


async def test_a_genre_plays_a_playlist_not_a_station(rig):
    rig.api.search = JAZZ
    assert (await rig.ma.find("jazz", "genre", None))["uri"] == "am://playlist/2"     # the name closest to it
    assert all("radio" not in a["media_types"] for c, a in rig.api.calls if c == "music/search")
    rig.api.search = {k: v for k, v in JAZZ.items() if k != "playlists"}
    assert (await rig.ma.find("jazz", "genre", None))["uri"] == "am://album/9"
    rig.api.search = {"radio": JAZZ["radio"]}
    assert (await rig.ma.find("jazz", "genre", None))["uri"] == "tunein://radio/1"    # nothing else: a station
    rig.api.search = {"radio": JAZZ["radio"], "playlists": [{"uri": "am://playlist/3", "name": "Late Night",
                                                              "media_type": "playlist"}]}
    assert (await rig.ma.find("jazz", "genre", None))["uri"] == "am://playlist/3"     # Music Assistant's first
    rig.api.search = {"radio": JAZZ["radio"], "albums": [{"uri": "am://album/7", "name": "Lo-Fi Beats",
                                                           "media_type": "album"}]}
    assert (await rig.ma.find("lofi", "genre", None))["uri"] == "am://album/7"        # an album before a station
    rig.api.search = {"playlists": [{"uri": "am://playlist/5", "name": "Lo-Fi Chill", "media_type": "playlist"}],
                      "tracks": [{"uri": "am://track/6", "name": "Lofi Intro", "media_type": "track"}]}
    assert (await rig.ma.find("lofi", "genre", None))["uri"] == "am://playlist/5"     # a playlist before a track


async def test_any_kind_plays_a_station_only_by_its_name(rig):
    rig.api.search = {"radio": [{"uri": "tunein://radio/2", "name": "Jazz Station", "media_type": "radio"}],
                      "tracks": [{"uri": "am://track/8", "name": "Jazz Stations", "media_type": "track"}]}
    assert (await rig.ma.find("jazz station", "any", None))["uri"] == "tunein://radio/2"   # its own name
    rig.api.search = {"radio": [{"uri": "tunein://radio/3", "name": "Smooth Jazz FM", "media_type": "radio"}],
                      "playlists": [{"uri": "am://playlist/4", "name": "Smooth Jazz", "media_type": "playlist"}]}
    assert (await rig.ma.find("smooth jazz f", "any", None))["uri"] == "am://playlist/4"
    # an artist named: the playlist (no artists) still wins over a station that matches no better
    assert (await rig.ma.find("smooth jazz f", "any", "Miles"))["uri"] == "am://playlist/4"
    rig.api.search = {"radio": [{"uri": "tunein://radio/4", "name": "KEXP", "media_type": "radio"}]}
    assert (await rig.ma.find("kexp", "any", None))["uri"] == "tunein://radio/4"
    rig.api.search = JAZZ
    assert (await rig.ma.find("jazz", "radio", None))["uri"] == "tunein://radio/1"        # radio asked: radio


async def test_the_device_going_takes_its_player_away(rig):
    c = rig.client
    c.start(); c.chunk(b"a")
    await settle()
    feed = rig.ma.links["sat"].feed
    await rig.mc.device_offline("sat")
    assert c.disconnected and feed.ended and rig.ma.links["sat"].want is False
    r = await rig.mc.play("sat", "Norah Jones", "artist", None)
    assert r == {"error": "That speaker is offline."}


async def test_a_dropped_sendspin_link_reconnects(rig):
    rig.client.fire("disconnect")
    await settle(0.1)
    assert len(rig.clients) == 2 and rig.clients[1].connected_to


async def test_music_assistant_unreachable_or_refusing(rig):
    rig.api.status = 401
    with pytest.raises(BackendError, match="refused"):
        await rig.ma.api("players/all")
    ma = MusicAssistant("http://127.0.0.1:9", TOKEN, rig.ma.key_dir)
    with pytest.raises(BackendError) as e:
        await ma.api("players/all")
    assert str(e.value) == UNREACHABLE and not ma.connected
    await ma.close()


def test_the_environment_turns_it_on(tmp_path, caplog):
    assert music_assistant_from_env(tmp_path, {}) is None
    assert music_assistant_from_env(tmp_path, {"MUSIC_ASSISTANT_URL": "http://ma:8095"}) is None
    assert "MUSIC_ASSISTANT_TOKEN" in caplog.text and TOKEN not in caplog.text
    ma = music_assistant_from_env(tmp_path, {"MUSIC_ASSISTANT_URL": "http://ma:8095",
                                             "MUSIC_ASSISTANT_TOKEN": TOKEN})
    assert isinstance(ma, MusicAssistant) and ma.sendspin == "ws://ma:8927/sendspin"
    assert ma.key_dir == tmp_path / "music_assistant"
    ma = music_assistant_from_env(tmp_path, {"MUSIC_ASSISTANT_URL": "http://ma:8095", "MUSIC_ASSISTANT_TOKEN": TOKEN,
                                             "MUSIC_ASSISTANT_SENDSPIN": "ws://other:1/sendspin"})
    assert ma.sendspin == "ws://other:1/sendspin"
