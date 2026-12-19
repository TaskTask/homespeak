"""The photo screensaver: the Immich source (a mock server), frames within each board's budget, the cache, the
rotation on a protocol 2 screen, and the Photos settings API. Every picture here is drawn by Pillow at test time;
names and places are made up."""
import asyncio
import io
import logging
import os
import stat
from datetime import datetime, timezone

import pytest
import yaml
from aiohttp import web
from test_device_editor import _signin, device_api  # noqa: F401
from test_screens import WHEN, engine, sample
from test_screens_p2 import Link

from homespeak.photos import config as pconfig
from homespeak.photos.base import Photo, PhotoError, Selection
from homespeak.photos.cache import FrameCache
from homespeak.photos.fake import FakeSource, drawn_jpeg
from homespeak.photos.frames import BOARD_SIZE, budget, encode, taken_label
from homespeak.photos.immich import ImmichSource, check_url
from homespeak.photos.service import Photos
from homespeak.screens import p2
from homespeak.screens.engine import PHOTO_PAGE, _is_progressive_jpeg, in_hours, weather_now

KEY = "made-up-immich-key-0123456789"


# ---------------------------------------------------------------- frames
def _size(jpeg):
    from PIL import Image
    with Image.open(io.BytesIO(jpeg)) as img:
        return img.size


@pytest.mark.parametrize("board", sorted(BOARD_SIZE))
def test_every_frame_fits_its_board_and_budget_even_for_busy_pictures(board):
    for i, (w, h) in enumerate([(1440, 1080), (1080, 1440), (1920, 600), (640, 480)]):
        out = encode(drawn_jpeg(i, w, h, detail=True), board)
        assert out is not None, (board, w, h)
        assert len(out) <= budget(board)
        assert _size(out) == BOARD_SIZE[board]
        assert out[:2] == b"\xff\xd8" and not _is_progressive_jpeg(out)


def test_a_picture_that_cannot_reach_the_budget_is_skipped():
    assert encode(drawn_jpeg(1, 1440, 1080, detail=True), "sunton-4.3", max_bytes=2000) is None
    assert encode(b"not a picture", "sunton-4.3") is None


def test_the_band_darkens_the_bottom_only():
    from PIL import Image
    white = io.BytesIO()
    Image.new("RGB", (1600, 960), (250, 250, 250)).save(white, format="JPEG")
    with Image.open(io.BytesIO(encode(white.getvalue(), "sunton-4.3"))) as img:
        top, bottom = img.getpixel((400, 20)), img.getpixel((400, 476))
    assert min(top) > 235 and max(bottom) < 150


def test_portrait_is_shown_whole_on_a_dark_fill():
    from PIL import Image
    src = io.BytesIO()
    Image.new("RGB", (900, 1600), (240, 240, 240)).save(src, format="JPEG")
    with Image.open(io.BytesIO(encode(src.getvalue(), "sunton-4.3", band=False))) as img:
        assert max(img.getpixel((10, 240))) < 140      # the blurred, darkened sides
        assert min(img.getpixel((400, 240))) > 220     # the photo itself, centred


def test_taken_label():
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    assert taken_label(datetime(2019, 6, 3, 10, 0), now) == "June 2019"
    assert taken_label(datetime(2026, 6, 14, 10, 0), now) == "14 June 2026"
    assert taken_label(None, now) == ""


def test_hours_across_midnight():
    assert in_hours(8 * 60, "07:00", "22:00") and not in_hours(22 * 60, "07:00", "22:00")
    assert in_hours(23 * 60, "22:00", "06:00") and in_hours(60, "22:00", "06:00")
    assert not in_hours(12 * 60, "22:00", "06:00") and in_hours(5, "07:00", "07:00")


def test_weather_now():
    icon, value = weather_now({"state": "sunny", "attributes": {"temperature": 53.6, "temperature_unit": "°F"}})
    assert icon > 0 and value == "54°F"
    assert weather_now({"state": "unavailable", "attributes": {}}) == (0, "")
    assert weather_now(None) == (0, "")


# ---------------------------------------------------------------- the cache
def test_cache_is_private_capped_and_expires(tmp_path):
    import time
    cache = FrameCache(tmp_path / "data" / "photos-cache", max_bytes=2500)
    now = time.time()
    for i in range(4):
        cache.put(f"k{i}", bytes(1000))
        os.utime(cache.folder / f"k{i}.jpg", (now - 100 + i, now - 100 + i))
    cache.prune()
    assert stat.S_IMODE(cache.folder.stat().st_mode) == 0o700
    assert stat.S_IMODE((cache.folder / "k3.jpg").stat().st_mode) == 0o600
    assert cache.get("k0") is None and cache.get("k1") is None   # over 2500 bytes: oldest first
    assert cache.get("k3") == bytes(1000)
    os.utime(cache.folder / "k3.jpg", (now - 8 * 24 * 3600, now - 8 * 24 * 3600))
    assert cache.get("k3") is None                                # older than a week
    assert cache.clear() == 1 and cache.stats()["frames"] == 0
    assert FrameCache.key("immich", "a", "sunton-4.3") != FrameCache.key("immich", "a", "waveshare-7b")


# ---------------------------------------------------------------- config
def test_config_validates_and_the_key_comes_from_the_store_first(tmp_path, monkeypatch):
    assert pconfig.validate({"immich": {"url": "https://photos.example.lan/"}, "albums": ["a-1"]}) == {
        "source": "immich", "immich": {"url": "https://photos.example.lan"}, "albums": ["a-1"]}
    for bad in ({"albums": "a"}, {"albums": ["../x"]}, {"source": "flickr"}, {"immich": {"url": "ftp://x"}},
                {"immich": {"url": "https://x/some/path"}}):
        with pytest.raises(PhotoError):
            pconfig.validate(bad)
    monkeypatch.setenv("IMMICH_API_KEY", "from-env")
    assert pconfig.read_key(tmp_path) == "from-env"
    (tmp_path / "secrets.yaml").write_text(yaml.safe_dump({"IMMICH_API_KEY": "from-store"}))
    assert pconfig.read_key(tmp_path) == "from-store"
    assert check_url("http://10.0.0.5:2283/api") == "http://10.0.0.5:2283"


# ---------------------------------------------------------------- Immich (a mock server)
@pytest.fixture
async def immich(aiohttp_server):
    seen = {"random": [], "thumb": [], "original": 0, "keys": set()}

    def asset(i, album):
        return {"id": f"{album}-{i}", "type": "IMAGE", "exifInfo": {
            "dateTimeOriginal": "2019-06-03T10:00:00.000Z", "city": "Testville", "state": "Nowhere",
            "country": "United States", "exifImageWidth": 1440, "exifImageHeight": 1080}}

    async def albums(req):
        seen["keys"].add(req.headers.get("x-api-key"))
        if req.headers.get("x-api-key") != KEY:
            return web.json_response({"message": "Invalid API key"}, status=401)
        return web.json_response([{"id": "a1", "albumName": "Made up one", "assetCount": 30},
                                  {"id": "a2", "albumName": "Made up two", "assetCount": 10}])

    async def random_(req):
        body = await req.json()
        seen["random"].append(body)
        album = body["albumIds"][0]
        return web.json_response([asset(i, album) for i in range(body["size"])])

    async def thumb(req):
        seen["thumb"].append(req.query.get("size"))
        # streamed in small pieces, as a real server's preview arrives
        resp = web.StreamResponse(headers={"Content-Type": "image/jpeg"})
        await resp.prepare(req)
        body = drawn_jpeg(1, 1440, 1966, detail=True)
        seen["preview_bytes"] = len(body)
        for i in range(0, len(body), 4096):
            await resp.write(body[i:i + 4096])
            await asyncio.sleep(0)
        await resp.write_eof()
        return resp

    async def original(req):
        seen["original"] += 1
        return web.Response(status=500)

    app = web.Application()
    app.router.add_get("/api/albums", albums)
    app.router.add_post("/api/search/random", random_)
    app.router.add_get("/api/assets/{id}/thumbnail", thumb)
    app.router.add_get("/api/assets/{id}/original", original)
    server = await aiohttp_server(app)
    server.seen = seen
    return server


async def test_immich_lists_albums_picks_from_any_album_and_reads_previews_only(immich):
    src = ImmichSource(str(immich.make_url("")), KEY)
    try:
        albums = await src.albums()
        assert [(a.id, a.count) for a in albums] == [("a1", 30), ("a2", 10)]
        photos = await src.pick(Selection(albums=("a1", "a2")), 20)
        bodies = immich.seen["random"]
        assert [b["albumIds"] for b in bodies] == [["a1"], ["a2"]]  # one query per album: "any of", not "all of"
        assert all(b["type"] == "IMAGE" and b["visibility"] == "timeline" and b["withExif"] and not b["withDeleted"]
                   for b in bodies)
        assert bodies[0]["size"] == 15 and bodies[1]["size"] == 5   # weighted by each album's count
        assert len(photos) == 20 and photos[0].place == "Testville, Nowhere"
        assert photos[0].taken.year == 2019
        jpeg = await src.image(photos[0])
        assert jpeg[:2] == b"\xff\xd8" and len(jpeg) == immich.seen["preview_bytes"] > 100_000
        assert encode(jpeg, "sunton-4.3") is not None
        assert immich.seen["thumb"] == ["preview"] and immich.seen["original"] == 0
    finally:
        await src.close()


async def test_a_refused_key_says_so_without_the_key_or_the_address(immich):
    src = ImmichSource(str(immich.make_url("")), "wrong-key-value")
    with pytest.raises(PhotoError) as e:
        await src.albums()
    await src.close()
    assert "401" in str(e.value) and "wrong-key-value" not in str(e.value) and "127.0.0.1" not in str(e.value)


# ---------------------------------------------------------------- the queue
def _photos(tmp_path, source=None, albums=("album-1",)):
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "photos.yaml").write_text(pconfig.dump(
        {"immich": {"url": "https://photos.example.lan"}, "albums": list(albums)}))
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "secrets.yaml").write_text(yaml.safe_dump({"IMMICH_API_KEY": KEY}))
    src = source or FakeSource(n=12)
    ph = Photos(tmp_path / "config", tmp_path / "data", make=lambda doc, key: src)
    ph.load()
    return ph, src


async def test_queue_draws_without_repeats_and_caches_frames(tmp_path):
    ph, src = _photos(tmp_path)
    assert ph.ready()
    seen = [(await ph.next("sunton-4.3")).photo.id for _ in range(12)]
    assert len(set(seen)) == 12
    assert src.images == 12
    again = await ph.next("sunton-4.3")    # a new round: from the cache, no new fetch
    assert again is not None and src.images == 12 and ph.stats["cache_hits"] == 1
    cache = tmp_path / "data" / "photos-cache"
    assert stat.S_IMODE(cache.stat().st_mode) == 0o700 and len(list(cache.glob("*.jpg"))) == 12


async def test_no_albums_or_no_key_is_not_ready(tmp_path):
    ph, _ = _photos(tmp_path, albums=())
    assert not ph.ready() and await ph.next("sunton-4.3") is None
    (tmp_path / "data" / "secrets.yaml").write_text("{}")
    ph2, _ = _photos(tmp_path)
    (tmp_path / "data" / "secrets.yaml").write_text("{}")
    ph2.load()
    assert not ph2.ready()


async def test_logs_never_hold_a_place_or_an_album_name(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    src = FakeSource(n=3)
    ph, _ = _photos(tmp_path, source=src)
    for _ in range(4):
        await ph.next("sunton-4.3")
    src.fail = True
    ph._queue.clear()
    await ph.next("sunton-4.3")
    text = caplog.text
    assert "Testville" not in text and "Made up" not in text and "photos.example.lan" not in text and KEY not in text


# ---------------------------------------------------------------- the rotation on a screen
def photo_doc(**photos):
    doc = sample(protocol="2")
    doc["sleep_timeout"] = 20
    doc["screensaver"] = {"enabled": True, "kind": "photos", "photos": {"after": 20, "every": 60, **photos}}
    return doc


def hello_caps(caps):
    return p2.cbor([p2.HELLO, [2, 0], "0.9.0", "sunton-4.3", 800, 480, caps, []])


class WeatherHA:
    connected = True
    unit_system = "°F"

    def state(self, eid):
        if eid == "weather.home":
            return {"state": "sunny", "attributes": {"temperature": 54, "temperature_unit": "°F"}}
        return None

    def entities_in(self, domain):
        return ["weather.home"] if domain == "weather" else []


async def photo_screen(tmp_path, caps="cardData+touch+doorbell+lux+voice+photo", now=WHEN, **photos):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    ph, src = _photos(tmp_path)
    eng, _bus = engine(cfg, photo_doc(**photos), now=now, ha=WeatherHA())
    eng.photos = ph
    link = Link()
    eng.p2_attach("voice_dev", link.send)
    await eng.p2_message("voice_dev", hello_caps(caps))
    return eng, link, src


async def ack_frames(eng, link, stop):
    """The screen: acks each photo frame once its last chunk is in."""
    done = 0
    while not stop.is_set():
        frames = [m for m in link.msgs() if m[0] == p2.FRAME and m[2] == m[3] - 1]
        for m in frames[done:]:
            await eng.p2_message("voice_dev", p2.cbor([p2.FRAME_ACK, m[1]]))
        done = len(frames)
        await asyncio.sleep(0.01)


async def stop_engine(eng):
    for task in eng.stop():
        try:
            await task
        except asyncio.CancelledError:
            pass


async def test_idle_screen_goes_from_the_clock_to_photos_and_a_tap_wakes_it(tmp_path):
    eng, link, _src = await photo_screen(tmp_path)
    stop = asyncio.Event()
    acker = asyncio.create_task(ack_frames(eng, link, stop))
    await eng.show("voice_dev", "home")
    await eng.p2_message("voice_dev", p2.cbor([p2.SLEEP, eng.p2links["voice_dev"].screen.page_id]))
    assert eng.live["voice_dev"]["page"] == "screensaver"     # the clock first
    for _ in range(200):
        if any(m[0] == p2.FRAME for m in link.msgs()):
            break
        await asyncio.sleep(0.01)
    assert eng.live["voice_dev"]["page"] == PHOTO_PAGE
    msgs = link.msgs()
    layout = [m for m in msgs if m[0] == p2.LAYOUT][-1]
    assert layout[3] == p2.PHOTO and layout[6][:2] == [1, p2.SHOW_TIME | p2.SHOW_DATE]
    state = [m for m in msgs if m[0] == p2.STATE][-1][3]
    values = {(s, f): v for s, f, v in state}
    assert "54°F" in values.values()
    photo = eng._photo_shown["voice_dev"][0]
    assert (photo.place in values.values()) == bool(photo.place)
    frame = b"".join(m[4] for m in msgs if m[0] == p2.FRAME)
    assert len(frame) <= 20 * 1024 and frame[:2] == b"\xff\xd8"
    # a tap anywhere (bExit) goes to the screen's pages and stops the photos
    scr = eng.p2links["voice_dev"].screen
    await eng.p2_message("voice_dev", p2.cbor([p2.TAP, scr.page_id, "screensaver", "bExit", "1"]))
    assert eng.live["voice_dev"]["page"] == "home"
    assert "voice_dev" not in eng._photo_tasks
    stop.set()
    await acker
    await stop_engine(eng)


async def test_old_firmware_keeps_the_clock(tmp_path):
    eng, link, src = await photo_screen(tmp_path, caps="cardData+touch+doorbell")
    await eng.show("voice_dev", "screensaver")
    await asyncio.sleep(0.05)
    await eng.show("voice_dev", PHOTO_PAGE)
    assert eng.live["voice_dev"]["page"] == "screensaver"
    assert not any(m[0] == p2.FRAME for m in link.msgs()) and src.images == 0
    assert "firmware" in eng.status()["screens"][0]["photos"]["note"]
    await stop_engine(eng)


async def test_outside_the_hours_it_is_the_clock(tmp_path):
    night = datetime(2026, 12, 14, 23, 30, tzinfo=timezone.utc)
    eng, link, src = await photo_screen(tmp_path, now=night)
    await eng.show("voice_dev", "screensaver")
    await asyncio.sleep(0.05)
    assert eng.live["voice_dev"]["page"] == "screensaver" and src.images == 0
    assert "hours" in eng.status()["screens"][0]["photos"]["note"]
    await stop_engine(eng)


async def test_a_reconnect_on_the_photo_page_sends_the_photo_again(tmp_path):
    eng, link, _src = await photo_screen(tmp_path, after=0)
    stop = asyncio.Event()
    acker = asyncio.create_task(ack_frames(eng, link, stop))
    await eng.show("voice_dev", "screensaver")
    for _ in range(200):
        if eng.live["voice_dev"]["page"] == PHOTO_PAGE and eng._photo_shown.get("voice_dev"):
            break
        await asyncio.sleep(0.01)
    link.out.clear()
    await eng.p2_message("voice_dev", hello_caps("touch+photo"))
    kinds = link.kinds()
    assert eng.live["voice_dev"]["page"] == PHOTO_PAGE and p2.FRAME in kinds and p2.STATE in kinds
    stop.set()
    await acker
    await stop_engine(eng)


def test_screen_settings_validate():
    from homespeak.screens.model import ScreenError, validate
    doc = validate("voice_dev", photo_doc(hours={"start": "08:00", "end": "21:30"}, overlay=["time", "place"]))
    ph = doc["screensaver"]["photos"]
    assert doc["screensaver"]["kind"] == "photos" and ph["hours"] == {"start": "08:00", "end": "21:30"}
    assert ph["overlay"] == ["time", "place"] and ph["transition"] == "dip"
    assert validate("voice_dev", sample())["screensaver"] == {"enabled": False}   # a clock screen keeps its shape
    for bad in ({"kind": "slides"}, {"kind": "photos", "photos": {"every": 5}},
                {"kind": "photos", "photos": {"transition": "wipe"}},
                {"kind": "photos", "photos": {"weather": "sensor.temp"}}):
        doc = sample()
        doc["screensaver"] = {"enabled": True, **bad}
        with pytest.raises(ScreenError):
            validate("voice_dev", doc)


# ---------------------------------------------------------------- the Photos settings API
async def test_photos_api_keeps_the_key_write_only_and_drops_it_with_a_new_server(device_api, monkeypatch):
    c = device_api
    headers = await _signin(c)
    r = await c.get("/api/photos", headers=headers)
    assert (await r.json())["key"] == "missing"
    r = await c.put("/api/photos", json={"url": "https://photos.example.lan", "key": KEY, "albums": ["a1"]},
                    headers=headers)
    assert r.status == 200, await r.text()
    body = await (await c.get("/api/photos", headers=headers)).json()
    assert body == {"source": "immich", "url": "https://photos.example.lan", "albums": ["a1"], "key": "store"}
    assert KEY not in yaml.safe_dump(body) and KEY not in (c.cfg / "photos.yaml").read_text()
    assert yaml.safe_load((c.data_dir / "secrets.yaml").read_text())["IMMICH_API_KEY"] == KEY
    # a new server without a key: the stored key goes, and so do the albums of the old one
    r = await c.put("/api/photos", json={"url": "https://elsewhere.example.lan"}, headers=headers)
    assert r.status == 200
    body = await (await c.get("/api/photos", headers=headers)).json()
    assert body["key"] == "missing" and body["albums"] == []
    r = await c.post("/api/photos/albums", json={"url": "https://third.example.lan"}, headers=headers)
    assert r.status == 422 and "key" in (await r.json())["error"]
    r = await c.put("/api/photos", json={"albums": ["../bad"]}, headers=headers)
    assert r.status == 422


async def test_photos_api_is_in_the_screens_scope_only(device_api):
    c = device_api
    r = await c.get("/api/photos", headers={"Authorization": f"Bearer {c.screens_token}"})
    assert r.status == 200
    r = await c.get("/api/photos", headers={"Authorization": f"Bearer {c.agents_token}"})
    assert r.status == 403
