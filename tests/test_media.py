# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Music on Homespeak's own devices (protocol 1.9, D120): caps.media and the format, each device's player against
a fake Music Assistant, the stream relay, the music tools on a device and the stop rules (D120)."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml
from aiohttp import web

from homespeak.voice.config import Features
from homespeak.voice.devices.context import describe_now
from homespeak.voice.evals.cli import add_extra_devices
from homespeak.voice.ha.entities import EntityFile
from homespeak.voice.ha.fake import FakeHA
from homespeak.voice.ha.snapshot import Snapshot
from homespeak.voice.media.backend import FakeMusicAssistant
from homespeak.voice.media.controller import MediaController
from homespeak.voice.media.formats import choose, parse_media_caps
from homespeak.voice.media.relay import MediaRelay
from homespeak.voice.tools.music import local_stop, local_stop_target

ROOT = Path(__file__).parent.parent
FIXTURES = yaml.safe_load((ROOT / "evals/ha/fixtures.yaml").read_text())
SAT1 = {"formats": ["flac", "mp3", "wav"], "rates": [16000, 44100, 48000], "channels": 1, "buffer_s": 8}


# ------------------------------------------------------------------ caps.media and the format
def test_caps_media_is_checked():
    assert parse_media_caps(None) is None and parse_media_caps({}) is None
    assert parse_media_caps({"formats": ["ogg", 3]}) is None            # nothing the server sends
    c = parse_media_caps({"formats": ["mp3", "flac", "mp3", "ogg"], "rates": [48000, 12345, True, 44100],
                          "channels": 7, "buffer_s": "lots", "max_kbps": 5})
    assert c.formats == ("mp3", "flac") and c.rates == (44100, 48000) and c.channels == 2
    assert c.buffer_s == 0 and c.max_kbps is None
    assert parse_media_caps({"formats": ["flac"]}).rates == (44100, 48000)


@pytest.mark.parametrize("caps,diag,want", [
    (SAT1, {}, ("flac", 48000, None)),                                        # the Satellite1 on a good link
    ({**SAT1, "channels": 2}, {}, ("flac", 48000, None)),
    ({**SAT1, "max_kbps": 400}, {}, ("mp3", 48000, 320)),                     # a weak link it knows of
    ({**SAT1, "max_kbps": 600}, {}, ("flac", 48000, None)),                   # mono FLAC needs about half
    ({**SAT1, "channels": 2, "max_kbps": 600}, {}, ("mp3", 48000, 320)),
    (SAT1, {"rssi": -80}, ("mp3", 48000, 320)),                                # weak Wi-Fi in diag
    (SAT1, {"wifi_drops": 4}, ("mp3", 48000, 320)),
    (SAT1, {"heap_free": 10 * 1024}, ("mp3", 48000, 320)),                    # a board short of memory (#137)
    ({**SAT1, "buffer_s": 1}, {}, ("mp3", 48000, 320)),
    ({"formats": ["flac"], "rates": [44100], "buffer_s": 1}, {}, ("flac", 44100, None)),   # the only one it takes
    ({"formats": ["aac", "mp3"], "rates": [44100], "buffer_s": 30, "max_kbps": 200}, {}, ("aac", 44100, 200)),
    ({"formats": ["mp3"], "rates": [44100], "max_kbps": 128}, {}, ("mp3", 44100, 128)),
    ({"formats": ["wav"], "rates": [16000]}, {}, ("wav", 16000, None)),
])
def test_the_server_picks_the_format(caps, diag, want):
    f = choose(parse_media_caps(caps), diag)
    assert (f.codec, f.rate, f.kbps) == want and f.why
    assert f.as_msg()["format"] == want[0]


# ------------------------------------------------------------------ the device's part, and the fixtures
class FakeMediaDevice:
    """Plays a device's part for media.*: records the messages and answers with media.state."""

    def __init__(self):
        self.sent: dict[str, list[dict]] = {}
        self.media: MediaController | None = None
        self.answer = True

    def of(self, name: str) -> list[dict]:
        return self.sent.get(name, [])

    def types(self, name: str) -> list[str]:
        return [m["t"] for m in self.of(name)]

    async def __call__(self, name: str, m: dict) -> bool:
        self.sent.setdefault(name, []).append(m)
        if not self.answer or not m["t"].startswith("media."):
            return True
        st = {"media.play": "playing", "media.pause": "paused", "media.resume": "playing",
              "media.stop": "stopped"}.get(m["t"])
        d = self.media.dev(name)
        if st:
            await self.media.device_state(name, {"state": st, "volume": d.volume})
        elif m["t"] == "media.volume":
            await self.media.device_state(name, {"state": d.state, "volume": m["level"]})
        return True


@pytest.fixture
def ma():
    return FakeMusicAssistant()


@pytest.fixture
def media_dev():
    return FakeMediaDevice()


@pytest.fixture
def media(services, device_send, ma, media_dev):
    m = MediaController(media_dev, backend=ma, sounds=services.sounds)
    media_dev.media = m
    services.media = m
    return m


async def link(media, name="voice-left", room="bedroom", caps=SAT1, diag=None):
    media.set_base(name, "http://voice.invalid:8765")
    return await media.device_hello(name, caps, diag or {}, name, room)


@pytest.fixture
def mctx(ctx, services, media):
    snap, ef = add_extra_devices(Snapshot.load(ROOT / "evals/ha/snapshot.json"),
                                 EntityFile.load(ROOT / "evals/house/entities.yaml"),
                                 str(ROOT / "evals/ha/extra_devices.yaml"))
    services.set_exposure(ef.expose(snap))
    services.ha = FakeHA(snap, data=FIXTURES)
    services.features = Features()
    return ctx


async def call(toolset, ctx, name, **args):
    return (await toolset.call(name, args, ctx)).result


def next_turn(ctx):
    ctx.conversation.turn_index += 1


# ------------------------------------------------------------------ each device's player
async def test_a_device_with_caps_media_gets_a_player(media, ma, media_dev):
    assert await link(media, "screen-only", caps=None) is None
    assert not media.has_media("screen-only") and ma.calls == []
    f = await link(media)
    assert f.codec == "flac" and media.has_media("voice-left") and media.can_play("voice-left")
    assert ma.calls == [("register", "voice-left", "flac")] and ma.players["voice-left"]["room"] == "bedroom"
    await media.device_offline("voice-left")
    assert not media.has_media("voice-left") and ma.players["voice-left"]["available"] is False
    await link(media, diag={"rssi": -82})                      # back on a weak link: the lighter stream
    assert ma.players["voice-left"]["format"].codec == "mp3" and ma.players["voice-left"]["available"]


async def test_play_sends_the_stream_under_the_servers_own_origin(media, ma, media_dev, services):
    await link(media)
    r = await media.play("voice-left", "Kind of Blue", "album")
    assert r == {"ok": True, "title": "Kind of Blue", "kind": "album", "artist": "Miles Davis"}
    m = media_dev.of("voice-left")[-1]
    assert m["t"] == "media.play" and m["format"] == "flac" and m["rate"] == 48000 and m["channels"] == 1
    assert m["title"] == "So What" and "kbps" not in m
    sid = media.relay.current("voice-left")
    assert m["url"] == f"http://voice.invalid:8765/media/{sid}" and len(sid) >= 24
    assert media.relay.streams[sid].content_type == "audio/flac"
    assert media.dev("voice-left").state == "playing"
    assert ma.reports[-1] == ("voice-left", {"state": "playing", "volume": 40})     # passed on, 0-100
    # skip: Music Assistant sends the next stream; the old id stops working
    assert (await media.control("voice-left", "next")) == {"ok": True, "action": "next"}
    assert media_dev.of("voice-left")[-1]["title"] == "Freddie Freeloader" and sid not in media.relay.streams
    assert media.now_playing("voice-left") == {"state": "playing", "volume": 4, "title": "Freddie Freeloader",
                                                "artist": "Miles Davis", "album": "Kind of Blue"}
    assert (await media.play("voice-left", "Taylor Swift"))["error"].startswith("I couldn't find")


async def test_pause_resume_volume_and_stop(media, ma, media_dev):
    await link(media)
    await media.play("voice-left", "Norah Jones", "artist")
    assert (await media.control("voice-left", "pause"))["ok"] and media.dev("voice-left").state == "paused"
    assert (await media.control("voice-left", "resume"))["ok"] and media.dev("voice-left").state == "playing"
    assert (await media.control("voice-left", "volume", 7)) == {"ok": True, "volume": 7}
    assert media_dev.of("voice-left")[-1] == {"t": "media.volume", "level": 7} and ma.volume["voice-left"] == 70
    assert media_dev.types("voice-left").count("media.volume") == 1         # Music Assistant's echo isn't resent
    assert (await media.control("voice-left", "louder"))["volume"] == 8
    assert (await media.control("voice-left", "volume", 40))["volume"] == 10
    assert "level" in (await media.control("voice-left", "volume"))["error"]
    assert (await media.stop("voice-left")) == {"ok": True, "was_playing": True}
    assert media.relay.current("voice-left") is None and media.dev("voice-left").state == "stopped"
    assert ("command", "voice-left", "stop") in ma.calls
    assert (await media.control("voice-left", "pause"))["error"] == "No music is playing here."


async def test_stop_works_without_music_assistant(media, ma, media_dev):
    await link(media)
    await media.play("voice-left", "Norah Jones")
    ma.set_connected(False)
    assert (await media.control("voice-left", "pause"))["ok"]                # the device can pause by itself
    assert (await media.stop("voice-left"))["ok"] and media_dev.types("voice-left")[-1] == "media.stop"
    assert "reach Music Assistant" in (await media.play("voice-left", "Norah Jones"))["error"]
    media.set_backend(None)
    assert "isn't set up" in (await media.play("voice-left", "Norah Jones"))["error"]
    assert not media.can_play("voice-left") and media.has_media("voice-left")


async def test_music_and_the_sleep_sound_replace_each_other(media, media_dev, services, device_send):
    await link(media)
    await services.sounds.play("voice-left", "ocean")
    assert services.sounds.dev("voice-left").playing
    await media.play("voice-left", "Norah Jones")                       # music stops the sleep sound
    assert device_send.sent[-1] == {"t": "sound.stop"} and not services.sounds.dev("voice-left").playing
    assert media.dev("voice-left").state == "playing"
    await services.sounds.play("voice-left", "ocean")                   # and a sleep sound stops the music
    assert media_dev.types("voice-left")[-1] == "media.stop" and media.dev("voice-left").state == "stopped"
    assert services.sounds.dev("voice-left").playing


async def test_the_devices_state_and_bad_commands(media, ma, media_dev):
    await link(media)
    await media.device_state("voice-left", {"state": "dancing"})
    assert media.dev("voice-left").state == "stopped"
    await media.device_state("voice-left", {"state": "error", "volume": 99, "error": "x" * 200})
    d = media.dev("voice-left")
    assert d.state == "error" and d.volume == 10 and len(d.error) == 80
    # Music Assistant's commands: a play without a usable URL, or for an offline device, sends nothing
    n = len(media_dev.of("voice-left"))
    await media.on_command("voice-left", {"cmd": "play", "url": "file:///etc/passwd"})
    await media.on_command("voice-left", {"cmd": "explode"})
    assert len(media_dev.of("voice-left")) == n
    await media.device_offline("voice-left")
    await media.on_command("voice-left", {"cmd": "play", "url": "http://ma:8097/x.flac"})
    assert len(media_dev.of("voice-left")) == n and media.relay.current("voice-left") is None


async def test_a_relink_plays_nothing_until_told(media, media_dev):
    await link(media)
    await media.play("voice-left", "Norah Jones")
    sid = media.relay.current("voice-left")
    await link(media)                                                  # the device restarted
    assert media.dev("voice-left").state == "stopped" and sid not in media.relay.streams


# ------------------------------------------------------------------ the relay
@pytest.fixture
async def upstream(aiohttp_server):
    """Music Assistant's stream server: 64 KB of 'music', slowly; /bad answers 500."""
    seen = {"n": 0}

    async def stream(req):
        seen["n"] += 1
        if req.match_info["name"] == "bad":
            return web.Response(status=500)
        resp = web.StreamResponse()
        await resp.prepare(req)
        for i in range(16):
            await resp.write(bytes([i]) * 4096)
            await asyncio.sleep(0.01 if req.match_info["name"] == "slow" else 0)
        return resp
    app = web.Application()
    app.router.add_get("/{name}", stream)
    srv = await aiohttp_server(app)
    srv.seen = seen
    return srv


@pytest.fixture
async def relay_client(aiohttp_client):
    relay = MediaRelay()
    app = web.Application()
    app.router.add_get("/media/{mid}", relay.handle)
    client = await aiohttp_client(app)
    client.relay = relay
    yield client
    await relay.close()


async def test_the_relay_passes_the_stream_on(relay_client, upstream):
    relay = relay_client.relay
    sid = relay.open("voice-left", str(upstream.make_url("/music")), "audio/flac")
    r = await relay_client.get(f"/media/{sid}")
    assert r.status == 200 and r.headers["Content-Type"] == "audio/flac"
    body = await r.read()
    assert len(body) == 16 * 4096 and body[:4096] == b"\0" * 4096 and body[-1] == 15
    assert relay.streams[sid].served == len(body)
    assert (await relay_client.get("/media/nope")).status == 404
    bad = relay.open("voice-left", str(upstream.make_url("/bad")), "audio/flac")
    assert sid not in relay.streams                                   # one stream per device
    assert (await relay_client.get(f"/media/{bad}")).status == 502


async def test_only_the_devices_own_address_may_fetch(relay_client, upstream):
    relay = relay_client.relay
    sid = relay.open("voice-left", str(upstream.make_url("/slow")), "audio/flac", remote="10.0.0.99")
    assert (await relay_client.get(f"/media/{sid}")).status == 404      # the test client is 127.0.0.1
    assert relay.current("voice-left") == sid and upstream.seen["n"] == 0  # the device's stream is untouched
    sid = relay.open("voice-left", str(upstream.make_url("/music")), "audio/flac", remote="127.0.0.1")
    assert (await relay_client.get(f"/media/{sid}")).status == 200


async def test_the_controller_binds_the_stream_to_the_link(media, media_dev):
    media.set_base("voice-left", "http://voice.invalid:8765", "192.168.1.40")
    await media.device_hello("voice-left", SAT1, {}, "voice-left", "bedroom")
    await media.play("voice-left", "Norah Jones")
    assert media.relay.streams[media.relay.current("voice-left")].remote == "192.168.1.40"


async def drain(r) -> int:
    """Bytes read until the stream ends or is cut (a cut chunked body ends in a payload error)."""
    from aiohttp import ClientPayloadError
    n = 0
    try:
        while (chunk := await r.content.readany()):
            n += len(chunk)
    except ClientPayloadError:
        pass
    return n


async def test_a_stop_ends_the_stream_and_a_refetch_takes_over(relay_client, upstream):
    relay = relay_client.relay
    sid = relay.open("voice-left", str(upstream.make_url("/slow")), "audio/mpeg")
    r1 = await relay_client.get(f"/media/{sid}")
    await r1.content.readexactly(4096)
    r2 = await relay_client.get(f"/media/{sid}")                       # the device came back for it
    await r2.content.readexactly(4096)
    assert await drain(r1) < 15 * 4096                                # the first fetch was ended
    assert relay.cancel("voice-left") and not relay.cancel("voice-left")
    assert await drain(r2) < 15 * 4096
    assert (await relay_client.get(f"/media/{sid}")).status == 404


async def test_a_skip_lets_the_old_stream_go_on_a_moment(relay_client, upstream):
    # the device's player stops the old stream itself on the new URL (cut under it, ESPHome's player counts the
    # old track as finished and skips past the new one)
    relay = relay_client.relay
    old = relay.open("voice-left", str(upstream.make_url("/slow")), "audio/mpeg")
    r1 = await relay_client.get(f"/media/{old}")
    await r1.content.readexactly(4096)
    new = relay.open("voice-left", str(upstream.make_url("/slow")), "audio/mpeg", linger=0.3)
    assert relay.current("voice-left") == new
    assert (await relay_client.get(f"/media/{old}")).status == 404    # the old id stops working at once
    assert await drain(r1) == 15 * 4096                               # its fetch goes on (here, to the end)
    slow = relay.open("voice-left", str(upstream.make_url("/slow")), "audio/mpeg")
    r2 = await relay_client.get(f"/media/{slow}")
    await r2.content.readexactly(4096)
    relay.open("voice-left", str(upstream.make_url("/slow")), "audio/mpeg")   # a plain new play: cut at once
    assert await drain(r2) < 14 * 4096


async def test_the_relay_route_is_open_and_media_base_follows_the_link():
    from types import SimpleNamespace

    from homespeak.voice.app import media_base

    def req(secure, host):
        return SimpleNamespace(secure=secure, host=host, url=SimpleNamespace(host=host.rsplit(":", 1)[0].strip("[]")))
    plain = SimpleNamespace(tls=SimpleNamespace(plain=True), public_url="http://hs.lan:18765", listen_port=8765)
    assert media_base(req(False, "hs.lan:8765"), plain) == "http://hs.lan:8765"
    assert media_base(req(True, "hs.lan:8766"), plain) == "http://hs.lan:18765"       # off a second TLS session
    # ws:// off (production): the plain port still serves /sounds and /media, so music stays off TLS
    ws_off = SimpleNamespace(tls=SimpleNamespace(plain=False), public_url="", listen_port=8765)
    assert media_base(req(True, "hs.lan:8766"), ws_off) == "http://hs.lan:8765"
    assert media_base(req(True, "[fd00::5]:8766"), ws_off) == "http://[fd00::5]:8765"


# ------------------------------------------------------------------ the tools on a device, and the stop rules
async def test_play_goes_to_this_device_when_it_can(toolset, mctx, media, media_dev, services):
    await link(media)
    r = await call(toolset, mctx, "play_music", query="Norah Jones", kind="artist")
    assert r["ok"] and r["speaker"] == "this device" and r["playing"]["untrusted_title"] == "Norah Jones"
    assert services.ha.calls == [] and media_dev.types("voice-left") == ["media.play"]
    assert mctx.conversation.web_used_in == mctx.conversation.turn_index      # the title is outside text
    next_turn(mctx)
    # a named HA speaker still gets it
    r = await call(toolset, mctx, "play_music", query="Kind of Blue", kind="album", speaker="kitchen speaker")
    assert r["speaker"] == "kitchen display" and services.ha.calls[-1].service == "play_media"
    # with no Music Assistant, "play" here goes to the room's speaker, as before
    next_turn(mctx)
    media.set_backend(None)
    r = await call(toolset, mctx, "play_music", query="Kind of Blue", kind="album")
    assert services.ha.calls[-1].entity_ids == ["media_player.bedroom_display"]


async def test_play_on_another_device_by_name_or_room(toolset, mctx, media, media_dev, services):
    await link(media)
    await link(media, "office-satellite1", "office")
    r = await call(toolset, mctx, "play_music", query="KEXP", kind="radio", speaker="the office satellite")
    assert r["ok"] and r["speaker"] == "office-satellite1" and r["room"] == "office"
    assert media_dev.types("office-satellite1") == ["media.play"] and "voice-left" not in media_dev.sent
    next_turn(mctx)
    r = await call(toolset, mctx, "play_music", query="Norah Jones", speaker="office")     # the room's device
    assert r["speaker"] == "office-satellite1" and services.ha.calls == []
    next_turn(mctx)
    r = await call(toolset, mctx, "play_music", query="Norah Jones", speaker="office HomePod")   # an HA name wins
    assert services.ha.calls[-1].entity_ids == ["media_player.office_homepod"]
    next_turn(mctx)
    await media.device_offline("office-satellite1")
    r = await call(toolset, mctx, "play_music", query="Norah Jones", speaker="office satellite")
    # the second play replaced the first, with no stop between (a skip: the device's player stops the old one)
    assert "error" in r and media_dev.types("office-satellite1") == ["media.play", "media.play"]


async def test_stop_the_music_acts_only_here(toolset, mctx, media, media_dev, services):
    await link(media)
    await link(media, "office-satellite1", "office")
    await media.play("office-satellite1", "KEXP")
    services.ha.set_state("media_player.kitchen_display", "playing")
    # "stop the music" said here: nothing plays here, so nothing stops anywhere (no fallback, no asking)
    r = await call(toolset, mctx, "music_control", action="stop")
    assert r["error"] == "No music is playing here."
    assert media.dev("office-satellite1").state == "playing" and services.ha.calls == []
    # "stop the music on the office satellite": that one
    r = await call(toolset, mctx, "music_control", action="stop", speaker="office satellite")
    assert r["ok"] and media.dev("office-satellite1").state == "stopped"
    # music here: "pause" and "stop" are this device's
    await media.play("voice-left", "Norah Jones")
    r = await call(toolset, mctx, "music_control", action="pause")
    assert r == {"ok": True, "action": "pause", "speaker": "this device"} and media.dev("voice-left").state == "paused"
    r = await call(toolset, mctx, "music_control", action="stop")
    assert r["ok"] and media.dev("voice-left").state == "stopped"
    assert services.ha.state("media_player.kitchen_display")["state"] == "playing"


async def test_resume_while_it_plays_says_so_and_changes_nothing(toolset, mctx, media, media_dev, services):
    """Dec 26 2026: "resume" with nothing paused sent a new play. Now it says it is already playing."""
    from homespeak.voice.tools.music import ALREADY_PLAYING
    await link(media)
    await media.play("voice-left", "Norah Jones")
    sent = list(media_dev.types("voice-left"))
    r = await call(toolset, mctx, "music_control", action="resume")
    assert r == {"ok": True, "action": "resume", "speaker": "this device", "note": ALREADY_PLAYING}
    assert media_dev.types("voice-left") == sent and media.dev("voice-left").state == "playing"
    await call(toolset, mctx, "music_control", action="pause")
    r = await call(toolset, mctx, "music_control", action="resume")       # paused: it resumes
    assert r.get("note") is None and r["ok"] and media.dev("voice-left").state == "playing"


async def test_resume_on_a_playing_ha_speaker_says_so(toolset, mctx, services):
    from homespeak.voice.tools.music import ALREADY_PLAYING
    services.ha.set_state("media_player.bedroom_display", "playing")
    r = await call(toolset, mctx, "music_control", action="resume")
    assert r["note"] == ALREADY_PLAYING and services.ha.calls == []
    services.ha.set_state("media_player.bedroom_display", "buffering")              # starting
    r = await call(toolset, mctx, "music_control", action="resume")
    assert r["note"] == ALREADY_PLAYING and services.ha.calls == []
    r = await call(toolset, mctx, "music_control", action="resume", speaker="bedroom display")
    assert r["note"] == ALREADY_PLAYING and services.ha.calls == []
    services.ha.set_state("media_player.bedroom_display", "paused")
    r = await call(toolset, mctx, "music_control", action="resume")      # paused: it resumes
    assert r["ok"] and "note" not in r and services.ha.calls[-1].service == "media_play"


async def test_a_device_without_music_stops_its_rooms_speaker_only(toolset, mctx, services):
    # no caps.media here: its music is its room's HA speaker, never another room's
    services.ha.set_state("media_player.kitchen_display", "playing")
    r = await call(toolset, mctx, "music_control", action="pause")
    assert r["error"] == "No music is playing here." and services.ha.calls == []
    services.ha.set_state("media_player.bedroom_display", "playing")
    r = await call(toolset, mctx, "music_control", action="pause")
    assert r["speaker"] == "bedroom display" and services.ha.calls[-1].entity_ids == ["media_player.bedroom_display"]


async def test_volume_means_whichever_is_playing(toolset, mctx, media, media_dev, services, device_send):
    await link(media)
    await services.sounds.play("voice-left", "ocean")
    r = await call(toolset, mctx, "music_control", action="volume", level=3)        # the sleep sound's
    assert r["what"] == "sleep sound" and device_send.sent[-1] == {"t": "sound.volume", "level": 3}
    await media.play("voice-left", "Norah Jones")
    r = await call(toolset, mctx, "set_sound_volume", level=6)                      # the music's
    assert r["what"] == "music" and media_dev.of("voice-left")[-1] == {"t": "media.volume", "level": 6}


async def test_whats_playing_on_a_device_is_outside_text(toolset, mctx, media):
    await link(media)
    await link(media, "office-satellite1", "office")
    await media.play("office-satellite1", "Kind of Blue", "album")
    r = await call(toolset, mctx, "whats_playing")
    assert r["speakers"] == [{"speaker": "office-satellite1", "room": "office", "state": "playing", "volume": 4,
                              "untrusted_title": "So What", "untrusted_artist": "Miles Davis"}]
    assert mctx.conversation.web_used_in == mctx.conversation.turn_index
    next_turn(mctx)
    r = await call(toolset, mctx, "whats_playing", speaker="here")
    assert r["speakers"] == [{"speaker": "this device", "room": "bedroom", "state": "stopped", "volume": 4}]
    assert mctx.conversation.web_used_in != mctx.conversation.turn_index


async def test_move_music_says_devices_arent_built_yet(toolset, mctx, media, services):
    await link(media)
    services.features = Features(music_provider="music_assistant")
    r = await call(toolset, mctx, "move_music")
    assert "isn't built yet" in r["error"]


async def test_good_night_stops_the_music_here(toolset, mctx, media, services):
    await link(media)
    await link(media, "office-satellite1", "office")
    await media.play("voice-left", "Norah Jones")
    await media.play("office-satellite1", "KEXP")
    services.features = Features(good_night={"turn_off": [], "close": [], "lock": [], "sound": ""})
    mctx.conversation.user_text = "good night"
    r = await call(toolset, mctx, "good_night")
    assert "stop the music" in r["done"] and media.dev("voice-left").state == "stopped"
    assert media.dev("office-satellite1").state == "playing"                 # only the device it is said to


async def test_a_bare_stop_stays_local(toolset, ctx, media, services):
    await link(media)
    await link(media, "office-satellite1", "office")
    assert local_stop_target(services, "voice-left", "bedroom") == ""
    await media.play("office-satellite1", "KEXP")
    assert local_stop_target(services, "voice-left", "bedroom") == ""        # never another device's music
    assert (await local_stop(services, toolset, ctx))[0] == "end_conversation"
    await services.sounds.play("voice-left", "ocean")
    assert local_stop_target(services, "voice-left", "bedroom") == "sound"
    await media.play("voice-left", "Norah Jones")                            # music replaced the sound
    assert local_stop_target(services, "voice-left", "bedroom") == "music"
    name, args, result = await local_stop(services, toolset, ctx)
    assert (name, args) == ("music_control", {"action": "stop"}) and result["ok"]
    assert media.dev("voice-left").state == "stopped" and media.dev("office-satellite1").state == "playing"


async def test_a_bare_stop_takes_the_rooms_music_before_the_sleep_sound(toolset, mctx, services):
    # D120's order: music (this device's, or its room's HA speaker's) before the sleep sound
    await services.sounds.play("voice-left", "ocean")
    services.ha.set_state("media_player.bedroom_display", "playing")
    assert local_stop_target(services, "voice-left", "bedroom") == "music"
    name, _, result = await local_stop(services, toolset, mctx)
    assert name == "music_control" and services.ha.calls[-1].entity_ids == ["media_player.bedroom_display"]
    assert services.sounds.dev("voice-left").playing                       # the sleep sound plays on
    services.ha.set_state("media_player.bedroom_display", "paused")
    assert local_stop_target(services, "voice-left", "bedroom") == "sound"


async def test_the_now_line_says_music_only_on_a_device_that_plays_it(services, media):
    assert "Music here" not in describe_now(services, "voice-left", "bedroom")
    await link(media)
    assert "Music here: none playing." in describe_now(services, "voice-left", "bedroom")
    await media.play("voice-left", "Norah Jones")
    line = describe_now(services, "voice-left", "bedroom")
    assert "Music here: playing at volume 4." in line and "Norah" not in line      # no outside text in the prompt


# ------------------------------------------------------------------ the hub: hello, media.state, the link going
@pytest.fixture
def hub_with_music(cfg, services, toolset, ma):
    from homespeak.voice.brains.chain import ChainBrain
    from homespeak.voice.brains.llm import ScriptedLLM
    from homespeak.voice.devices.hub import Hub
    from homespeak.voice.speech.fake import FakeTTS
    from homespeak.voice.turnlog.store import TurnLog
    from test_endings import SeqSTT

    def make(texts):
        services.media = MediaController(None, backend=ma, sounds=services.sounds)
        llm = ScriptedLLM([])
        brain = ChainBrain("test", "S", llm, SeqSTT(texts), FakeTTS())
        hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
        hub.llm = llm
        return hub
    return make


async def hello(hub, name="voice-left", media=SAT1):
    from test_chain_and_hub import FakeLink
    link_ = FakeLink()
    sat = await hub.satellite_connected(name, link_)
    hub.services.media.set_base(name, "http://voice.invalid:8765")
    await hub.satellite_message(sat, {"t": "hello", "fw": "test", "mute": False,
                                      "caps": {"sounds": [{"id": "ocean", "hash": "x"}], "media": media}})
    return sat, link_


async def test_the_hub_registers_the_player_and_passes_state_on(hub_with_music, ma):
    hub = hub_with_music([])
    sat, link_ = await hello(hub)
    m = hub.services.media
    assert ma.calls == [("register", "voice-left", "flac")] and m.has_media("voice-left")
    await m.play("voice-left", "Norah Jones")
    sent = [x for x in link_.text if x["t"] == "media.play"]
    assert sent and sent[-1]["url"].startswith("http://voice.invalid:8765/media/") and sent[-1]["format"] == "flac"
    await hub.satellite_message(sat, {"t": "media.state", "state": "playing", "volume": 5})
    assert m.dev("voice-left").state == "playing" and ma.reports[-1][1] == {"state": "playing", "volume": 50}
    await hub.satellite_disconnected(sat)
    assert ma.players["voice-left"]["available"] is False and m.relay.current("voice-left") is None
    # a device without caps.media gets no player
    sat2, _ = await hello(hub, "voice-right", media=None)
    assert not m.has_media("voice-right") and len(ma.calls) == 3


async def test_a_bare_stop_in_the_hub_stops_this_devices_music(hub_with_music, ma):
    from test_endings import ended, say
    hub = hub_with_music(["stop"])
    sat, link_ = await hello(hub)
    await hub.services.media.play("voice-left", "Norah Jones")
    await hub.satellite_message(sat, {"t": "media.state", "state": "playing", "volume": 4})
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await ended(hub)
    assert "media.stop" in link_.types() and hub.llm.requests == []
    assert hub.services.media.dev("voice-left").state == "stopped" and ("command", "voice-left", "stop") in ma.calls


# ------------------------------------------------------------------ a device that can't (D124)
def _caps_for(table):
    from homespeak.core.capabilities import resolve

    def caps(name):
        voice, off = table.get(name, (None, []))
        return resolve(voice_role=voice is not None, display_role=voice is None, voice=voice, off=off)
    return caps


async def test_a_named_device_that_can_t_play_says_why_and_offers_the_nearest(toolset, mctx, media, media_dev,
                                                                               services):
    await link(media)                                              # voice-left, in the bedroom, plays
    sat = {"connected": True, "proto": "1.9", "board": "satellite1", "caps": {"speaker": True, "media": SAT1}}
    old = {"connected": True, "proto": "1.3", "board": "satellite1", "caps": {"speaker": True}}
    services.device_rooms = lambda: {"voice-left": "bedroom", "office-satellite1": "office", "den-mac": "bedroom",
                                     "screen-left": "bedroom"}
    services.device_caps = _caps_for({"voice-left": (sat, []), "office-satellite1": (sat, ["media"]),
                                      "den-mac": (old, [])})
    # switched off: why, and the room's speaker instead
    r = await call(toolset, mctx, "play_music", query="Norah Jones", speaker="the office satellite")
    assert r["error"] == "The office satellite can't play music: music is switched off on it."
    assert r["instead"] == "office homepod" or "homepod" in r["instead"].lower()
    assert media_dev.types("office-satellite1") == []
    next_turn(mctx)
    # firmware too old: the device in its room that plays
    r = await call(toolset, mctx, "play_music", query="Norah Jones", speaker="den mac")
    assert r["error"] == "The den mac can't play music: its firmware can't play music yet."
    assert r["instead"] == "voice-left (bedroom)" and "offer to play it on voice-left (bedroom)" in r["say"]


async def test_a_screen_has_no_speaker_for_music(toolset, mctx, media, media_dev, services):
    services.device_rooms = lambda: {"voice-left": "bedroom", "screen-left": "bedroom", "office-screen": "office"}
    services.device_caps = _caps_for({})
    r = await call(toolset, mctx, "play_music", query="Norah Jones", speaker="the office screen")
    if "error" in r:          # the office has an HA speaker, so the screen's name may still find it; if not:
        assert r["error"] == "The office screen can't play music: it has no speaker for music."
        assert r["instead"]
    # nothing Homespeak knows by that name: the speaker error stands, unchanged
    next_turn(mctx)
    r = await call(toolset, mctx, "play_music", query="Norah Jones", speaker="the garage boombox")
    assert "instead" not in r


async def test_screen_in_the_name_fits_a_device_that_shows_one(toolset, mctx, media, media_dev, services):
    """ "the nightstand screen" for a screen named nightstand-left (#159): "screen" fits a device that shows one."""
    services.device_rooms = lambda: {"voice-left": "bedroom", "nightstand-left": "bedroom"}
    services.device_caps = _caps_for({"voice-left": ({"connected": False}, [])})
    r = await call(toolset, mctx, "play_music", query="Norah Jones", speaker="the nightstand screen")
    assert r["error"] == "The nightstand screen can't play music: it has no speaker for music."
    assert r["device"] == "nightstand-left" and r["instead"]
    assert media_dev.types("nightstand-left") == []


async def test_screen_in_the_name_finds_a_screen_that_plays_and_this_room_first(toolset, mctx, media, media_dev,
                                                                                  services):
    # a device that shows a screen and plays (a Pi with voice, say), named by "screen": it plays there (review, #228)
    await link(media, "pi-office", "office")
    pi = {"connected": True, "proto": "1.11", "board": "", "caps": {"speaker": True, "display": True, "media": SAT1}}
    services.device_rooms = lambda: {"voice-left": "bedroom", "pi-office": "office"}
    services.device_caps = _caps_for({"pi-office": (pi, []), "voice-left": ({"connected": False}, [])})
    r = await call(toolset, mctx, "play_music", query="Norah Jones", kind="artist", speaker="the office screen")
    assert r.get("ok") and media_dev.types("pi-office") == ["media.play"], r


async def test_the_screen_never_jumps_to_another_room_s_that_plays(toolset, mctx, media, media_dev, services):
    # "play it on the screen" in the bedroom, whose screen can't play, while the office Pi can (review, #228)
    await link(media, "pi-office", "office")
    pi = {"connected": True, "proto": "1.11", "board": "", "caps": {"speaker": True, "display": True, "media": SAT1}}
    services.device_rooms = lambda: {"voice-left": "bedroom", "nightstand-left": "bedroom", "pi-office": "office"}
    services.device_caps = _caps_for({"pi-office": (pi, []), "voice-left": ({"connected": False}, [])})
    r = await call(toolset, mctx, "play_music", query="Norah Jones", speaker="the screen")
    assert media_dev.types("pi-office") == [] and r["device"] == "nightstand-left", r
    next_turn(mctx)
    # with no screen in this room, the one that plays is the screen meant
    services.device_rooms = lambda: {"voice-left": "bedroom", "pi-office": "office"}
    r = await call(toolset, mctx, "play_music", query="Norah Jones", kind="artist", speaker="the screen")
    assert r.get("ok") and media_dev.types("pi-office") == ["media.play"], r


async def test_the_screen_names_this_room_s_first(toolset, mctx, media, media_dev, services):
    # "the screen" with only screens that can't play: this room's is the one named, and its room's speaker offered
    services.device_rooms = lambda: {"voice-left": "bedroom", "kitchen-panel": "kitchen", "nightstand-left": "bedroom"}
    services.device_caps = _caps_for({"voice-left": ({"connected": False}, [])})
    r = await call(toolset, mctx, "play_music", query="Norah Jones", speaker="the screen")
    assert r["device"] == "nightstand-left" and "bedroom" in r["instead"].lower()


def test_caps_for_a_screen_the_voice_config_knows():
    from types import SimpleNamespace
    from homespeak.voice.devices.hub import caps_for, rooms_of
    dev = SimpleNamespace(capabilities=["voice"], off=[], room="bedroom", screen="nightstand-left")
    cfg = SimpleNamespace(devices={"voice-left": dev}, screens={"nightstand-left": "voice-left"},
                          device=lambda n: {"voice-left": dev}.get(n))
    caps = caps_for(cfg, "nightstand-left")
    assert caps["display"]["state"] == "yes" and caps["media"]["state"] == "no"
    assert caps_for(cfg, "voice-left")["display"]["state"] == "no"
    assert rooms_of(cfg) == {"voice-left": "bedroom", "nightstand-left": "bedroom"}


async def test_turn_it_down_stops_at_the_lowest_level(toolset, mctx, media, media_dev):
    # Dec 25 2026: "turn it down" at level 1 went to 0 ("Music's at zero now"), silent while it still played
    await link(media)
    await media.play("voice-left", "Norah Jones", "artist")
    await media.control("voice-left", "volume", 2)
    r = await media.control("voice-left", "quieter")
    assert r["ok"] and r["volume"] == 1 and r["lowest"]                            # down to 1, and it says so
    sent = media_dev.types("voice-left").count("media.volume")
    r = await call(toolset, mctx, "music_control", action="quieter")
    assert r["ok"] and r["volume"] == 1 and "lowest" in r["note"]
    assert media_dev.types("voice-left").count("media.volume") == sent and media.dev("voice-left").volume == 1
    r = await call(toolset, mctx, "set_sound_volume", change=-3)                  # the sleep-sound tool's way too
    assert r["what"] == "music" and r["volume"] == 1 and media.dev("voice-left").volume == 1
    await media.control("voice-left", "volume", 4)
    r = await call(toolset, mctx, "set_sound_volume", change=-5)
    assert r["volume"] == 1 and r["lowest"]                                       # not 0
    assert (await media.control("voice-left", "volume", 0))["volume"] == 0        # off only when asked for
    assert "off" in (await media.control("voice-left", "quieter"))["note"]
    await media.control("voice-left", "volume", 10)
    r = await call(toolset, mctx, "music_control", action="louder")
    assert r["ok"] and r["volume"] == 10 and "loud" in r["note"]


async def test_a_skip_that_cant_happen_says_so(toolset, mctx, media):
    # a station can't skip, and the last track has nothing after it: the tool says so, the agent tells
    await link(media)
    await media.play("voice-left", "KEXP", "radio")
    r = await call(toolset, mctx, "music_control", action="next")
    assert r["error"] == "It's a radio station: it can't skip." and "ok" not in r
    await media.play("voice-left", "Come Away with Me", "track")
    assert (await call(toolset, mctx, "music_control", action="next"))["error"].startswith("That's the last")
    assert (await call(toolset, mctx, "music_control", action="previous"))["error"].startswith("That's the first")
    await media.play("voice-left", "Kind of Blue", "album")
    assert (await call(toolset, mctx, "music_control", action="next"))["ok"]


async def test_a_genre_plays_a_playlist(toolset, mctx, media, ma):
    await link(media)
    r = await call(toolset, mctx, "play_music", query="Chill Evening", kind="genre")
    assert r["ok"] and r["playing"]["kind"] == "playlist" and ma.calls[-1][3] == "genre"


async def test_a_play_at_volume_0_turns_it_up_and_says_so(toolset, mctx, media, media_dev):
    # Dec 25 2026: the Satellite1 was left at volume 0, and "play some jazz" played it silently
    await link(media)
    await media.control("voice-left", "volume", 0)
    r = await call(toolset, mctx, "play_music", query="Norah Jones", kind="artist")
    assert r["ok"] and r["volume"] == 3 and r["note"] == "The volume was at 0, so I turned it up to 3."
    assert media.dev("voice-left").volume == 3 and media_dev.types("voice-left")[-1] == "media.volume"
    await media.control("voice-left", "volume", 6)                  # the last level it was heard at comes back
    await media.control("voice-left", "volume", 0)
    r = await media.play("voice-left", "Kind of Blue", "album")
    assert r["volume"] == 6 and media.dev("voice-left").volume == 6
    r = await media.play("voice-left", "Kind of Blue", "album")      # audible already: nothing changes
    assert "note" not in r and media.dev("voice-left").volume == 6


async def test_the_floor_says_the_same_words_each_time(media):
    from homespeak.voice.media.controller import LOWEST_ALREADY, LOWEST_NOTE
    await link(media)
    await media.play("voice-left", "Norah Jones", "artist")
    await media.control("voice-left", "volume", 2)
    assert (await media.control("voice-left", "quieter"))["note"] == LOWEST_NOTE
    assert (await media.control("voice-left", "quieter"))["note"] == LOWEST_ALREADY
    assert "'volume 0'" in LOWEST_NOTE and "'volume 0'" in LOWEST_ALREADY


def test_music_commands_go_to_music_control_and_its_notes_are_said():
    from homespeak.voice.tools.music import tools
    t = {x.name: x for x in tools()}
    d = t["music_control"].description
    assert "never ha_control" in d and "'next'" in d and "say it as written" in d
    assert "say it as written" in t["play_music"].description


async def test_a_satellite1_is_named_by_its_own_name(hub_with_music, services):
    hub = hub_with_music([])
    sat, _ = await hello(hub)
    assert "Nightstand: bedroom." in hub._context(sat)               # a nightstand (no board said) stays one
    sat.board = "satellite1"
    line = hub._context(sat)
    assert "This device: the bedroom Satellite1, in the bedroom." in line and "Nightstand:" not in line
    assert "never 'the nightstand'" in line
    sat.cfg.label = "Office speaker"
    assert "This device: Office speaker, in the bedroom." in hub._context(sat)
async def test_why_the_last_link_ended_stays_until_the_next_hello(hub_with_music):
    from test_chain_and_hub import FakeLink
    hub = hub_with_music([])
    sat = await hub.satellite_connected("voice-left", FakeLink())
    await hub.satellite_message(sat, {"t": "hello", "fw": "test", "mute": False, "caps": {},
                                      "diag": {"heap_free": 70000, "drop": {"why": "no pong", "during": "music"}}})
    assert sat.diag["drop"] == {"why": "no pong", "during": "music"}
    await hub.satellite_message(sat, {"t": "diag", "why": "periodic", "diag": {"heap_free": 69000}})
    assert sat.diag["heap_free"] == 69000 and sat.diag["drop"]["why"] == "no pong"       # kept for the Devices page
    await hub.satellite_message(sat, {"t": "hello", "fw": "test", "mute": False, "caps": {}, "diag": {"heap_free": 1}})
    assert "drop" not in sat.diag                                                           # a new link: gone
