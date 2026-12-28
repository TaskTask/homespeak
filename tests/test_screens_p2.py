# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Protocol 2: the encoder against the firmware reference, the engine's protocol 2 driver, and the relay from the
voice process. No broker, no Home Assistant, no screen."""
import asyncio
from pathlib import Path

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from test_screens import (  # noqa: F401
    HA,
    WHEN,
    _free_port,
    engine,
    sample,
    write_screen,
)

from homespeak.screens import p2
from homespeak.screens.engine import P2_WINDOW
from homespeak.screens.service import Control
from homespeak.voice.screen_relay import ScreenRelay, is_hello

DATA = Path(__file__).parent / "data" / "p2"


def hello(hashes=(), caps=0):
    return p2.cbor([p2.HELLO, [2, 0], "0.9.0", "sunton-4.3", 800, 480, caps, list(hashes)])


class Link:
    """The screen's side of a protocol 2 link, as the engine sees it."""

    def __init__(self):
        self.out = []
        self.up = True

    async def send(self, data):
        if not self.up:
            return False
        self.out.append(bytes(data))
        return True

    def msgs(self):
        return [p2.decode(m)[0] for m in self.out]

    def kinds(self):
        return [m[0] for m in self.msgs()]


async def linked(tmp_path, protocol="2", ha=None, enabled=True, doc=None, caps=0):
    eng, bus = engine(tmp_path, doc or sample(protocol=protocol, enabled=enabled), ha=ha)
    link = Link()
    eng.p2_attach("voice_dev", link.send)
    await eng.p2_message("voice_dev", hello(caps=caps))
    return eng, bus, link


def slot_of(link, name):
    """A list item's slot in the last layout sent, by its name."""
    layout = [m for m in link.msgs() if m[0] == p2.LAYOUT][-1]
    return next(it[0] for it in layout[6] if it[4] == name)


# ---------------------------------------------------------------- the encoder
def test_translation_matches_the_firmware_reference_byte_for_byte():
    """made_up.p2 is homespeak-hardware tools/protocol2/p2enc.py fed made_up.txt (made-up pages, no house data);
    the firmware's own tests hold that encoder to what the screen draws."""
    scr = p2.Screen()
    out = []
    for line in (DATA / "made_up.txt").read_text(encoding="utf-8").split("\n"):
        if line and not line.startswith("#"):
            out += scr.feed(line)
    assert out == p2.read_p2((DATA / "made_up.p2").read_bytes())


def test_parse_refuses_what_is_not_a_message():
    assert p2.parse(p2.cbor([p2.ACK, 0, 3])) == [p2.ACK, 0, 3]
    for bad in (b"", b"\xff", p2.cbor("text"), p2.cbor([]), p2.cbor([p2.ACK]) + b"\x00", b"\x9f\x01\xff",
                b"\x81" * 5000):
        try:
            p2.parse(bad)
        except p2.P2Error:
            continue
        raise AssertionError(bad)
    assert p2.kind_of(hello()) == p2.HELLO and is_hello(hello())
    assert not is_hello(p2.cbor([p2.ACK, 0, 1]))


def test_frame_is_one_show_and_then_one_delta():
    scr = p2.Screen()
    frame = ["dimmode~10~100", "timeout~20", "pageType~cardGrid",
             "entityUpd~T~delete~~~~~~delete~~~~~~light~light.a~~65504~A~1~switch~switch.b~~33840~B~0"]
    kinds = [p2.decode(m)[0][0] for m in scr.feed_frame(frame)]
    assert kinds == [p2.SCREEN, p2.SCREEN, p2.LAYOUT, p2.SHOW, p2.STATE]
    assert scr.ents == {1: ("light.a", "light"), 2: ("switch.b", "switch")}
    assert scr.feed_frame(frame) == []
    frame[-1] = frame[-1].replace("~A~1~", "~A~0~")
    assert [p2.decode(m)[0] for m in scr.feed_frame(frame)] == [[p2.DELTA, 0, 2, [[1, 0, "0"]]]]
    # a screensaver frame has no weather on Homespeak: the clock alone, still one page
    kinds = [p2.decode(m)[0][0] for m in scr.feed_frame(["pageType~screensaver"])]
    assert kinds == [p2.LAYOUT, p2.SHOW, p2.STATE]


# ---------------------------------------------------------------- the engine
async def test_a_1_0_screen_ignores_hello_and_stays_on_mqtt(tmp_path):
    eng, bus, link = await linked(tmp_path, protocol="1.0")
    assert link.msgs() == [[p2.RELEASE]]  # a no-op on a 1.0 screen; the way back for one left on 2
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    assert any(p.startswith("pageType~cardGrid") for _, p in bus.out)
    assert link.msgs() == [[p2.RELEASE]]
    assert eng.status()["screens"][0]["protocol"] == "1.0"


async def test_a_disabled_screen_ignores_hello(tmp_path):
    _eng, bus, link = await linked(tmp_path, enabled=False)
    assert link.msgs() == [[p2.RELEASE]] and bus.out == []


async def test_protocol_2_screen_gets_its_page_on_the_link_and_nothing_on_mqtt(tmp_path):
    ha = HA({"light.lamp": {"state": "on", "attributes": {}}})
    eng, bus, link = await linked(tmp_path, ha=ha)
    assert bus.out == []
    kinds = link.kinds()
    assert p2.LAYOUT in kinds and kinds[-2:] == [p2.SHOW, p2.STATE]
    st = eng.status()["screens"][0]
    assert st["protocol"] == "2" and st["note"] == "" and st["p2"]["layouts"] == 1
    assert st["firmware"] == "0.9.0"
    assert st["reported_board"] == st["board"] != ""   # the hello names its board (the device page's Screen model)

    # A state change is one delta; the same state again is nothing.
    link.out.clear()
    ha.states["light.lamp"] = {"state": "off", "attributes": {}}
    await eng.refresh_current("light.lamp")
    assert link.kinds() == [p2.DELTA]
    await eng.refresh_current("light.lamp")
    assert link.kinds() == [p2.DELTA]
    assert bus.out == []

    # The screen held the layout: a reconnect does not send it again.
    link.out.clear()
    layout_hash = eng.p2links["voice_dev"].screen.pages[eng.p2links["voice_dev"].screen.shown][2]
    await eng.p2_message("voice_dev", hello([layout_hash]))
    assert link.kinds()[-2:] == [p2.SHOW, p2.STATE] and p2.LAYOUT not in link.kinds()


async def test_taps_opens_and_sleep_reach_home_assistant_through_slots(tmp_path):
    ha = HA({"light.lamp": {"state": "on", "attributes": {"brightness": 128}}})
    eng, bus, link = await linked(tmp_path, ha=ha)
    scr = eng.p2links["voice_dev"].screen
    lamp = slot_of(link, "Lamp")
    await eng.p2_message("voice_dev", p2.cbor([p2.TAP, scr.page_id, lamp, "button"]))
    assert ha.calls[-1][:2] == ("light", "turn_off")
    await eng.p2_message("voice_dev", p2.cbor([p2.TAP, scr.page_id, lamp, "brightnessSlider", "40"]))
    assert ha.calls[-1][:3] == ("light", "turn_on", {"brightness_pct": 40})

    # A tap meant for another page (it crossed a page change) is not applied to this one's slots.
    n = len(ha.calls)
    await eng.p2_message("voice_dev", p2.cbor([p2.TAP, scr.page_id + 1, lamp, "button"]))
    assert len(ha.calls) == n

    link.out.clear()
    await eng.p2_message("voice_dev", p2.cbor([p2.OPEN, scr.page_id, lamp]))
    (popup,) = link.msgs()
    assert popup[:3] == [p2.POPUP, p2.P_LIGHT, lamp] and popup[3][3] == "50"

    # Text targets pass through: bExit on the screensaver goes back to the default page.
    eng.docs["voice_dev"]["screensaver"]["enabled"] = True
    await eng.p2_message("voice_dev", p2.cbor([p2.SLEEP, scr.page_id]))
    assert eng.live["voice_dev"]["page"] == "screensaver"
    await eng.p2_message("voice_dev", p2.cbor([p2.TAP, scr.page_id, "screensaver", "bExit"]))
    assert eng.live["voice_dev"]["page"] == "home"


async def test_an_open_light_popup_follows_its_light(tmp_path):
    """Opened while the light is off, the popup has no brightness slider. Turned on from the popup, it gets one:
    the popup is sent again when its light changes, as the add-on did, until the screen closes it."""
    ha = HA({"light.lamp": {"state": "off", "attributes": {}}})
    eng, bus, link = await linked(tmp_path, ha=ha)
    scr = eng.p2links["voice_dev"].screen
    lamp = slot_of(link, "Lamp")
    link.out.clear()
    await eng.p2_message("voice_dev", p2.cbor([p2.OPEN, scr.page_id, lamp]))
    assert link.msgs()[-1][3][2:4] == ["0", "disable"]  # off, no slider

    await eng.p2_message("voice_dev", p2.cbor([p2.TAP, scr.page_id, lamp, "OnOff", "1"]))
    assert ha.calls[-1][:2] == ("light", "turn_on")
    link.out.clear()
    ha.states["light.lamp"] = {"state": "on", "attributes": {"brightness": 255}}
    await eng.on_ha("light.lamp", "off", "on")
    popups = [m for m in link.msgs() if m[0] == p2.POPUP]
    assert popups == [[p2.POPUP, p2.P_LIGHT, lamp, popups[0][3]]] and popups[0][3][2:4] == ["1", "100"]

    # The slider: the popup follows the new brightness.
    await eng.p2_message("voice_dev", p2.cbor([p2.TAP, scr.page_id, lamp, "brightnessSlider", "40"]))
    assert ha.calls[-1][:3] == ("light", "turn_on", {"brightness_pct": 40})
    link.out.clear()
    ha.states["light.lamp"] = {"state": "on", "attributes": {"brightness": 102}}
    await eng.on_ha("light.lamp", "on", "on")
    assert [m[3][3] for m in link.msgs() if m[0] == p2.POPUP] == ["40"]

    # Closed (the screen asks for its page again): no more popups for it.
    await eng.p2_message("voice_dev", p2.cbor([p2.RESYNC, scr.page_id]))
    link.out.clear()
    ha.states["light.lamp"] = {"state": "off", "attributes": {}}
    await eng.on_ha("light.lamp", "on", "off")
    assert p2.POPUP not in link.kinds()


async def test_window_merges_changes_until_the_screen_acks(tmp_path):
    ha = HA({"light.lamp": {"state": "on", "attributes": {}}})
    eng, bus, link = await linked(tmp_path, ha=ha)
    lp = eng.p2links["voice_dev"]
    # The page's first state is seq 1; three deltas fill the window, the rest wait.
    for st in ["off", "on", "off", "on"]:
        ha.states["light.lamp"] = {"state": st, "attributes": {}}
        await eng.refresh_current("light.lamp")
    assert len(lp.unacked) == P2_WINDOW and lp.dirty
    sent, last = len(link.out), lp.screen.seq
    assert link.msgs()[-1][3][0] == [slot_of(link, "Lamp"), p2.F_VALUE, "0"]

    # Acked: one delta with the newest value of each field (on), not the steps in between.
    await eng.p2_message("voice_dev", p2.cbor([p2.ACK, lp.screen.page_id, last]))
    assert not lp.dirty and len(link.out) == sent + 1
    assert link.msgs()[-1] == [p2.DELTA, lp.screen.page_id, last + 1,
                               [[slot_of(link, "Lamp"), p2.F_VALUE, "1"], [slot_of(link, "Lamp"), p2.F_COLOR, 65504]]]
    assert list(lp.unacked) == [last + 1]

    # Merged back to what the screen already shows: nothing to send.
    for st in ["off", "on", "off", "on"]:
        ha.states["light.lamp"] = {"state": st, "attributes": {}}
        await eng.refresh_current("light.lamp")
    await eng.p2_message("voice_dev", p2.cbor([p2.ACK, lp.screen.page_id, lp.screen.seq]))
    assert not lp.dirty


async def test_resync_and_need_answer_from_what_was_sent(tmp_path):
    eng, bus, link = await linked(tmp_path)
    scr = eng.p2links["voice_dev"].screen
    link.out.clear()
    await eng.p2_message("voice_dev", p2.cbor([p2.RESYNC, scr.page_id]))
    assert link.kinds() == [p2.STATE]
    link.out.clear()
    h = scr.pages[scr.shown][2]
    await eng.p2_message("voice_dev", p2.cbor([p2.NEED, h]))
    assert link.kinds() == [p2.LAYOUT, p2.STATE]
    link.out.clear()
    await eng.p2_message("voice_dev", p2.cbor([p2.NEED, 12345]))
    await eng.p2_message("voice_dev", b"\xff\x00")  # garbage is logged and dropped
    assert link.out == []


async def test_fallback_to_mqtt_release_on_reload_and_detach(tmp_path):
    eng, bus, link = await linked(tmp_path)
    # The screen fell back (its link was down 60 s) and announced on MQTT: it gets 1.0 there.
    await eng.on_result("voice_dev", "event,startup,55,eu,device=sunton,fw=1")
    assert any(p.startswith("pageType~cardGrid") for _, p in bus.out)
    assert eng.status()["screens"][0]["protocol"] == "1.0"

    # Its next hello takes it back to 2.
    bus.out.clear()
    await eng.p2_message("voice_dev", hello())
    assert eng.status()["screens"][0]["protocol"] == "2"

    # protocol: 1.0 in its config, then a reload: [8], and 1.0 from then on.
    write_screen(tmp_path, sample(protocol="1.0"))
    link.out.clear()
    await eng.reload()
    assert link.msgs()[0] == [p2.RELEASE]
    assert eng.status()["screens"][0]["protocol"] == "1.0"
    assert any(p.startswith("pageType~cardGrid") for _, p in bus.out)

    eng.p2_detach("voice_dev", owner=object())  # someone else's link: kept
    assert "voice_dev" in eng.p2links
    eng.p2_detach("voice_dev")
    assert "voice_dev" not in eng.p2links


async def test_doorbell_frames_go_in_chunks_on_the_link(tmp_path):
    jpeg = b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00" + b"\x00" * 20000 + b"\xff\xd9"

    class CamHA(HA):
        async def camera_jpeg(self, entity_id):
            return jpeg

    eng, bus, link = await linked(tmp_path, ha=CamHA({}))
    link.out.clear()
    await eng.ring("voice_dev")
    for _ in range(50):
        if sum(1 for k in link.kinds() if k == p2.FRAME) >= 3:
            break
        await asyncio.sleep(0.01)
    frames = [m for m in link.msgs() if m[0] == p2.FRAME]
    assert [m[1:4] for m in frames[:3]] == [[1, 0, 3], [1, 1, 3], [1, 2, 3]]
    assert b"".join(m[4] for m in frames[:3]) == jpeg
    assert not any(t.endswith("/Image") for t, _ in bus.out)
    await eng.p2_message("voice_dev", p2.cbor([p2.FRAME_ACK, 1]))
    assert eng.live["voice_dev"]["acked"] == 1
    for task in eng.stop():
        try:
            await task
        except asyncio.CancelledError:
            pass


async def test_doorbell_next_frame_waits_for_its_ack_on_protocol_2(tmp_path, monkeypatch):
    """Frames share the voice link: over protocol 2 the next frame goes only after the screen acks the last one
    (a fixed pace saturated the link and the screen's heartbeat gave up). A lost ack times out, then streaming
    goes on."""
    from homespeak.screens import engine as engine_mod

    monkeypatch.setattr(engine_mod, "FRAME_INTERVAL_S", 0.02)    # protocol 1.0's pace: not used on 2
    monkeypatch.setattr(engine_mod, "P2_FRAME_ACK_TIMEOUT_S", 0.4)
    jpeg = b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00\xff\xd9"

    class CamHA(HA):
        async def camera_jpeg(self, entity_id):
            return jpeg

    eng, bus, link = await linked(tmp_path, ha=CamHA({}))
    link.out.clear()

    def seqs():
        return [m[1] for m in link.msgs() if m[0] == p2.FRAME]

    await eng.ring("voice_dev")
    await asyncio.sleep(0.2)
    assert seqs() == [1]                      # no ack yet: nothing more, however long the 1.0 pace is
    await eng.p2_message("voice_dev", p2.cbor([p2.FRAME_ACK, 0]))   # a stale ack releases nothing
    await asyncio.sleep(0.05)
    assert seqs() == [1]
    await eng.p2_message("voice_dev", p2.cbor([p2.FRAME_ACK, 1]))
    for _ in range(50):
        if seqs() == [1, 2]:
            break
        await asyncio.sleep(0.01)
    assert seqs() == [1, 2]
    await asyncio.sleep(0.6)                  # frame 2's ack is lost: the timeout sends frame 3, once
    assert seqs() == [1, 2, 3]
    for task in eng.stop():
        try:
            await task
        except asyncio.CancelledError:
            pass


async def test_doorbell_frames_on_protocol_2_are_re_encoded_smaller(tmp_path):
    """A camera JPEG under the 60 KB cap goes as it is on 1.0; on protocol 2, which shares the screen's Wi-Fi with
    voice, it is re-encoded to about 20 KB at the panel's size."""
    import io
    import random

    from PIL import Image

    from homespeak.screens.engine import MAX_FRAME_BYTES, P2_MAX_FRAME_BYTES

    rnd = random.Random(7)
    img = Image.new("RGB", (800, 450))
    img.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) if i % 37 == 0 else (90, 120, 150)
                 for i in range(800 * 450)])
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=70)
    jpeg = buf.getvalue()
    assert P2_MAX_FRAME_BYTES < len(jpeg) < MAX_FRAME_BYTES - 12

    class CamHA(HA):
        async def camera_jpeg(self, entity_id):
            return jpeg

    eng, bus, link = await linked(tmp_path, ha=CamHA({}))
    p2_frame = await eng._fetch_jpeg("camera.door", "sunton-4.3", P2_MAX_FRAME_BYTES)
    assert p2_frame[:2] == b"\xff\xd8" and len(p2_frame) <= P2_MAX_FRAME_BYTES
    with Image.open(io.BytesIO(p2_frame)) as shown:
        assert shown.size == (800, 450)                          # the panel's size, only a lower quality
    assert await eng._fetch_jpeg("camera.door", "sunton-4.3") == jpeg  # 1.0: as it came
    for task in eng.stop():
        try:
            await task
        except asyncio.CancelledError:
            pass


# ---------------------------------------------------------------- the relay
async def test_relay_carries_frames_both_ways_and_replays_hello(tmp_path, monkeypatch):
    port = _free_port()
    monkeypatch.setenv("HOMESPEAK_SCREENS_PORT", str(port))
    eng, bus = engine(tmp_path, sample(protocol="2"))
    runner = await Control(eng, token="tok").start(connect_mqtt=False, connect_ha=False)
    to_screen = []
    got = asyncio.Event()

    async def send(data):
        to_screen.append(data)
        got.set()

    relay = ScreenRelay("voice_dev", send, token=lambda: "tok")
    try:
        await relay.from_screen(hello())
        await asyncio.wait_for(got.wait(), 3)
        await asyncio.sleep(0.1)
        assert p2.decode(to_screen[-1])[0][0] == p2.STATE
        assert eng.status()["screens"][0]["protocol"] == "2"

        # The screens process restarts: the relay comes back and says the screen's hello again.
        await runner.cleanup()
        assert "voice_dev" not in eng.p2links
        to_screen.clear()
        got.clear()
        runner = await Control(eng, token="tok").start(connect_mqtt=False, connect_ha=False)
        await asyncio.wait_for(got.wait(), 5)
        assert eng.p2links["voice_dev"].active
    finally:
        await relay.close()
        await runner.cleanup()


async def test_relay_replays_the_card_state_the_screen_sent_before_it_was_up(tmp_path, monkeypatch):
    """The screen sends its cacheState right after its hello, before the relay has connected; the relay keeps the
    last one and sends it after the hello, so the screens process learns the card is there (the spare,
    2026-12-20), also after it restarts."""
    port = _free_port()
    monkeypatch.setenv("HOMESPEAK_SCREENS_PORT", str(port))
    eng, bus = engine(tmp_path, sample(protocol="2"))
    seen = []
    real = eng.p2_message

    async def spy(name, data):
        seen.append(p2.decode(data)[0][0])
        await real(name, data)

    eng.p2_message = spy
    runner = await Control(eng, token="tok").start(connect_mqtt=False, connect_ha=False)

    async def send(data):
        pass

    relay = ScreenRelay("voice_dev", send, token=lambda: "tok")
    try:
        await relay.from_screen(hello())
        await relay.from_screen(p2.cbor([p2.CACHE_STATE, 1, 0, 61103, []]))   # before the relay is up
        await asyncio.wait_for(relay.connected.wait(), 3)
        for _ in range(100):
            if p2.CACHE_STATE in seen:
                break
            await asyncio.sleep(0.02)
        assert seen[:2] == [p2.HELLO, p2.CACHE_STATE]
        # a new link from the screen: its old card state is not replayed
        await relay.from_screen(hello())
        assert relay.card_state is None
    finally:
        await relay.close()
        await runner.cleanup()


async def test_relay_needs_the_control_token(tmp_path, monkeypatch):
    port = _free_port()
    monkeypatch.setenv("HOMESPEAK_SCREENS_PORT", str(port))
    eng, bus = engine(tmp_path, sample(protocol="2"))
    runner = await Control(eng, token="tok").start(connect_mqtt=False, connect_ha=False)
    try:
        async with aiohttp.ClientSession() as http:
            for headers in ({}, {"Authorization": "Bearer nope"}):
                try:
                    async with http.ws_connect(f"ws://127.0.0.1:{port}/p2?name=voice_dev", headers=headers):
                        raise AssertionError("connected without the token")
                except aiohttp.WSServerHandshakeError as e:
                    assert e.status == 401
            try:
                async with http.ws_connect(f"ws://127.0.0.1:{port}/p2?name=nope",
                                           headers={"Authorization": "Bearer tok"}):
                    raise AssertionError("unknown screen")
            except aiohttp.WSServerHandshakeError as e:
                assert e.status == 404
    finally:
        await runner.cleanup()


async def test_voice_link_passes_binary_to_the_relay_and_keeps_text(cfg, services):
    from homespeak.voice.app import Server
    from homespeak.voice.auth import DeviceAuth, hash_token

    made = []

    class FakeRelay:
        def __init__(self, name, to_screen):
            self.name, self.to_screen, self.got, self.closed = name, to_screen, [], False
            made.append(self)

        async def from_screen(self, data):
            self.got.append(data)
            await self.to_screen(p2.cbor([p2.SHOW, 0, 1, 1]))

        async def close(self):
            self.closed = True

    class Hub:
        def __init__(self):
            self.text = []

        async def screen_connected(self, name, ws):
            return type("Scr", (), {"name": name})()

        async def screen_message(self, scr, m):
            self.text.append(m)

        def screen_disconnected(self, scr):
            pass

    hub = Hub()
    srv = Server(cfg, services, hub=hub, turnlog=None, auth=DeviceAuth({"voice_dev": hash_token("right")}))
    srv.screen_relay = FakeRelay
    name = next(iter(cfg.screens))
    srv.auth = DeviceAuth({name: hash_token("right")})
    app = web.Application()
    app.router.add_get("/v1/screen", srv.screen_ws)
    ts = TestServer(app)
    await ts.start_server()
    try:
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(f"http://{ts.host}:{ts.port}/v1/screen?name={name}",
                                       headers={"Authorization": "Bearer right"}) as ws:
                await ws.send_bytes(hello())
                m = await ws.receive(timeout=2)
                assert m.type == aiohttp.WSMsgType.BINARY and p2.decode(m.data)[0][0] == p2.SHOW
                await ws.send_str('{"t":"hello","fw":"1"}')
                await asyncio.sleep(0.05)
        await asyncio.sleep(0.05)
        assert len(made) == 1 and made[0].got == [hello()] and made[0].closed
        assert hub.text and hub.text[0]["t"] == "hello"
    finally:
        await ts.close()


async def test_turning_protocol_2_on_takes_up_a_screen_already_linked(tmp_path):
    eng, bus, link = await linked(tmp_path, protocol="1.0")
    assert link.msgs() == [[p2.RELEASE]]
    write_screen(tmp_path, sample(protocol="2"))
    link.out.clear()
    await eng.reload()
    assert eng.status()["screens"][0]["protocol"] == "2"
    assert link.kinds()[-2:] == [p2.SHOW, p2.STATE]


async def test_voice_side_gives_a_screen_link_longer_before_calling_it_dead(monkeypatch):
    """The screen's replies can sit behind a doorbell frame on a weak link: its link is dead after 60 s of
    silence, a satellite's after 30 s."""
    import time

    from homespeak.voice import app as voice_app

    class FakeWS:
        def __init__(self):
            self.closed = False
            self.sent = []

        async def send_str(self, s):
            self.sent.append(s)

        async def close(self):
            self.closed = True

    monkeypatch.setattr(voice_app, "PING_S", 0.01)
    quiet_since = time.monotonic() - 45          # nothing heard for 45 s
    ws = FakeWS()
    task = asyncio.create_task(voice_app.Server._pinger(None, ws, lambda: quiet_since, voice_app.SCREEN_DEAD_S))
    await asyncio.sleep(0.05)
    assert not ws.closed and ws.sent             # a screen: still pinging
    task.cancel()
    sat = FakeWS()
    await asyncio.wait_for(voice_app.Server._pinger(None, sat, lambda: quiet_since), 1)
    assert sat.closed                            # a satellite: dead after 30 s


async def test_sleep_without_a_screensaver_goes_home_over_protocol_2(tmp_path):
    """Screensaver off (voice_dev): the screen's sleep timeout returns it to the default page, as the add-on did with
    `sleepReached` and `defaultCard`. Already home, a sleep changes nothing."""
    eng, bus, link = await linked(tmp_path)
    await eng.p2_message("voice_dev", p2.cbor([p2.TAP, eng.p2links["voice_dev"].screen.page_id, "navigate.climate",
                                               "button"]))
    assert eng.live["voice_dev"]["page"] == "climate"
    scr = eng.p2links["voice_dev"].screen
    link.out.clear()
    await eng.p2_message("voice_dev", p2.cbor([p2.SLEEP, scr.page_id]))
    assert eng.live["voice_dev"]["page"] == "home"
    assert p2.SHOW in link.kinds()
    link.out.clear()
    await eng.p2_message("voice_dev", p2.cbor([p2.SLEEP, eng.p2links["voice_dev"].screen.page_id]))
    assert eng.live["voice_dev"]["page"] == "home" and link.out == []


# ---------------------------------------------------------------- density and home layout (screen keys 5 and 6)
LAYOUT_CAPS = "cardData+touch+doorbell+lux+voice+photo+layout"


def layout_settings(link):
    return [m[1:] for m in link.msgs() if m[0] == p2.SCREEN and m[1] in (p2.K_DENSITY, p2.K_HOME_LAYOUT)]


def test_layout_keys_are_sent_once_and_again_after_hello():
    scr = p2.Screen()
    assert [p2.decode(m)[0] for m in scr.layout("comfortable", "classic")] == [
        [p2.SCREEN, p2.K_DENSITY, 0], [p2.SCREEN, p2.K_HOME_LAYOUT, 0]]
    assert scr.layout("comfortable", "classic") == []
    assert [p2.decode(m)[0] for m in scr.layout("compact", "classic")] == [[p2.SCREEN, p2.K_DENSITY, 1]]
    assert [p2.decode(m)[0] for m in scr.layout("compact", "split")] == [[p2.SCREEN, p2.K_HOME_LAYOUT, 1]]
    scr.hello([])
    assert len(scr.layout("compact", "split")) == 2


async def test_a_layout_screen_gets_density_and_home_layout_before_its_page(tmp_path):
    ha = HA({"light.lamp": {"state": "on", "attributes": {}}})
    doc = {**sample(protocol="2"), "density": "compact", "home_layout": "split"}
    eng, _bus, link = await linked(tmp_path, ha=ha, doc=doc, caps=LAYOUT_CAPS)
    assert layout_settings(link) == [[p2.K_DENSITY, 1], [p2.K_HOME_LAYOUT, 1]]
    kinds = link.kinds()
    last_setting = max(i for i, m in enumerate(link.msgs()) if m[0] == p2.SCREEN and m[1] == p2.K_HOME_LAYOUT)
    assert last_setting < kinds.index(p2.SHOW)      # before the page, so the page is built at them

    # a state change sends only its delta: unchanged settings are not sent again
    link.out.clear()
    ha.states["light.lamp"] = {"state": "off", "attributes": {}}
    await eng.refresh_current("light.lamp")
    assert link.kinds() == [p2.DELTA]

    # a reconnect (hello) sends them again
    link.out.clear()
    await eng.p2_message("voice_dev", hello(caps=LAYOUT_CAPS))
    assert layout_settings(link) == [[p2.K_DENSITY, 1], [p2.K_HOME_LAYOUT, 1]]

    # a save that changes them: the reload sends the new values
    write_screen(tmp_path, {**doc, "density": "comfortable", "home_layout": "classic"})
    link.out.clear()
    await eng.reload()
    assert layout_settings(link) == [[p2.K_DENSITY, 0], [p2.K_HOME_LAYOUT, 0]]


async def test_firmware_without_the_layout_cap_gets_no_layout_keys(tmp_path):
    doc = {**sample(protocol="2"), "density": "compact", "home_layout": "split"}
    _eng, _bus, link = await linked(tmp_path, doc=doc, caps="cardData+touch+doorbell+lux+voice+photo")
    assert layout_settings(link) == [] and p2.SHOW in link.kinds()


async def test_a_split_home_of_more_than_6_items_goes_as_a_grid_to_layout_firmware(tmp_path):
    items = [{"entity": f"light.l{i}"} for i in range(5)] + [{"entity": f"sensor.s{i}"} for i in range(3)]
    doc = {**sample(protocol="2"), "home_layout": "split",
           "pages": [{"id": "home", "type": "grid", "title": "Home", "items": items}]}
    _eng, _bus, link = await linked(tmp_path, doc=doc, caps=LAYOUT_CAPS)
    layout = [m for m in link.msgs() if m[0] == p2.LAYOUT][-1]
    assert layout[3] == p2.GRID and len(layout[6]) == 8
    _eng, _bus, old = await linked(tmp_path / "old", doc=doc, caps="cardData+touch+photo")
    assert [m for m in old.msgs() if m[0] == p2.LAYOUT][-1][3] == p2.GRID2


async def test_a_thermo_pages_nav_button_goes_out_on_protocol_2_and_opens_its_page(tmp_path):
    from test_screens import _floors_doc
    doc = _floors_doc(nav={"entity": "navigate.floors", "icon": "mdi:heating-coil"})
    doc["protocol"] = "2"
    eng, bus, link = await linked(tmp_path, doc=doc)
    await eng.show("voice_dev", "climate")
    layout = [m for m in link.msgs() if m[0] == p2.LAYOUT][-1]
    assert layout[3] == p2.THERMO
    up, right = layout[5]
    assert up and right
    scr = eng.p2links["voice_dev"].screen
    assert scr.ents[right[0]] == ("navigate.floors", "nav")
    await eng.p2_message("voice_dev", p2.cbor([p2.TAP, scr.page_id, right[0], "button"]))
    assert eng.live["voice_dev"]["page"] == "floors"


async def test_a_swipe_on_protocol_2_moves_through_a_page_group(tmp_path):
    from test_screens import _group_doc
    doc = _group_doc([["t0", "t1"]])
    doc["protocol"] = "2"
    eng, bus, link = await linked(tmp_path, doc=doc)
    await eng.show("voice_dev", "t0")
    scr = eng.p2links["voice_dev"].screen
    up, right = [m for m in link.msgs() if m[0] == p2.LAYOUT][-1][5]
    assert scr.ents[up[0]] == ("navigate.home", "nav") and scr.ents[right[0]] == ("navigate.t1", "nav")
    await eng.p2_message("voice_dev", p2.cbor([p2.TAP, scr.page_id, up[0], "button", "swipe_prev"]))
    assert eng.live["voice_dev"]["page"] == "t1"
    up, _right = [m for m in link.msgs() if m[0] == p2.LAYOUT][-1][5]
    await eng.p2_message("voice_dev", p2.cbor([p2.TAP, scr.page_id, up[0], "button"]))
    assert eng.live["voice_dev"]["page"] == "home"


# ---------------------------------------------------------------- sensor readings (#163)
async def test_sensor_readings_reach_the_engines_status(tmp_path):
    eng, bus, link = await linked(tmp_path)
    assert eng.status()["screens"][0]["sensors"] == {}
    await eng.p2_message("voice_dev", p2.cbor([p2.SENSOR, p2.SENSOR_LUX, 1235]))
    await eng.p2_message("voice_dev", p2.cbor([p2.SENSOR, p2.SENSOR_BACKLIGHT, 40]))
    await eng.p2_message("voice_dev", p2.cbor([p2.SENSOR, p2.SENSOR_RSSI, -61]))
    assert eng.status()["screens"][0]["sensors"] == {"lux": 12.35, "backlight": 40, "rssi": -61}
    # the last of each kind
    await eng.p2_message("voice_dev", p2.cbor([p2.SENSOR, p2.SENSOR_LUX, 0]))
    assert eng.status()["screens"][0]["sensors"]["lux"] == 0
    # an unknown kind, a value out of range, a short message: ignored, nothing else changes
    for m in ([p2.SENSOR, 99, 5], [p2.SENSOR, p2.SENSOR_BACKLIGHT, 101], [p2.SENSOR, p2.SENSOR_RSSI, 3],
              [p2.SENSOR, p2.SENSOR_LUX, -1], [p2.SENSOR, p2.SENSOR_LUX], [p2.SENSOR, p2.SENSOR_LUX, "12"]):
        await eng.p2_message("voice_dev", p2.cbor(m))
    assert eng.status()["screens"][0]["sensors"] == {"lux": 0, "backlight": 40, "rssi": -61}


async def test_sensor_readings_from_a_screen_not_on_protocol_2_are_ignored(tmp_path):
    eng, bus, link = await linked(tmp_path, protocol="1.0")
    await eng.p2_message("voice_dev", p2.cbor([p2.SENSOR, p2.SENSOR_BACKLIGHT, 40]))
    assert eng.status()["screens"][0]["sensors"] == {}


async def test_a_release_drops_the_readings(tmp_path):
    eng, bus, link = await linked(tmp_path)
    await eng.p2_message("voice_dev", p2.cbor([p2.SENSOR, p2.SENSOR_BACKLIGHT, 40]))
    await eng.p2_release("voice_dev")
    assert eng.status()["screens"][0]["sensors"] == {}


def test_sensor_reading_kinds():
    assert p2.sensor_reading([p2.SENSOR, p2.SENSOR_LUX, 12000000]) == ("lux", 120000.0)
    assert p2.sensor_reading([p2.SENSOR, p2.SENSOR_UPTIME, 42]) == ("uptime", 42)
    assert p2.sensor_reading([p2.SENSOR, p2.SENSOR_RSSI, -128]) is None
    assert p2.sensor_reading([p2.SENSOR, True, True]) is None
