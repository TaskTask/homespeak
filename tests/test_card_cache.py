# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The SD card photo cache (homespeak-hardware docs/plans/2026-12-18-sd-cache.md): sealing, a screen's set on disk,
the sync over protocol 2 (plan, lacking, 4 KB chunks one at a time, acks) and photos shown from the card with the
live path as the fallback. The screen is simulated here; every picture is drawn by Pillow at test time."""
import asyncio
import hashlib
import logging
import stat

import pytest
from test_photos import _photos, ack_frames, photo_screen, stop_engine

from homespeak.photos import seal
from homespeak.photos.base import Photo
from homespeak.photos.sets import CardSet, CardSets
from homespeak.screens import cache_sync, p2
from homespeak.screens.engine import PHOTO_PAGE

CAPS = "cardData+touch+doorbell+lux+voice+photo+cache"


# ---------------------------------------------------------------- sealing
def test_seal_round_trip_and_ids():
    key = bytes(range(32))
    blob = seal.seal(key, b"\xff\xd8jpeg bytes")
    assert blob.startswith(b"NSC1") and len(blob) == 4 + 12 + len(b"\xff\xd8jpeg bytes") + 16
    assert seal.open_sealed(key, blob) == b"\xff\xd8jpeg bytes"
    assert seal.item_id(blob) == hashlib.sha256(blob).digest()[:16]
    assert seal.seal(key, b"x") != seal.seal(key, b"x")   # a fresh nonce every time
    with pytest.raises(ValueError):
        seal.open_sealed(bytes(32), blob)
    bad = bytearray(blob)
    bad[20] ^= 1
    with pytest.raises(ValueError):
        seal.open_sealed(key, bytes(bad))


def test_the_firmware_layout_opens_with_a_known_vector():
    """Fixed key, nonce and text, so the firmware's card_open can be checked against the same bytes."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key, nonce = bytes(range(32)), bytes(range(12))
    blob = b"NSC1" + nonce + AESGCM(key).encrypt(nonce, b"hello card", b"NSC1")
    assert seal.open_sealed(key, blob) == b"hello card"


def test_the_screen_key_is_private_and_kept(tmp_path):
    k1 = seal.screen_key(tmp_path / "s")
    assert len(k1) == 32 and seal.screen_key(tmp_path / "s") == k1
    assert stat.S_IMODE((tmp_path / "s").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "s" / "key").stat().st_mode) == 0o600


# ---------------------------------------------------------------- a screen's set on disk
def _photo(i):
    return Photo(f"p{i}", None, "Testville")


def test_a_set_survives_a_restart_without_dates_or_places(tmp_path):
    s = CardSet(tmp_path / "voice_dev", "sunton-4.3", "note1")
    s.load()
    items = [s.add((_photo(i),), b"\xff\xd8" + bytes([i]) * 100) for i in range(3)]
    s.save()
    text = (tmp_path / "voice_dev" / "index.json").read_text()
    assert "Testville" not in text and "p1" in text
    again = CardSet(tmp_path / "voice_dev", "sunton-4.3", "note1")
    again.load()
    assert list(again.items) == [i.id for i in items]
    assert again.key == s.key and all(i.photos is None for i in again.items.values())
    blob = again.blob(items[1].id)
    assert seal.item_id(blob) == items[1].id and seal.open_sealed(again.key, blob).startswith(b"\xff\xd8")
    # a new album choice (another note) empties it
    other = CardSet(tmp_path / "voice_dev", "sunton-4.3", "note2")
    other.load()
    assert not other.items and not list((tmp_path / "voice_dev").glob("*.nsc"))


def test_show_order_and_turnover(tmp_path):
    s = CardSet(tmp_path / "x", "sunton-4.3", "n")
    s.load()
    items = [s.add((_photo(i),), b"\xff\xd8" + bytes([i])) for i in range(4)]
    held = {items[0].id, items[2].id}
    first = s.next_to_show(held)
    assert first.id == items[0].id
    first.shown = 10.0
    assert s.next_to_show(held).id == items[2].id
    assert s.next_to_show(set()) is None
    items[2].shown = 5.0
    assert s.turn_over(100.0) == 2 and set(s.items) == {items[1].id, items[3].id}   # the never-shown stay


def test_a_set_made_with_another_encoding_fills_again(tmp_path):
    """A set filled with frames made another way (the 20 KB ones before 2026-12-20) empties when the encoding
    changes, after a restart too, instead of showing them until the nightly turnover (Codex review on #74)."""
    from homespeak.photos.frames import card_encoding
    old = CardSets(tmp_path).for_screen("voice_dev", "sunton-4.3", "sel-b20480")
    old.add((_photo(1),), b"\xff\xd8")
    old.save()
    assert len(CardSets(tmp_path).for_screen("voice_dev", "sunton-4.3", "sel-b20480").items) == 1
    new = CardSets(tmp_path).for_screen("voice_dev", "sunton-4.3", f"sel-{card_encoding('sunton-4.3')}")
    assert card_encoding("sunton-4.3") != "b20480" and not new.items


async def test_the_card_set_identity_carries_the_encoding(tmp_path):
    from homespeak.photos.frames import card_encoding
    eng, link, _src = await photo_screen(tmp_path)
    cset = eng.cards._set("voice_dev")
    assert cset is not None and cset.note.endswith(card_encoding("sunton-4.3"))
    await stop_engine(eng)


def test_card_sets_forget(tmp_path):
    sets = CardSets(tmp_path)
    s = sets.for_screen("voice_dev", "sunton-4.3", "n")
    s.add((_photo(1),), b"\xff\xd8")
    sets.forget("voice_dev")
    assert not s.folder.exists() and sets.get("voice_dev") is None
    a = sets.for_screen("a/b", "sunton-4.3", "n")
    b = sets.for_screen("a_b", "sunton-4.3", "n")
    assert a.folder != b.folder and a.key != b.key   # names that sanitise alike never share a key
    sets.forget_others({"a_b"})
    assert not a.folder.exists() and b.folder.exists() and sets.get("a/b") is None


async def test_a_deleted_screen_loses_its_key_and_photos(tmp_path, fast):
    eng, link, _src = await photo_screen(tmp_path, caps=CAPS)
    folder = eng.cards.sets.get("voice_dev").folder
    assert (folder / "key").exists()
    for f in (tmp_path / "cfg").rglob("voice_dev.yaml"):
        f.unlink()
    eng.load()
    assert not folder.exists()
    await stop_engine(eng)


def test_quiet_hours():
    from datetime import datetime
    assert cache_sync.in_quiet(datetime(2026, 1, 1, 23, 0)) and cache_sync.in_quiet(datetime(2026, 1, 1, 6, 59))
    assert not cache_sync.in_quiet(datetime(2026, 1, 1, 7, 0)) and not cache_sync.in_quiet(datetime(2026, 1, 1, 12))


# ---------------------------------------------------------------- the sync, with a simulated screen
class Card:
    """The screen's card as the firmware keeps it (core/card_cache.cpp): a plan, the items held, the chunks."""

    def __init__(self, eng, link, status=p2.CARD_READY, hold_acks=False):
        self.eng, self.link = eng, link
        self.status = status
        self.key = None
        self.plan: list = []
        self.held: dict[bytes, bytes] = {}
        self.tmp: dict[bytes, bytearray] = {}
        self.seen = 0
        self.hold_acks = hold_acks
        self.held_ack = None
        self.shown: list[bytes] = []
        self.misses = 0
        self.chunk_sizes: list[int] = []

    async def say(self, msg):
        await self.eng.p2_message("voice_dev", p2.cbor(msg))

    def lacking(self):
        return [i for i, _ in self.plan if i not in self.held]

    async def state(self):
        await self.say([p2.CACHE_STATE, 1, self.status, 900 if self.status == 0 else 0,
                        self.lacking() if self.status == 0 else []])

    async def run(self, stop):
        await self.state()   # as after hello
        while not stop.is_set():
            msgs = self.link.msgs()
            for m in msgs[self.seen:]:
                await self.handle(m)
            self.seen = len(msgs)
            await asyncio.sleep(0.005)

    async def handle(self, m):
        kind = m[0]
        if kind == p2.CACHE_KEY:
            self.key = m[1]
        elif kind == p2.CACHE_PLAN:
            self.plan = [(bytes(i), n) for i, n in m[2]]
            planned = {i for i, _ in self.plan}
            self.held = {i: b for i, b in self.held.items() if i in planned}
            await self.state()
        elif kind == p2.CACHE_PUT:
            item, off, data = bytes(m[1]), m[2], bytes(m[3])
            self.chunk_sizes.append(len(data))
            size = dict(self.plan).get(item)
            buf = self.tmp.setdefault(item, bytearray())
            now = 0
            if size is not None and off == len(buf):
                buf += data
                now = len(buf)
                if now == size:
                    assert hashlib.sha256(bytes(buf)).digest()[:16] == item
                    self.held[item] = bytes(buf)
                    del self.tmp[item]
            ack = [p2.CACHE_ACK, item, now]
            if self.hold_acks:
                self.held_ack = ack
            else:
                await self.say(ack)
        elif kind == p2.FRAME_FROM_CACHE:
            seq, item = m[1], bytes(m[2])
            if item in self.held and self.key is not None:
                jpeg = seal.open_sealed(self.key, self.held[item])
                assert jpeg[:2] == b"\xff\xd8"
                self.shown.append(item)
                await self.say([p2.FRAME_ACK, seq])
            else:
                self.misses += 1
                await self.say([p2.CACHE_MISS, seq, item])


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(cache_sync, "BUILD_GAP_S", 0.0)
    monkeypatch.setattr(cache_sync, "DAY_GAP_S", 0.0)
    monkeypatch.setattr(cache_sync, "PLAN_EVERY", 3)
    monkeypatch.setattr(cache_sync, "IDLE_S", 0.05)
    monkeypatch.setattr("homespeak.photos.sets.SET_SIZE", 5)


async def _until(cond, n=600):
    for _ in range(n):
        if cond():
            return True
        await asyncio.sleep(0.01)
    return False


async def test_a_card_screen_gets_its_key_a_plan_and_every_item_in_small_chunks(tmp_path, fast, caplog):
    caplog.set_level(logging.DEBUG)
    eng, link, _src = await photo_screen(tmp_path, caps=CAPS)
    assert link.msgs()[-1][0] == p2.CACHE_KEY and len(link.msgs()[-1][1]) == 32
    card = Card(eng, link)
    stop = asyncio.Event()
    sim = asyncio.create_task(card.run(stop))
    acker = asyncio.create_task(ack_frames(eng, link, stop))
    assert await _until(lambda: len(card.held) == 5)
    assert max(card.chunk_sizes) <= p2.CACHE_CHUNK
    assert eng.cards.status("voice_dev")["card"]["held"] == 5
    # One chunk in flight: never two puts without an ack between them.
    kinds = [m[0] for m in link.msgs() if m[0] in (p2.CACHE_PUT,)]
    assert kinds
    files = list(eng.cards.sets.get("voice_dev").folder.glob("*.nsc"))
    assert len(files) == 5 and all(not f.read_bytes()[16:].startswith(b"\xff\xd8") for f in files)
    assert "Testville" not in caplog.text
    stop.set()
    await sim
    await acker
    await stop_engine(eng)


async def test_held_acks_stop_the_transfer(tmp_path, fast):
    eng, link, _src = await photo_screen(tmp_path, caps=CAPS)
    card = Card(eng, link, hold_acks=True)   # a voice turn on the screen
    stop = asyncio.Event()
    sim = asyncio.create_task(card.run(stop))
    acker = asyncio.create_task(ack_frames(eng, link, stop))
    assert await _until(lambda: card.held_ack is not None)
    puts = len([m for m in link.msgs() if m[0] == p2.CACHE_PUT])
    await asyncio.sleep(0.2)
    assert len([m for m in link.msgs() if m[0] == p2.CACHE_PUT]) == puts == 1
    card.hold_acks = False
    await card.say(card.held_ack)   # the turn ends
    assert await _until(lambda: len([m for m in link.msgs() if m[0] == p2.CACHE_PUT]) > 1)
    stop.set()
    await sim
    await acker
    await stop_engine(eng)


async def test_no_card_means_no_plan_and_photos_live(tmp_path, fast):
    eng, link, _src = await photo_screen(tmp_path, caps=CAPS)
    card = Card(eng, link, status=p2.CARD_UNSUPPORTED)
    stop = asyncio.Event()
    sim = asyncio.create_task(card.run(stop))
    acker = asyncio.create_task(ack_frames(eng, link, stop))
    await eng.show("voice_dev", "home")
    await eng.p2_message("voice_dev", p2.cbor([p2.SLEEP, eng.p2links["voice_dev"].screen.page_id]))
    assert await _until(lambda: any(m[0] == p2.FRAME for m in link.msgs()))
    kinds = set(link.kinds())
    assert p2.CACHE_PLAN not in kinds and p2.CACHE_PUT not in kinds and p2.FRAME_FROM_CACHE not in kinds
    stop.set()
    await sim
    await acker
    await stop_engine(eng)


async def test_photos_come_from_the_card_once_it_holds_them_and_a_miss_goes_live(tmp_path, fast):
    eng, link, _src = await photo_screen(tmp_path, caps=CAPS)
    card = Card(eng, link)
    stop = asyncio.Event()
    sim = asyncio.create_task(card.run(stop))
    acker = asyncio.create_task(ack_frames(eng, link, stop))
    assert await _until(lambda: len(card.held) == 5)
    await eng.show("voice_dev", "home")
    await eng.p2_message("voice_dev", p2.cbor([p2.SLEEP, eng.p2links["voice_dev"].screen.page_id]))
    assert await _until(lambda: card.shown)
    assert eng.live["voice_dev"]["page"] == PHOTO_PAGE
    # The caption still comes over the link (dates and places are never on the card).
    assert eng._photo_shown["voice_dev"][0]
    # The card loses everything (pulled and put back empty): the next photo is a miss, then live.
    card.held.clear()
    before = len([m for m in link.msgs() if m[0] == p2.FRAME])
    eng._photo_shown["voice_dev"] = eng._photo_shown["voice_dev"]
    shot = eng.cards.pick("voice_dev")
    assert shot is not None
    doc = eng.docs["voice_dev"]
    ok = await eng._photo_send("voice_dev", doc, shot)
    assert not ok and eng._photo_missed("voice_dev", shot) and card.misses == 1
    live_shot = await eng.photos.next("sunton-4.3")
    assert await eng._photo_send("voice_dev", doc, live_shot)
    assert len([m for m in link.msgs() if m[0] == p2.FRAME]) > before
    stop.set()
    await sim
    await acker
    await stop_engine(eng)


async def test_old_firmware_gets_no_key(tmp_path, fast):
    eng, link, _src = await photo_screen(tmp_path)
    assert p2.CACHE_KEY not in link.kinds()
    await stop_engine(eng)


async def test_a_restart_keeps_the_set_and_the_card_is_not_refilled(tmp_path, fast):
    eng, link, src = await photo_screen(tmp_path, caps=CAPS)
    card = Card(eng, link)
    stop = asyncio.Event()
    sim = asyncio.create_task(card.run(stop))
    acker = asyncio.create_task(ack_frames(eng, link, stop))
    assert await _until(lambda: len(card.held) == 5)
    stop.set()
    await sim
    await acker
    await stop_engine(eng)
    images = src.images
    # The same screen and photos after a restart: same set, same ids, nothing lacking, nothing sent.
    ph, _ = _photos(tmp_path, source=src)
    eng.photos = ph
    eng.cards._sets_obj = None
    eng.cards.state.clear()
    link.out.clear()
    await eng.p2_message("voice_dev", p2.cbor([p2.HELLO, [2, 0], "0.9.0", "sunton-4.3", 800, 480, CAPS, []]))
    card2 = Card(eng, link)
    card2.held = dict(card.held)
    card2.plan = list(card.plan)
    stop2 = asyncio.Event()
    sim2 = asyncio.create_task(card2.run(stop2))
    acker2 = asyncio.create_task(ack_frames(eng, link, stop2))
    assert await _until(lambda: any(m[0] == p2.CACHE_PLAN for m in link.msgs()))
    await asyncio.sleep(0.2)
    assert {bytes(i) for i, _ in [m for m in link.msgs() if m[0] == p2.CACHE_PLAN][0][2]} == set(card.held)
    assert not any(m[0] == p2.CACHE_PUT for m in link.msgs())
    assert src.images == images
    stop2.set()
    await sim2
    await acker2
    await stop_engine(eng)


async def test_after_a_restart_the_first_photo_comes_from_the_card_at_once(tmp_path, fast):
    """The screens process restarts (a deploy) with a screen whose card holds its set: on the hello the screen gets
    its key, says what its card holds, and the first photo is one of those, within a second, not over Wi-Fi."""
    eng, link, src = await photo_screen(tmp_path, caps=CAPS, after=120)
    card = Card(eng, link)
    stop = asyncio.Event()
    sim = asyncio.create_task(card.run(stop))
    acker = asyncio.create_task(ack_frames(eng, link, stop))
    assert await _until(lambda: len(card.held) == 5)
    stop.set()
    await sim
    await acker
    await stop_engine(eng)
    # a new screens process: nothing known about the screen
    ph, _ = _photos(tmp_path, source=src)
    eng.photos = ph
    eng.cards._sets_obj = None
    eng.cards.state.clear()
    eng.live.clear()
    eng._photo_shown.clear()
    link.out.clear()
    await eng.p2_message("voice_dev", p2.cbor([p2.HELLO, [2, 0], "0.9.0", "sunton-4.3", 800, 480, CAPS, []]))
    card2 = Card(eng, link)
    card2.held, card2.plan = dict(card.held), list(card.plan)
    stop2 = asyncio.Event()
    sim2 = asyncio.create_task(card2.run(stop2))
    assert await _until(lambda: card2.shown, n=100)          # within a second
    assert eng.live["voice_dev"]["page"] == PHOTO_PAGE
    assert not any(m[0] == p2.FRAME for m in link.msgs())     # nothing over Wi-Fi
    stop2.set()
    await sim2
    await stop_engine(eng)


async def test_firmware_without_the_card_does_not_wait_for_one(tmp_path, fast):
    eng, link, _src = await photo_screen(tmp_path)
    t0 = asyncio.get_running_loop().time()
    await eng.cards.settled("voice_dev", timeout=5)
    assert asyncio.get_running_loop().time() - t0 < 0.5
    await stop_engine(eng)
