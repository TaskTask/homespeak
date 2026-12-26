# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The photo screensaver: the Immich source (a mock server), frames within each board's budget, the cache, the
rotation on a protocol 2 screen, and the Photos settings API. Every picture here is drawn by Pillow at test time;
names and places are made up."""
import asyncio
import io
import logging
import os
import stat
from dataclasses import replace
from datetime import date, datetime, timezone

import pytest
import yaml
from aiohttp import web
from test_device_editor import _signin, device_api  # noqa: F401
from test_screens import WHEN, engine, sample, write_screen
from test_screens_p2 import Link

from homespeak.photos import config as pconfig
from homespeak.photos.base import Photo, PhotoError, Selection
from homespeak.photos.cache import FrameCache
from homespeak.photos.fake import FakeSource, drawn_jpeg
from homespeak.photos.frames import BOARD_SIZE, budget, caption, encode, encode_pair, pairs_well, taken_label
from homespeak.photos.immich import ImmichSource, check_url, season_window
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


def test_a_busy_photo_keeps_its_detail_within_the_budget():
    """The spare's photos were all blurry (2026-12-20): at 20 KB a busy 800x480 frame fell through every quality
    step into the smoothing ones. Within the budget now it keeps nearly all its edges; every budget also stays
    under the firmware's 60 KB frame buffer."""
    from PIL import Image, ImageFilter, ImageStat
    from homespeak.photos import frames

    def edges(img):
        return ImageStat.Stat(img.convert("L").filter(ImageFilter.FIND_EDGES)).mean[0]

    data = drawn_jpeg(3, 1440, 1080, detail=True)
    ref = frames._band(frames._fill(frames._open(data, 800, 480), 800, 480), 480)
    with Image.open(io.BytesIO(encode(data, "sunton-4.3"))) as sent:
        assert edges(sent) >= 0.8 * edges(ref)
    with Image.open(io.BytesIO(encode(data, "sunton-4.3", max_bytes=20 * 1024))) as old:
        assert edges(old) < edges(ref)               # the old budget: smoothed (what the spare showed)
    assert all(b <= 60 * 1024 - 2048 for b in frames.BUDGET.values())


def test_card_frames_are_made_for_quality_not_for_the_wifi():
    """Frames for the SD card come over slowly: the panel's size at quality 88, within CARD_MAX_BYTES (under the
    firmware's 256 KB card item), not squeezed to the live budget (Ryan, 2026-12-20)."""
    from homespeak.photos import frames
    for board in sorted(BOARD_SIZE):
        data = drawn_jpeg(3, 1440, 1080, detail=True)
        card, live = encode(data, board, card=True), encode(data, board)
        assert len(live) <= budget(board) < len(card) <= frames.CARD_MAX_BYTES
        assert _size(card) == BOARD_SIZE[board] and not _is_progressive_jpeg(card)
        pair = encode_pair(drawn_jpeg(1, 1080, 1440, detail=True), drawn_jpeg(2, 1080, 1440, detail=True), board,
                           card=True)
        assert budget(board) < len(pair) <= frames.CARD_MAX_BYTES
    assert frames.CARD_MAX_BYTES + 64 <= 256 * 1024 and frames.CARD_QUALITIES[0] >= 85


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
    assert taken_label(datetime(2019, 6, 3, 10, 0), now) == "Jun 3 2019"      # the full day, however old
    assert taken_label(datetime(2026, 12, 12, 23, 0), now) == "Dec 12 2026"
    assert taken_label(None, now) == ""


def test_the_day_taken_is_the_local_one_and_never_the_upload():
    from homespeak.photos.immich import to_photo
    exif = {"dateTimeOriginal": "2026-12-13T04:30:00.000Z"}             # 8:30 pm on the 12th in Seattle, in UTC
    local = "2026-12-12T20:30:00.000Z"                                   # Immich's local clock, marked Z
    assert to_photo({"id": "a", "exifInfo": exif, "localDateTime": local}).taken == datetime(2026, 12, 12, 20, 30)
    assert to_photo({"id": "a", "exifInfo": exif}).taken.day == 13      # no local clock: the EXIF moment
    # No EXIF date: Immich's dates are the file's (an upload, a copy), so no date at all
    assert to_photo({"id": "b", "exifInfo": {}, "localDateTime": local, "fileCreatedAt": local}).taken is None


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
    assert FrameCache.key("immich", "a", "sunton-4.3", max_bytes=20480) != FrameCache.key("immich", "a", "sunton-4.3",
                                                                                          max_bytes=49152)


# ---------------------------------------------------------------- config
def test_config_validates_and_the_key_comes_from_the_store_first(tmp_path, monkeypatch):
    assert pconfig.validate({"immich": {"url": "https://photos.example.lan/"}, "albums": ["a-1"]}) == {
        "source": "immich", "immich": {"url": "https://photos.example.lan"}, "albums": ["a-1"], "season_days": 21}
    for bad in ({"albums": "a"}, {"albums": ["../x"]}, {"source": "flickr"}, {"immich": {"url": "ftp://x"}},
                {"immich": {"url": "https://x/some/path"}}):
        with pytest.raises(PhotoError):
            pconfig.validate(bad)
    url = "https://photos.example.lan"
    monkeypatch.setenv("IMMICH_API_KEY", "from-env")
    assert pconfig.read_key(tmp_path, url) == ""                  # a key with no server is never used
    monkeypatch.setenv("IMMICH_KEY_URL", url + "/")
    assert pconfig.read_key(tmp_path, url) == "from-env"
    assert pconfig.read_key(tmp_path, "https://elsewhere.example.lan") == ""
    (tmp_path / "secrets.yaml").write_text(yaml.safe_dump({"IMMICH_API_KEY": "from-store",
                                                           "IMMICH_KEY_URL": "https://other.example.lan"}))
    assert pconfig.read_key(tmp_path, url) == ""                  # the store's key is for its own server
    assert pconfig.read_key(tmp_path, "https://other.example.lan") == "from-store"
    assert check_url("http://photos.example.lan:2283/api") == "http://photos.example.lan:2283"


# ---------------------------------------------------------------- Immich (a mock server)
@pytest.fixture
async def immich(aiohttp_server):
    seen = {"random": [], "thumb": [], "original": 0, "keys": set(), "metadata": []}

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

    async def metadata(req):
        body = await req.json()
        seen["metadata"].append(body)
        album = body["albumIds"][0]
        if body.get("order") == "asc":
            oldest = asset("oldest", album)
            if seen.get("undated_oldest"):   # a scan with no EXIF date: only Immich's own dates
                oldest["exifInfo"].pop("dateTimeOriginal")
                oldest["localDateTime"] = "2019-03-01T09:00:00.000Z"
            return web.json_response({"albums": {}, "assets": {"items": [oldest], "total": 1}})
        year = body["takenAfter"][:4]
        return web.json_response({"albums": {}, "assets": {"items": [asset(f"y{year}-{i}", album) for i in range(2)]}})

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
    app.router.add_post("/api/search/metadata", metadata)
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


async def test_immich_same_time_of_year_asks_each_earlier_year_by_taken_date(immich):
    src = ImmichSource(str(immich.make_url("")), KEY)
    try:
        photos = await src.seasonal(Selection(albums=("a1",)), date(2026, 12, 18), 21)
    finally:
        await src.close()
    bodies = immich.seen["metadata"]
    assert bodies[0]["order"] == "asc" and bodies[0]["size"] == 1          # the album's oldest photo: 2019
    windows = [(b["takenAfter"], b["takenBefore"]) for b in bodies[1:]]
    assert windows[0] == ("2025-11-27T00:00:00.000Z", "2026-01-09T00:00:00.000Z")
    assert windows[-1] == ("2018-11-27T00:00:00.000Z", "2019-01-09T00:00:00.000Z") and len(windows) == 8
    assert all(b["albumIds"] == ["a1"] and b["type"] == "IMAGE" and not b["withDeleted"] for b in bodies)
    assert len(photos) == 16 and len({p.id for p in photos}) == 16


async def test_an_undated_oldest_photo_still_sets_how_far_back_the_season_goes(immich):
    """The caption shows no date without an EXIF date, but the season search still reads the album's oldest photo's
    year from any date Immich has, rather than skipping the album (Codex review on #74)."""
    immich.seen["undated_oldest"] = True
    src = ImmichSource(str(immich.make_url("")), KEY)
    try:
        photos = await src.seasonal(Selection(albums=("a1",)), date(2026, 12, 18), 21)
    finally:
        await src.close()
    assert len(immich.seen["metadata"]) == 9 and len(photos) == 16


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
    (tmp_path / "data" / "secrets.yaml").write_text(yaml.safe_dump({"IMMICH_API_KEY": KEY,
                                                                    "IMMICH_KEY_URL": "https://photos.example.lan"}))
    src = source or FakeSource(n=12)
    ph = Photos(tmp_path / "config", tmp_path / "data", make=lambda doc, key: src)
    ph.load()
    return ph, src


async def test_queue_draws_without_repeats_and_caches_frames(tmp_path):
    ph, src = _photos(tmp_path, source=FakeSource(n=12, portrait_every=0))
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
    shown = eng._photo_shown["voice_dev"][0]
    place = caption(shown, eng.now())[1]
    assert (place in values.values()) == bool(place)
    frame = b"".join(m[4] for m in msgs if m[0] == p2.FRAME)
    assert len(frame) <= budget("sunton-4.3") and frame[:2] == b"\xff\xd8"
    # a tap anywhere (bExit) goes to the screen's pages and stops the photos
    scr = eng.p2links["voice_dev"].screen
    await eng.p2_message("voice_dev", p2.cbor([p2.TAP, scr.page_id, "screensaver", "bExit", "1"]))
    assert eng.live["voice_dev"]["page"] == "home"
    assert "voice_dev" not in eng._photo_tasks
    stop.set()
    await acker
    await stop_engine(eng)


async def test_old_firmware_stays_on_its_pages(tmp_path):
    eng, link, src = await photo_screen(tmp_path, caps="cardData+touch+doorbell")
    await eng.show("voice_dev", "climate")
    await eng.p2_message("voice_dev", p2.cbor([p2.SLEEP, eng.p2links["voice_dev"].screen.page_id]))
    assert eng.live["voice_dev"]["page"] == "home"                # as with the screensaver off: no bare clock
    await eng.show("voice_dev", PHOTO_PAGE)
    assert eng.live["voice_dev"]["page"] == "home"
    assert not any(m[0] == p2.FRAME for m in link.msgs()) and src.images == 0
    assert "firmware" in eng.status()["screens"][0]["photos"]["note"]
    await stop_engine(eng)


async def test_photos_not_set_up_leave_the_screen_on_its_pages(tmp_path):
    eng, link, src = await photo_screen(tmp_path)
    (tmp_path / "data" / "secrets.yaml").write_text("{}")     # no key: photos are not set up
    eng.photos.load()
    await eng.show("voice_dev", "climate")
    await eng.p2_message("voice_dev", p2.cbor([p2.SLEEP, eng.p2links["voice_dev"].screen.page_id]))
    assert eng.live["voice_dev"]["page"] == "home" and src.images == 0
    assert "stays on its pages" in eng.status()["screens"][0]["photos"]["note"]
    await stop_engine(eng)


class TrackingHA(WeatherHA):
    """Records what the engine asks to watch and read now (HAClient.track)."""

    def __init__(self):
        self.tracked = []

    async def track(self, entities, domains=None):
        self.tracked.append((set(entities), set(domains or ())))


async def test_photos_turned_on_take_over_a_screen_already_idle_on_its_page(tmp_path):
    """The screen sends its sleep once per page or touch. Idle on a page with the screensaver off, it is still idle
    when Photos is turned on: the screensaver comes up then, not only after the next touch (the spare, 2026-12-20)."""
    eng, link, _src = await photo_screen(tmp_path)
    eng.ha = TrackingHA()
    off = photo_doc()
    off["screensaver"] = {"enabled": False}
    write_screen(tmp_path / "cfg", off)
    await eng.reload()
    await eng.show("voice_dev", "climate")
    await eng.p2_message("voice_dev", p2.cbor([p2.SLEEP, eng.p2links["voice_dev"].screen.page_id]))
    assert eng.live["voice_dev"]["page"] == "home" and eng.live["voice_dev"]["idle"]
    await eng.tick()
    assert eng.live["voice_dev"]["page"] == "home"                # still off: it stays
    write_screen(tmp_path / "cfg", photo_doc())
    await eng.reload()
    assert eng.live["voice_dev"]["page"] == "screensaver"
    assert any("weather" in domains for _ents, domains in eng.ha.tracked)   # the weather read now, not on its next change
    await stop_engine(eng)


async def test_a_touch_ends_the_idle_and_the_minute_tick_brings_the_screensaver_on(tmp_path):
    eng, link, _src = await photo_screen(tmp_path)
    eng.docs["voice_dev"]["screensaver"]["enabled"] = False
    await eng.show("voice_dev", "climate")
    scr = eng.p2links["voice_dev"].screen
    await eng.p2_message("voice_dev", p2.cbor([p2.SLEEP, scr.page_id]))
    await eng.p2_message("voice_dev", p2.cbor([p2.TAP, scr.page_id, "nothing.here", "button", ""]))
    eng.docs["voice_dev"]["screensaver"]["enabled"] = True
    await eng.tick()
    assert eng.live["voice_dev"]["page"] == "home"                # touched: the screen's own timer decides
    eng.docs["voice_dev"]["screensaver"]["enabled"] = False
    await eng.p2_message("voice_dev", p2.cbor([p2.SLEEP, scr.page_id]))
    eng.docs["voice_dev"]["screensaver"]["enabled"] = True         # e.g. photos to be had again
    await eng.tick()
    assert eng.live["voice_dev"]["page"] == "screensaver"
    await stop_engine(eng)


async def test_albums_with_no_photos_send_the_screen_back_to_its_pages(tmp_path):
    src = FakeSource(n=0)
    eng, link, _ = await photo_screen(tmp_path, after=20)
    eng.photos._make = lambda doc, key: src
    eng.photos.source = src
    await eng.show("voice_dev", "climate")
    await eng.p2_message("voice_dev", p2.cbor([p2.SLEEP, eng.p2links["voice_dev"].screen.page_id]))
    assert eng.live["voice_dev"]["page"] == "screensaver"          # the clock while the first photo is looked for
    for _ in range(200):
        if eng.live["voice_dev"]["page"] == "home":
            break
        await asyncio.sleep(0.01)
    assert eng.live["voice_dev"]["page"] == "home" and not eng.photos.usable()
    # the next idle doesn't put the bare clock up again while the albums are empty
    await eng.show("voice_dev", "climate")
    await eng.p2_message("voice_dev", p2.cbor([p2.SLEEP, eng.p2links["voice_dev"].screen.page_id]))
    assert eng.live["voice_dev"]["page"] == "home"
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


async def _on_the_photos(eng, link):
    await eng.show("voice_dev", "screensaver")
    for _ in range(200):
        if eng.live["voice_dev"]["page"] == PHOTO_PAGE and eng._photo_shown.get("voice_dev") \
                and "frame_wait" not in eng.live["voice_dev"]:   # on the panel (acked) or given up on
            return
        await asyncio.sleep(0.01)
    raise AssertionError("no photo on the screen")


async def test_a_reboot_on_the_photos_comes_straight_back_to_the_photos(tmp_path, monkeypatch):
    """The office 7-inch, 2026-12-23: while its link was down the photo loop found "no photo page" and put the
    screen on its pages, so after the reboot it sat on home, then the clock, for the whole idle wait (two minutes)
    before a photo. Down, the page stays; the hello puts the photos back at once. A dark room still keeps the
    backlight off: that is the firmware's light sensor, behind whatever page is up."""
    import homespeak.screens.engine as engine_mod
    monkeypatch.setattr(engine_mod, "PHOTO_CHECK_S", 0.01)
    eng, link, _src = await photo_screen(tmp_path, after=0)
    stop = asyncio.Event()
    acker = asyncio.create_task(ack_frames(eng, link, stop))
    await _on_the_photos(eng, link)
    eng.p2_detach("voice_dev")                              # rebooting: no link
    task = eng._photo_tasks["voice_dev"]
    for _ in range(200):
        if task.done():
            break
        await asyncio.sleep(0.01)
    assert task.done()
    assert eng.live["voice_dev"]["page"] == PHOTO_PAGE      # not sent to its pages while it is away
    await eng.reload()                                      # a config save meanwhile leaves it too
    assert eng.live["voice_dev"]["page"] == PHOTO_PAGE
    back = Link()
    eng.p2_attach("voice_dev", back.send)
    await eng.p2_message("voice_dev", hello_caps("touch+photo"))
    assert eng.live["voice_dev"]["page"] == PHOTO_PAGE
    assert p2.FRAME in back.kinds()                         # the photo again, not the idle wait
    assert not eng._photo_tasks["voice_dev"].done()         # and the minute rotation runs on
    stop.set()
    await acker
    await stop_engine(eng)


async def test_a_rebooted_screen_gets_a_new_photo_not_one_from_its_card_before_its_key(tmp_path):
    """The card's photos are sealed under a key the screen holds in RAM only, sent after the page: a card photo
    sent ahead of it can't be opened, so the hello sends a new photo over Wi-Fi straight away instead."""
    from homespeak.screens.cache_sync import CardRef
    eng, link, _src = await photo_screen(tmp_path, after=0)
    stop = asyncio.Event()
    first = asyncio.create_task(ack_frames(eng, link, stop))
    await _on_the_photos(eng, link)
    eng._stop_photos("voice_dev")
    eng.live["voice_dev"]["page"] = PHOTO_PAGE
    eng._photo_shown["voice_dev"] = (eng._photo_shown.get("voice_dev", ((), b""))[0], CardRef(b"\x01" * 16))
    eng.p2_detach("voice_dev")
    back = Link()
    eng.p2_attach("voice_dev", back.send)
    acker = asyncio.create_task(ack_frames(eng, back, stop))
    await eng.p2_message("voice_dev", hello_caps("touch+photo"))
    assert eng.live["voice_dev"]["page"] == PHOTO_PAGE
    await wait_for_frames(back, 1)
    assert p2.FRAME_FROM_CACHE not in back.kinds()
    stop.set()
    await acker
    await first
    await stop_engine(eng)


async def test_a_forced_redraw_without_a_reconnect_still_sends_the_card_photo(tmp_path):
    from homespeak.screens.cache_sync import CardRef
    eng, link, _src = await photo_screen(tmp_path, after=0)
    stop = asyncio.Event()
    acker = asyncio.create_task(ack_frames(eng, link, stop))
    await _on_the_photos(eng, link)
    eng._photo_shown["voice_dev"] = (eng._photo_shown["voice_dev"][0], CardRef(b"\x02" * 16))
    link.out.clear()
    await eng.show("voice_dev", PHOTO_PAGE, force=True)
    assert p2.FRAME_FROM_CACHE in link.kinds()
    stop.set()
    await acker
    await stop_engine(eng)


def frames_sent(link):
    """Each photo frame sent, whole, in order."""
    out, parts = [], {}
    for m in link.msgs():
        if m[0] == p2.FRAME:
            parts.setdefault(m[1], []).append(m[4])
            if m[2] == m[3] - 1:
                out.append(b"".join(parts.pop(m[1])))
    return out


async def wait_for_frames(link, n):
    for _ in range(300):
        if len(frames_sent(link)) >= n:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{len(frames_sent(link))} frames, wanted {n}")


async def test_a_swipe_shows_the_next_or_the_previous_photo_and_restarts_the_minute(tmp_path):
    """Swipe left: the next photo now; swipe right: the one before, from the history; at its start, nothing.
    Each photo a swipe shows gets its full minute, and a swipe never leaves the page (2026-12-20)."""
    eng, link, src = await photo_screen(tmp_path, after=0)
    stop = asyncio.Event()
    acker = asyncio.create_task(ack_frames(eng, link, stop))
    scr = eng.p2links["voice_dev"].screen
    swipe = lambda way: eng.p2_message("voice_dev", p2.cbor([p2.TAP, scr.page_id, "screensaver", "swipe", way]))

    def up():
        """The photo the history says is up. By id: the fake source draws only six different pictures."""
        hist = eng._photo_hist["voice_dev"]
        return tuple(p.id for p in hist[eng._photo_pos["voice_dev"]].photos)
    await eng.show("voice_dev", "screensaver")
    await wait_for_frames(link, 1)
    first, first_id = frames_sent(link)[0], up()
    await swipe("next")
    await wait_for_frames(link, 2)                        # at once, not a minute later
    second, second_id = frames_sent(link)[1], up()
    assert second_id != first_id and eng.live["voice_dev"]["page"] == PHOTO_PAGE
    await swipe("prev")
    await wait_for_frames(link, 3)
    assert frames_sent(link)[2] == first and up() == first_id   # the same photo again, from the history
    fetched = src.images
    await swipe("prev")                                   # nothing before the first
    await asyncio.sleep(0.2)
    assert len(frames_sent(link)) == 3
    await swipe("next")
    await wait_for_frames(link, 4)
    assert frames_sent(link)[3] == second and up() == second_id and src.images == fetched   # no new fetch
    await swipe("next")
    await wait_for_frames(link, 5)
    assert up() not in (first_id, second_id) and len(eng._photo_hist["voice_dev"]) == 3   # then a new one
    task = eng._photo_tasks["voice_dev"]
    await asyncio.sleep(0.2)
    assert len(frames_sent(link)) == 5 and not task.done()   # waiting its full minute
    assert eng.live["voice_dev"]["page"] == PHOTO_PAGE
    await swipe("bogus")
    await eng.p2_message("voice_dev", p2.cbor([p2.TAP, scr.page_id, "screensaver", "bExit", "1"]))
    assert eng.live["voice_dev"]["page"] == "home"        # a tap still leaves
    await swipe("next")                                   # off the photo page: nothing
    await asyncio.sleep(0.1)
    assert len(frames_sent(link)) == 5
    stop.set()
    await acker
    await stop_engine(eng)


async def test_a_new_album_choice_empties_the_swipe_history(tmp_path):
    """Photos from albums no longer chosen never come back by a swipe back or the history walk."""
    eng, link, src = await photo_screen(tmp_path, after=0)
    eng._photo_hist["voice_dev"], eng._photo_pos["voice_dev"] = ["old-1", "old-2"], 1
    eng._photo_hist_gen["voice_dev"] = eng.photos.generation
    assert await eng._next_shot("voice_dev", eng.docs["voice_dev"], -1) == "old-1"
    eng.photos._gen += 1                                  # as Photos.load does for a new album choice
    assert await eng._next_shot("voice_dev", eng.docs["voice_dev"], -1) is None
    shot = await eng._next_shot("voice_dev", eng.docs["voice_dev"], 1)
    assert shot is not None and eng._photo_hist["voice_dev"] == [shot]
    await stop_engine(eng)


def test_the_history_keeps_the_last_twenty():
    from homespeak.screens.engine import PHOTO_HISTORY, ScreenEngine
    eng = ScreenEngine.__new__(ScreenEngine)
    eng._photo_hist, eng._photo_pos = {}, {}
    for i in range(PHOTO_HISTORY + 5):
        eng._remember_shot("s", i)
    assert eng._photo_hist["s"] == list(range(5, PHOTO_HISTORY + 5)) and eng._photo_pos["s"] == PHOTO_HISTORY - 1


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
    assert body == {"source": "immich", "url": "https://photos.example.lan", "albums": ["a1"], "key": "store",
                    "season_days": 21}
    assert KEY not in yaml.safe_dump(body) and KEY not in (c.cfg / "photos.yaml").read_text()
    stored = yaml.safe_load((c.data_dir / "secrets.yaml").read_text())
    assert stored["IMMICH_API_KEY"] == KEY and stored["IMMICH_KEY_URL"] == "https://photos.example.lan"
    # a new server without a key: the stored key goes, and so do the albums of the old one
    r = await c.put("/api/photos", json={"url": "https://elsewhere.example.lan"}, headers=headers)
    assert r.status == 200
    body = await (await c.get("/api/photos", headers=headers)).json()
    assert body["key"] == "missing" and body["albums"] == []
    assert "IMMICH_KEY_URL" not in yaml.safe_load((c.data_dir / "secrets.yaml").read_text())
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


async def test_a_token_chooses_albums_but_never_the_server_or_the_key(device_api):
    c = device_api
    headers = await _signin(c)
    r = await c.put("/api/photos", json={"url": "https://photos.example.lan", "key": KEY, "albums": ["a1"]},
                    headers=headers)
    assert r.status == 200
    tok = {"Authorization": f"Bearer {c.screens_token}"}
    for body in ({"key": "another"}, {"url": "https://elsewhere.example.lan"},
                 {"url": "https://elsewhere.example.lan", "key": "another"}):
        r = await c.put("/api/photos", json=body, headers=tok)
        assert r.status == 403, body
        r = await c.post("/api/photos/albums", json=body, headers=tok)
        assert r.status == 403, body
    r = await c.put("/api/photos", json={"albums": ["a2"], "season_days": 42}, headers=tok)
    assert r.status == 200
    body = await (await c.get("/api/photos", headers=headers)).json()
    assert body["albums"] == ["a2"] and body["key"] == "store" and body["season_days"] == 42
    r = await c.put("/api/photos", json={"season_days": 500}, headers=tok)
    assert r.status == 422
    # a photos.yaml put back by hand (or by undo) pointing elsewhere does not get the key
    (c.cfg / "photos.yaml").write_text(pconfig.dump({"immich": {"url": "https://elsewhere.example.lan"},
                                                     "albums": ["a2"]}))
    body = await (await c.get("/api/photos", headers=headers)).json()
    assert body["key"] == "other server"
    r = await c.post("/api/photos/albums", json={}, headers=headers)
    assert r.status == 422 and "key" in (await r.json())["error"]


async def test_a_whole_api_token_sets_the_server_and_the_key(device_api):
    """D137: the whole API does what the page does; the key is still bound to the server it was typed for."""
    c = device_api
    headers = await _signin(c)
    r = await c.put("/api/photos", json={"url": "https://photos.example.lan", "key": KEY, "albums": ["a1"]},
                    headers=headers)
    assert r.status == 200
    full = {"Authorization": f"Bearer {c.full_token}"}
    r = await c.put("/api/photos", json={"url": "https://elsewhere.example.lan"}, headers=full)
    assert r.status == 200
    body = await (await c.get("/api/photos", headers=headers)).json()
    assert body["url"] == "https://elsewhere.example.lan" and body["key"] != "store"      # a new server drops the key
    r = await c.put("/api/photos", json={"url": "https://elsewhere.example.lan", "key": "another"}, headers=full)
    assert r.status == 200
    assert (await (await c.get("/api/photos", headers=headers)).json())["key"] == "store"


async def test_an_unsaved_address_answers_one_plain_error(device_api, unused_tcp_port):
    c = device_api
    headers = await _signin(c)
    r = await c.post("/api/photos/albums", json={"url": f"http://127.0.0.1:{unused_tcp_port}", "key": "k"},
                     headers=headers)
    assert r.status == 422 and (await r.json())["error"] == "no Immich answered at that address"


async def test_immich_redirects_are_not_followed(aiohttp_server):
    from aiohttp import web as aw
    seen = []

    async def moved(req):
        seen.append(req.path)
        raise aw.HTTPFound("/elsewhere")

    app = aw.Application()
    app.router.add_get("/api/albums", moved)
    app.router.add_get("/elsewhere", moved)
    server = await aiohttp_server(app)
    src = ImmichSource(str(server.make_url("")), KEY)
    with pytest.raises(PhotoError) as e:
        await src.albums()
    await src.close()
    assert "302" in str(e.value) and seen == ["/api/albums"]


# ---------------------------------------------------------------- two portraits side by side
def test_which_photos_pair_on_which_screen():
    assert pairs_well("sunton-4.3", 1080, 1440) and pairs_well("waveshare-7b", 3024, 4032)
    assert not pairs_well("sunton-4.3", 1440, 1080) and not pairs_well("sunton-4.3", 1000, 1050)  # square-ish
    assert not pairs_well("sunton-4.3", 0, 0)                                                   # size unknown


@pytest.mark.parametrize("board", sorted(BOARD_SIZE))
def test_a_pair_is_one_frame_within_budget_with_both_halves_filled(board):
    from PIL import Image
    jpeg = encode_pair(drawn_jpeg(1, 1080, 1440, detail=True), drawn_jpeg(2, 1536, 2048, detail=True), board)
    assert jpeg is not None and len(jpeg) <= budget(board) and _size(jpeg) == BOARD_SIZE[board]
    assert not _is_progressive_jpeg(jpeg)
    with Image.open(io.BytesIO(jpeg)) as img:
        w, h = img.size
        rgb = img.convert("RGB")
        mid = rgb.getpixel((w // 2, h // 3))          # the gap is black
        left, right = rgb.getpixel((w // 4, h // 3)), rgb.getpixel((3 * w // 4, h // 3))
    assert sum(mid) < 60 and sum(left) > 60 and sum(right) > 60


def test_the_caption_of_a_pair():
    now = datetime(2026, 12, 18)
    a = Photo("a", datetime(2019, 6, 1), "Testville, Nowhere")
    b = Photo("b", datetime(2021, 5, 2), "Elsewhere, Nowhere")
    assert caption([a], now) == ("Jun 1 2019", "Testville, Nowhere")
    assert caption([a, b], now) == ("Jun 1 2019 · May 2 2021", "")                    # a place only when shared
    assert caption([a, replace(b, place=a.place, taken=datetime(2019, 6, 1, 18))], now) == ("Jun 1 2019", a.place)
    assert caption([replace(a, taken=None), b], now) == ("May 2 2021", "")


async def test_the_card_gets_its_own_frames(tmp_path):
    from homespeak.photos import frames
    ph, _src = _photos(tmp_path, source=FakeSource(n=4, portrait_every=0))
    card = await ph.next("sunton-4.3", card=True)
    assert card is not None and len(card.jpeg) <= frames.CARD_MAX_BYTES
    live = await ph.frame(card.photos[0], "sunton-4.3")
    assert live is not None and live != card.jpeg     # cached apart: a live frame never stands in for a card one
    assert await ph.frame(card.photos[0], "sunton-4.3", card=True) == card.jpeg


async def test_portraits_go_two_to_a_frame_and_landscapes_alone(tmp_path):
    src = FakeSource(n=8, portrait_every=2)        # p0, p2, p4, p6 portrait
    ph, _ = _photos(tmp_path, source=src)
    shots = [await ph.next("sunton-4.3") for _ in range(6)]
    pairs = [s for s in shots if s is not None and len(s.photos) == 2]
    singles = [s for s in shots if s is not None and len(s.photos) == 1]
    assert len(pairs) == 2 and all(all(p.height > p.width for p in s.photos) for s in pairs)
    assert len(singles) == 4 and all(s.photo.width > s.photo.height for s in singles)
    assert all(len(s.jpeg) <= budget("sunton-4.3") for s in pairs) and ph.stats["pairs"] == 2


async def test_a_lone_portrait_still_shows(tmp_path):
    ph, _ = _photos(tmp_path, source=FakeSource(n=4, portrait_every=4))   # only p0 is portrait
    shots = [await ph.next("sunton-4.3") for _ in range(4)]
    assert sorted(s.photo.id for s in shots) == ["p0", "p1", "p2", "p3"] and all(len(s.photos) == 1 for s in shots)


# ---------------------------------------------------------------- the same time of year
def test_the_season_window_goes_back_whole_years_across_new_year():
    assert season_window(date(2026, 12, 18), 21, 1) == ("2025-11-27T00:00:00.000Z", "2026-01-09T00:00:00.000Z")
    assert season_window(date(2028, 2, 29), 0, 2) == ("2026-02-28T00:00:00.000Z", "2026-03-01T00:00:00.000Z")


def test_season_days_is_a_setting_with_a_default():
    assert pconfig.validate({})["season_days"] == 21
    assert pconfig.validate({"season_days": 0})["season_days"] == 0
    for bad in (-1, 121, "3", True, 2.5):
        with pytest.raises(PhotoError):
            pconfig.validate({"season_days": bad})


def _dated(n, today, near):
    """n photos: the first `near` taken around today's date in earlier years, the rest half a year away."""
    out = []
    for i in range(n):
        when = datetime(today.year - 1 - i % 5, today.month, today.day) if i < near else \
            datetime(today.year - 1 - i % 5, (today.month + 5) % 12 + 1, 10)
        out.append(Photo(f"p{i}", when, "", 1440, 1080))
    return out


async def test_photos_from_this_time_of_year_come_first(tmp_path):
    today = date(2026, 12, 18)
    src = FakeSource(n=0)
    src.photos = _dated(80, today, near=8)
    ph, _ = _photos(tmp_path, source=src)
    first = [(await ph.next("sunton-4.3", today)).photo for _ in range(8)]
    # all 8 of the season come in the first batch of 50 with the random rest; drawn in order of the shuffle,
    # they are far more than their 8 in 80 (10%) share of the first photos
    batch = [p.id for p in first] + [p.id for p in ph._queue]
    assert {f"p{i}" for i in range(8)} <= set(batch) and ph.stats["season"] == 8
    assert ph.status()["in_season"] == 8 and ph.status()["season_days"] == 21


async def test_without_enough_from_the_season_the_rest_of_the_album_fills_in(tmp_path):
    today = date(2026, 12, 18)
    src = FakeSource(n=0)
    src.photos = _dated(20, today, near=0)
    ph, _ = _photos(tmp_path, source=src)
    seen = {(await ph.next("sunton-4.3", today)).photo.id for _ in range(20)}
    assert len(seen) == 20 and ph.stats["season"] == 0


async def test_season_off_and_a_failing_season_query_fall_back(tmp_path):
    today = date(2026, 12, 18)
    src = FakeSource(n=0)
    src.photos = _dated(20, today, near=5)
    ph, _ = _photos(tmp_path, source=src)
    (tmp_path / "config" / "photos.yaml").write_text(pconfig.dump(
        {"immich": {"url": "https://photos.example.lan"}, "albums": ["album-1"], "season_days": 0}))
    ph.load()
    assert await ph.next("sunton-4.3", today) is not None and ph.stats["season"] == 0

    async def broken(*a):
        raise PhotoError("search failed")
    (tmp_path / "two").mkdir()
    ph2, _ = _photos(tmp_path / "two", source=src)
    src.seasonal = broken
    assert await ph2.next("sunton-4.3", today) is not None and ph2.stats["season"] == 0


async def test_the_end_of_the_hours_puts_the_clock_back_before_the_next_photo(tmp_path, monkeypatch):
    import homespeak.screens.engine as engine_mod
    monkeypatch.setattr(engine_mod, "PHOTO_CHECK_S", 0.02)
    eng, link, _src = await photo_screen(tmp_path, after=0, every=600)
    stop = asyncio.Event()
    acker = asyncio.create_task(ack_frames(eng, link, stop))
    await eng.show("voice_dev", "screensaver")
    for _ in range(200):
        if eng.live["voice_dev"]["page"] == PHOTO_PAGE:
            break
        await asyncio.sleep(0.01)
    assert eng.live["voice_dev"]["page"] == PHOTO_PAGE
    night = datetime(2026, 12, 14, 23, 30, tzinfo=timezone.utc)
    eng.now = lambda: night                                     # 10 minutes to the next photo, but the hours end
    for _ in range(200):
        if eng.live["voice_dev"]["page"] == "screensaver":
            break
        await asyncio.sleep(0.01)
    assert eng.live["voice_dev"]["page"] == "screensaver"
    stop.set()
    await acker
    await stop_engine(eng)


async def test_a_photo_the_screen_never_acks_keeps_the_last_caption(tmp_path, monkeypatch):
    import homespeak.screens.engine as engine_mod
    monkeypatch.setattr(engine_mod, "PHOTO_ACK_TIMEOUT_S", 0.05)
    eng, link, _src = await photo_screen(tmp_path, after=0)
    stop = asyncio.Event()
    acker = asyncio.create_task(ack_frames(eng, link, stop))
    await eng.show("voice_dev", "screensaver")
    for _ in range(200):
        if eng.live["voice_dev"]["page"] == PHOTO_PAGE and eng._photo_shown.get("voice_dev"):
            break
        await asyncio.sleep(0.01)
    stop.set()
    await acker                                                  # the screen stops acking
    before = eng._photo_shown["voice_dev"]
    shot = await eng.photos.next("sunton-4.3")
    await eng._photo_send("voice_dev", eng.docs["voice_dev"], shot)
    assert eng._photo_shown["voice_dev"] is before
    await stop_engine(eng)


async def test_a_frame_made_while_the_albums_change_is_dropped(tmp_path):
    src = FakeSource(n=4, portrait_every=0)
    ph, _ = _photos(tmp_path, source=src)
    real = src.image

    async def image_then_change(photo):
        data = await real(photo)
        (tmp_path / "config" / "photos.yaml").write_text(pconfig.dump(
            {"immich": {"url": "https://photos.example.lan"}, "albums": ["album-2"]}))
        ph.load()                                     # the owner picks other albums mid-frame
        return data

    src.image = image_then_change
    assert await ph.next("sunton-4.3") is None
    assert ph.cache.stats()["frames"] == 0 and ph._queue == []


async def test_a_hello_onto_the_clock_starts_the_photos_at_once(tmp_path):
    """After a restart of the screens process the engine doesn't know the screen was on the photos: the hello puts
    it on the clock (its startup page), and then a photo straight away, not after the idle wait (2026-12-23, the
    office 7-inch: 91 s)."""
    eng, link, _src = await photo_screen(tmp_path, after=120)
    stop = asyncio.Event()
    acker = asyncio.create_task(ack_frames(eng, link, stop))
    await wait_for_frames(link, 1)
    assert eng.live["voice_dev"]["page"] == PHOTO_PAGE
    stop.set()
    await acker
    await stop_engine(eng)


async def test_a_hello_onto_the_clock_outside_the_hours_stays_on_the_clock(tmp_path):
    night = datetime(2026, 12, 14, 23, 30, tzinfo=timezone.utc)
    eng, link, src = await photo_screen(tmp_path, now=night, after=120)
    await asyncio.sleep(0.1)
    assert eng.live["voice_dev"]["page"] == "screensaver" and src.images == 0
    assert not any(m[0] == p2.FRAME for m in link.msgs())
    await stop_engine(eng)
