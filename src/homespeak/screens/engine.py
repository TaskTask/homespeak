# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The screen engine: one protocol driver per screen, Home Assistant state, MQTT when it is configured.

A screen with `enabled: false` is never published to, so importing a live panel cannot take it over. MQTT is
used only when MQTT_HOST is set and SCREENS_MQTT or HA_MQTT is on (D124); this process does not invent a broker
login. Home Assistant is used only with HA_SCREENS_TOKEN (for now the voice user's token, D33; its own user `homespeak-screens` later).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any, Awaitable, Callable

from . import p2
from . import protocol as wire
from . import templates as tpl
from .greeting import GREETING_S, Greeter
from .model import ScreenError, load_dir, local_now, page_group
from .render import (PICTURE_PAGE, Frame, driver_for, in_quiet_hours, light_detail, page_by_id, picture_frame,
                     render, shutter_detail, startup_page, wake_page)

log = logging.getLogger("homespeak.screens")

SERIES_TTL_S = 300          # sparklines and trends: fetched from the recorder when first shown, then every 5 minutes
SERIES_RETRY_S = 60         # a fetch that failed is tried again after a minute

CREDENTIALS = (
    "Screens read Home Assistant with HA_URL and HA_SCREENS_TOKEN (the voice user's token is fine for now, D33). "
    "Protocol 1.0 also needs MQTT (MQTT_HOST, MQTT_PORT, MQTT_USERNAME, MQTT_PASSWORD), with its own login, and "
    "SCREENS_MQTT=on; a screen on protocol 2 needs none. HA_MQTT=on publishes the devices to Home Assistant by "
    "MQTT discovery on the same login."
)


class MemoryBus:
    """An MQTT stand-in for tests. `publish` records; nothing leaves the process."""

    def __init__(self) -> None:
        self.out: list[tuple[str, bytes | str]] = []

    async def publish(self, topic: str, payload: bytes | str, retain: bool = False) -> bool:
        self.out.append((topic, payload))
        return True


class NullBus:
    """Drops publishes. Used until MQTT_HOST is set, so a running process does not invent a broker."""

    async def publish(self, topic: str, payload: bytes | str, retain: bool = False) -> bool:
        return False


P2_WINDOW = 4          # state and delta messages a screen may hold unacked
P2_ACK_TIMEOUT_S = 10  # unacked that long: forget the window and send the whole page again
P2_FRAME_CHUNK = 8192
FRAME_INTERVAL_S = 1.0       # protocol 1.0: the next camera frame after its frameAck or this, whichever is first
P2_FRAME_ACK_TIMEOUT_S = 5.0  # protocol 2: the next frame only after its frameAck; a lost ack gives up after this
# Protocol 2 frames share the voice link, which is the screen's Wi-Fi: voice_dev (RSSI about -75) loses a quarter of
# its 1400-byte packets, so a 40 KB camera JPEG took about 20 s to get through. Re-encoded to this size, a frame is
# half the packets, and the screen's pings and voice wait half as long behind it.
P2_MAX_FRAME_BYTES = 20 * 1024
PICTURE_GRACE_S = 10  # a picture whose screen never said it closed (a lost tap or timeout) is taken down after this
# The photo screensaver (docs/screens.md, "The photo screensaver"): a page the engine builds itself, not one in the
# screen's file. Only on protocol 2 firmware that says `photo` in its hello caps; any other screen keeps the clock.
PHOTO_PAGE = "__photos"
PHOTO_ACK_TIMEOUT_S = 30.0  # the screen acks a photo once it is on the panel (after its transition, or a voice turn)
PHOTO_RETRY_S = 60.0        # nothing to show (outside the hours, no photo, the source down): look again after this
PHOTO_CHECK_S = 30.0        # between photos, how often the hours (and the rest of _photo_ok) are checked again
PHOTO_HISTORY = 20          # photos a swipe right can go back through, per screen, in memory only

_P2_POPUP = {"light": (p2.P_LIGHT, "popupLight"), "shutter": (p2.P_SHUTTER, "popupShutter")}


class P2Link:
    """One screen's protocol 2 link, through the voice process's relay. `active` once its `hello` came in and
    the screen's config asks for protocol 2; until then the screen is on 1.0 and this link sends nothing."""

    def __init__(self, send: Callable[[bytes], Awaitable[bool]], owner: Any = None):
        self.send_raw = send
        self.owner = owner
        self.active = False
        self.screen = p2.Screen()
        self.hello: list[Any] = []
        self.unacked: dict[int, float] = {}  # seq -> when sent
        self.dirty = False
        self.sent_bytes = 0
        self.since = time.monotonic()

    def window_full(self, now: float) -> bool:
        if self.unacked and now - min(self.unacked.values()) > P2_ACK_TIMEOUT_S:
            # Acks stopped: start over with a whole page, which the screen applies whatever it missed.
            self.unacked.clear()
            self.screen.shown = None
        return len(self.unacked) >= P2_WINDOW

    async def send(self, messages: list[bytes]) -> bool:
        ok = True
        for m in messages:
            if p2.kind_of(m) in (p2.STATE, p2.DELTA):
                self.unacked[p2.decode(m)[0][2]] = time.monotonic()
            if await self.send_raw(m) is False:
                ok = False
            else:
                self.sent_bytes += len(m)
        return ok

    def acked(self, seq: int) -> None:
        for s in [s for s in self.unacked if s <= seq]:
            del self.unacked[s]

    def has_cap(self, cap: str) -> bool:
        """The screen's hello caps (`photo+layout+...`) name `cap`."""
        return len(self.hello) >= 7 and cap in str(self.hello[6]).split("+")


class ScreenEngine:
    def __init__(self, root: Path, ha: Any | None = None, bus: Any | None = None,
                 now: Any | None = None, voice_mute: Any | None = None):
        self.root = Path(root)
        self.ha = ha
        self.bus = bus if bus is not None else MemoryBus()
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.voice_mute = voice_mute
        # Puts an event up through the voice engine (POST /events on its control API; service.Control sets it):
        # the doorbell's morning chip on a nightstand (#93). None: no chip.
        self.post_event: Callable[..., Awaitable[Any]] | None = None
        self.greeter = Greeter()          # "Good morning" when the room comes alive (#20)
        self._greet_tasks: set[asyncio.Task[Any]] = set()
        self._greeting: set[str] = set()          # screens with a greeting on its way
        # The doorbell rang: the voice engine's /doorbell, for the voice devices' LED rings (#95); its argument is
        # the quiet devices to skip (at night)
        self.voice_doorbell: Callable[[list[str]], Awaitable[Any]] | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self.house: dict[str, Any] = _house(self.root)
        self.docs: dict[str, dict[str, Any]] = {}
        self.live: dict[str, dict[str, Any]] = {}
        self.actions: list[dict[str, Any]] = []
        self._last: dict[str, list[str]] = {}
        self._camera_tasks: dict[str, asyncio.Task[Any]] = {}
        self._picture_tasks: dict[str, asyncio.Task[Any]] = {}
        self._picture_seq = 0
        self.p2links: dict[str, P2Link] = {}
        # recorder series for sparklines: (entity, window s, points) -> (fetched at, values); `_series_wanted` holds
        # the keys a render asked for that are missing or stale, fetched by `refresh_series`.
        self._series: dict[tuple[str, int, int], tuple[float, list[float | None]]] = {}
        self._series_wanted: set[tuple[str, int, int]] = set()
        self._series_task: asyncio.Task[Any] | None = None
        self.clock: Callable[[], float] = time.monotonic
        self.photos: Any = None             # photos.service.Photos, made in load() unless a test set one
        self._photo_tasks: dict[str, asyncio.Task[Any]] = {}
        self._photo_shown: dict[str, tuple[Any, Any]] = {}  # screen -> (photos, frame or CardRef) on it now, in memory only
        # The photos shown since the page opened (oldest first) and which one is up, for a swipe back; a swipe
        # waits in _photo_swipes (+1 next, -1 back) and wakes the loop, which alone sends frames.
        self._photo_hist: dict[str, list[Any]] = {}
        self._photo_pos: dict[str, int] = {}
        self._photo_swipes: dict[str, int] = {}
        self._photo_hist_gen: dict[str, int] = {}   # Photos.generation the history was made under
        self._photo_wake: dict[str, asyncio.Event] = {}
        self._rejoining: set[str] = set()   # screens whose hello is putting their page back (_p2_hello)
        self.cards: Any = None              # cache_sync.CardSync: SD card photo sets, made in load()

    def now(self) -> datetime:
        return self._now()

    def load(self) -> None:
        self.docs = load_dir(self.root)
        self.house = _house(self.root)
        if self.photos is None:
            from ..paths import data_dir
            from ..photos.service import Photos
            self.photos = Photos(self.root, data_dir())
        self.photos.load()
        if self.cards is None:
            from .cache_sync import CardSync
            self.cards = CardSync(self)
        # A screen deleted from the config: its card sync stops, and its key and sealed photos are deleted (its card,
        # if it comes back under another name, then holds nothing anyone can open).
        for name in [n for n in self.cards.tasks if n not in self.docs]:
            self.cards.stop(name)
        if self.photos.data_root is not None:
            self.cards.sets.forget_others(set(self.docs))
        if _loop_running():
            self.cards.refresh()
        for name in list(self.live):
            if name not in self.docs:
                self.live.pop(name, None)
                self._sync_camera(name, "")
        for name, doc in self.docs.items():
            if not doc["enabled"]:
                self._sync_camera(name, "")
        log.info("screens: %s", ", ".join(self.docs) or "none configured")

    def stop(self) -> list[asyncio.Task[Any]]:
        """Cancel any active background camera stream tasks and return them so shutdown can await them."""
        tasks = [*self._camera_tasks.values(), *self._picture_tasks.values(), *self._photo_tasks.values(),
                 *self._greet_tasks]
        if self.cards is not None:
            tasks += self.cards.stop()
        if self._series_task is not None:
            tasks.append(self._series_task)
            self._series_task = None
        self._camera_tasks.clear()
        self._picture_tasks.clear()
        self._photo_tasks.clear()
        self._greet_tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        return tasks

    def state_of(self, entity: str) -> dict[str, Any] | None:
        """The entity's state, with `display_precision` from Home Assistant's entity registry when it has one."""
        if self.ha is None:
            return None
        st = self.ha.state(entity)
        precision = getattr(self.ha, "display_precision", None)
        dp = precision(entity) if st is not None and callable(precision) else None
        return st if dp is None else {**st, "display_precision": dp}

    def status(self) -> dict[str, Any]:
        out = []
        for name, doc in self.docs.items():
            live = self.live.get(name) or {}
            out.append({"name": name, "enabled": doc["enabled"], "topic": doc["topic"], "online": bool(live.get("online")),
                        "ha_legacy_panel": doc.get("ha_legacy_panel", ""),
                        "page": live.get("page") or "", "firmware": (live.get("announcement") or {}).get("firmware", ""),
                        "board": (live.get("announcement") or {}).get("board") or doc.get("board") or "",
                        # what the screen itself said it is (its hello), for the device page's Screen model
                        "reported_board": (live.get("announcement") or {}).get("board") or "",
                        "protocol": driver_for(doc, self._p2(name) is not None), "wanted_protocol": doc["protocol"],
                        "doorbell": _is_doorbell(doc, live.get("page")),
                        "reported": self._reported(name, live),
                        "sensors": dict(live.get("sensors") or {}),
                        "note": self._p2_note(name, doc), **self._p2_status(name), **self._photo_status(name, doc),
                        **(self.cards.status(name) if self.cards is not None else {})})
        return {"ok": True, "screens": out, "doorbell_at": getattr(self, "doorbell_at", None), "ha": bool(self.ha and getattr(self.ha, "connected", False)),
                "mqtt": mqtt_configured(), "screens_mqtt": screens_mqtt_enabled(), "ha_mqtt": ha_mqtt_enabled(),
                "credentials": CREDENTIALS}

    async def reload(self) -> dict[str, Any]:
        self.load()
        await self._track_watch()
        for name, link in list(self.p2links.items()):
            doc = self.docs.get(name)
            wants = bool(doc and doc["enabled"] and doc["protocol"] == wire.PROTOCOL_2)
            if link.active and not wants:
                await self.p2_release(name)
            elif wants and not link.active and link.hello:
                # Turned on while the screen's link was already up: its hello came before; take it up now.
                await self._p2_hello(name, link, link.hello)
        for name, doc in self.docs.items():
            live = self.live.get(name)
            if not (doc["enabled"] and live and live.get("online")):
                continue
            page = str(live.get("page") or "")
            if page == PHOTO_PAGE and self._p2_away(name):
                continue   # its hello puts the photos back
            if page == PHOTO_PAGE and not self._photo_ok(name, doc):
                page = "screensaver"
            if page == "screensaver" and not self._saver_on(name, doc):
                page = ""
            if live.get("idle") and page and page not in ("screensaver", PHOTO_PAGE, PICTURE_PAGE) \
                    and not _is_doorbell(doc, page) and self._saver_on(name, doc):
                page = "screensaver"
            if page and page not in ("screensaver", PHOTO_PAGE) and page_by_id(doc, page) is None:
                page = ""
            if not page:
                page = startup_page(doc)
            if not page:
                continue
            self._last.pop(doc["topic"], None)
            try:
                await self.show(name, page, force=True)
            except (ScreenError, KeyError) as e:
                log.warning("reload %s: %s", name, e)
        return self.status()

    async def on_result(self, panel: str, payload: str) -> None:
        """A message on `tele/<panel>/RESULT`."""
        name = self._by_topic(panel)
        if name is None:
            log.debug("ignored event from %s: not one of our screens", panel)
            return
        doc = self.docs[name]
        event = wire.parse_event(payload)
        if event is None:
            return
        live = self.live.setdefault(name, {"online": False, "page": "", "announcement": None, "doorbell_from": ""})
        if event.kind == "startup" and event.announcement:
            link = self.p2links.get(name)
            if link and link.active:
                # The screen fell back to 1.0 (its link was down 60 s) or never took 2: serve it 1.0.
                log.info("%s announced on MQTT: protocol 2 off until its next hello", name)
                link.active = False
            live["online"] = True
            live["announcement"] = _ann_dict(event.announcement)
            if not doc["enabled"]:
                log.info("%s announced (%s) but is disabled; not driving it", name, event.announcement.firmware)
                return
            if event.announcement.device == "" and doc.get("board") == "":
                log.warning("%s announced without device=: treating it as custom firmware anyway", name)
            page = startup_page(doc) or (doc["pages"][0]["id"] if doc["pages"] else "")
            if page:
                self._last.pop(doc["topic"], None)
                await self.show(name, page, force=True)
            return
        if not doc["enabled"] or not live.get("online"):
            return
        if event.kind == "renderCurrentPage":
            self._last.pop(doc["topic"], None)
            await self.show(name, live.get("page") or startup_page(doc), force=True)
        elif event.kind == "sleepReached":
            await self._sleep(name)
        elif event.kind == "pageOpenDetail":
            live["idle"] = False
            await self._detail(name, event.page, event.entity)
        elif event.kind == "buttonPress2":
            live["idle"] = False
            await self._press(name, event.entity, event.action, event.value)
        elif event.kind == "frameAck":
            live["acked"] = event.seq
            waiter = live.get("frame_wait")
            expected = live.get("frame_seq")
            if isinstance(waiter, asyncio.Event) and (expected is None or event.seq == expected):
                waiter.set()

    async def show(self, name: str, page_id: str, force: bool = False) -> FrameResult:
        doc = self._enabled(name)
        if not page_id:
            raise ScreenError(f"{name} has no page to show")
        if page_id == PHOTO_PAGE and not self._photo_ok(name, doc):
            page_id = "screensaver" if self._saver_on(name, doc) else wake_page(doc)
        frame = self._render(name, doc, page_id)
        live = self.live.setdefault(name, {"online": False, "page": "", "announcement": None, "doorbell_from": ""})
        previous = live.get("page") or ""
        entering = (page_by_id(doc, page_id) or {}).get("type") == "doorbell"
        if entering and previous not in ("", "screensaver", page_id) and not _is_doorbell(doc, previous):
            live["doorbell_from"] = previous
        if entering:
            self.doorbell_at = time.time()       # firmware updates wait a while after any ring (core/firmware_updates.py)
        if _is_doorbell(doc, previous) and previous != page_id:
            live["doorbell_from"] = ""
        if page_id != previous:
            live["idle"] = False  # a new page starts the screen's own sleep timer again
        live["page"] = page_id
        live.pop("detail", None)  # a page closes the popup
        await self._publish_frame(doc, frame, force=force)
        self._sync_camera(name, page_id)
        if page_id != PICTURE_PAGE:
            self._cancel_picture(name)
        self._sync_photos(name, page_id, previous, force)
        return FrameResult(frame)

    def _render(self, name: str, doc: dict[str, Any], page_id: str) -> Any:
        """render(), and the pop-up picture, which is not a page in the screen's file."""
        if page_id == PICTURE_PAGE:
            pic = (self.live.get(name) or {}).get("picture") or {}
            return picture_frame(doc, self.state_of, str(pic.get("caption") or ""), int(pic.get("timeout") or 60),
                                 self.now())
        if page_id == PHOTO_PAGE:
            # The clock's settings (time format, date, brightness, timeout) as for the screensaver; the page itself
            # is built in _photo_publish. The weather entity is in `entities`, so a change to it updates the page.
            base = render(doc, "screensaver", self.state_of, self.now(), unit_system=self.unit_system())
            weather = self._photo_weather_entity(doc)
            return Frame(PHOTO_PAGE, "photo", base.messages, {weather} if weather else set(), base.protocol)
        frame = render(doc, page_id, self.state_of, self.now(), unit_system=self.unit_system(),
                       domain=self.domain_entities, series=self.series, split_home=self._split_home(name, doc))
        if self._series_wanted:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return frame
            self.kick_series()
        return frame

    def domain_entities(self, domain: str) -> list[str]:
        """A domain's entity ids, for a template that reads `states.<domain>` (the engine watches the domain)."""
        fn = getattr(self.ha, "entities_in", None)
        return list(fn(domain)) if callable(fn) else []

    # ---------------------------------------------------------------- recorder series (sparklines, trends)

    def series(self, entity: str, window_s: int, points: int) -> list[float | None] | None:
        """The last fetched series for a sparkline, or None before the first fetch. Asking marks a missing or stale
        one to fetch; the page is drawn again when it arrives."""
        key = (entity, int(window_s), int(points))
        hit = self._series.get(key)
        if hit is None or self.clock() - hit[0] >= SERIES_TTL_S:
            self._series_wanted.add(key)
        return hit[1] if hit else None

    def kick_series(self) -> None:
        """Fetch wanted series in the background, then draw the pages on screen again."""
        if not self._series_wanted or self.ha is None or not callable(getattr(self.ha, "command", None)):
            return
        if self._series_task is not None and not self._series_task.done():
            return
        self._series_task = asyncio.create_task(self._series_then_redraw(), name="screen-series")

    async def _series_then_redraw(self) -> None:
        if await self.refresh_series():
            await self.tick()

    async def refresh_series(self) -> bool:
        """Fetch every wanted series; True when one arrived or changed."""
        command = getattr(self.ha, "command", None)
        if not callable(command):
            return False
        changed = False
        wanted, self._series_wanted = self._series_wanted, set()
        for key in sorted(wanted):
            entity, window_s, points = key
            end = self.now()
            try:
                values = await fetch_series(command, entity, window_s, points, end)
            except Exception as e:  # noqa: BLE001 - a sparkline is not worth stopping the screen
                log.warning("sparkline %s: %s", entity, e)
                old = self._series.get(key)
                # keep the old line; try again in a minute
                self._series[key] = (self.clock() - SERIES_TTL_S + SERIES_RETRY_S, old[1] if old else [None] * points)
                continue
            old = self._series.get(key)
            self._series[key] = (self.clock(), values)
            changed = changed or old is None or old[1] != values
        return changed

    async def show_picture(self, name: str, jpeg: bytes, caption: str, timeout_s: int) -> dict[str, Any]:
        """A picture (a route map, #30) as a pop-up: the doorbell layout with this JPEG as its one frame. A tap or
        the screen's timer closes it (bExit) and the page it covered comes back; if the screen never says so, the
        engine goes back itself a little after the timeout. Not over a ringing doorbell, and only on a screen that
        is online."""
        doc = self._enabled(name)
        live = self.live.setdefault(name, {"online": False, "page": "", "announcement": None, "doorbell_from": ""})
        if not live.get("online"):
            raise ScreenError(f"{name} is not online")
        if not jpeg[:2] == b"\xff\xd8" or _is_progressive_jpeg(jpeg) or len(jpeg) > MAX_FRAME_BYTES - 12:
            raise ScreenError("the picture must be a baseline JPEG under 60 KB")
        current = str(live.get("page") or "")
        if _is_doorbell(doc, current):
            raise ScreenError(f"{name} is showing the doorbell")
        if current != PICTURE_PAGE:
            live["picture_from"] = current
        self._picture_seq = self._picture_seq % 60000 + 1
        seq = self._picture_seq
        live["picture"] = {"caption": caption[:60], "timeout": max(5, min(600, int(timeout_s))), "seq": seq}
        await self.show(name, PICTURE_PAGE, force=True)
        link = self._p2(name)
        if link is not None:
            ok = await link.send(p2.msg_frame(seq, jpeg, P2_FRAME_CHUNK))
        else:
            ok = await self.bus.publish(wire.image_topic(doc["topic"]), f"{seq}\n".encode() + jpeg)
        self._cancel_picture(name)
        self._picture_tasks[name] = asyncio.create_task(
            self._picture_expiry(name, seq, live["picture"]["timeout"] + PICTURE_GRACE_S), name=f"picture-{name}")
        self.actions.append({"screen": name, "action": "picture", "bytes": len(jpeg)})
        return {"ok": ok is not False, "page": PICTURE_PAGE}

    def _cancel_picture(self, name: str) -> None:
        task = self._picture_tasks.pop(name, None)
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _picture_expiry(self, name: str, seq: int, after_s: float) -> None:
        await asyncio.sleep(after_s)
        live = self.live.get(name) or {}
        if live.get("page") == PICTURE_PAGE and (live.get("picture") or {}).get("seq") == seq:
            log.info("%s: picture timed out without a close from the screen; going back", name)
            await self._picture_back(name)

    async def _picture_back(self, name: str) -> None:
        doc = self.docs[name]
        live = self.live.setdefault(name, {})
        prev = str(live.pop("picture_from", "") or "")
        live.pop("picture", None)
        back = prev if prev in ("screensaver", PHOTO_PAGE) or (prev and page_by_id(doc, prev)) else wake_page(doc)
        if back:
            await self.show(name, back)

    async def ring(self, name: str) -> dict[str, Any]:
        """Show the doorbell page as a test ring, quiet hours included (a test is deliberate)."""
        doc = self._enabled(name)
        page = next((p for p in doc["pages"] if p["type"] == "doorbell"), None)
        if page is None:
            raise ScreenError(f"{name} has no doorbell page")
        await self.show(name, page["id"], force=True)
        self.actions.append({"screen": name, "action": "ring", "entity": page["doorbell"]})
        return {"ok": True, "page": page["id"]}

    async def consider_doorbell(self, entity: str, previous: str | None, current: str | None) -> None:
        """A state change. A binary sensor rings on off→on; an event rings when its timestamp changes to a recent one."""
        fresh = False
        for name, doc in self.docs.items():
            if not doc["enabled"]:
                continue
            for page in doc["pages"]:
                if page["type"] != "doorbell" or page["doorbell"] != entity:
                    continue
                if not _rang(page, previous, current, local_now(doc, self.now())):
                    continue
                if page["popup"] == "never":
                    continue
                if not fresh:   # a ring: the night and the quiet devices as saved now (Settings saves voice.yaml)
                    self.house, fresh = _house(self.root), True
                    if self.voice_doorbell is not None:   # once a ring, whatever the screens do
                        skip = sorted(self.house["quiet"]) if self._night_now() else []
                        # not awaited: a slow voice engine never holds the screens' doorbell up
                        task = asyncio.create_task(self._voice_doorbell(skip))
                        self._tasks.add(task)
                        task.add_done_callback(self._tasks.discard)
                if self.quiet_now(name, doc):
                    # A nightstand at night (`quiet: always` in devices.yaml, voice.yaml's night:) stays dark and
                    # keeps a chip for the morning (D105); other screens show the doorbell as by day.
                    log.info("%s doorbell at night on a quiet device: a chip for the morning", name)
                    await self._doorbell_chip(name, doc, page)
                    continue
                if page["popup"] == "quietHours" and in_quiet_hours(page, local_now(doc, self.now())):
                    log.info("%s doorbell during quiet hours; leaving the screen as it is", name)
                    continue
                await self.show(name, page["id"], force=True)

    async def _voice_doorbell(self, skip: list[str]) -> None:
        try:
            await self.voice_doorbell(skip)            # type: ignore[misc]
        except Exception:  # noqa: BLE001 - the screens still show it
            log.warning("doorbell to the voice devices failed", exc_info=True)

    def greet_soon(self, name: str, why: str) -> None:
        """The room came alive at this screen (`why`: tap, light): greet it, without holding up the tap or the reading."""
        if self.post_event is None or name in self._greeting:
            return
        t = asyncio.get_running_loop().create_task(self.greet(name, why))
        self._greet_tasks.add(t)
        t.add_done_callback(self._greet_tasks.discard)

    async def greet(self, name: str, why: str) -> str | None:
        """"Good morning" (afternoon, evening) as a banner on this screen alone, at most once per part of the day in
        the house's time, never at night or on a screen that is quiet now or says `greeting: false`
        (screens/greeting.py, #20). The voice engine sends it only if the screen is linked and draws banners, and not
        in its alert quiet hours; only a greeting it delivered counts. Returns the words when delivered, else None."""
        doc = self.docs.get(name)
        if not doc or not doc.get("enabled") or doc.get("greeting") is False or self.post_event is None:
            return None
        if name in self._greeting:            # one at a time per screen, so two triggers can't both send
            return None
        self._greeting.add(name)
        try:
            self.house = _house(self.root)
            if self.quiet_now(name, doc):
                return None
            house = self._house_time()
            words = self.greeter.due(name, house)
            if words is None:
                return None
            got = await self.post_event({
                "show": "banner", "severity": "info", "title": words, "icon": "mdi:human-greeting",
                "category": "greeting", "source_label": "Homespeak", "show_s": GREETING_S,
                "to": {"screens": [name]}, "dedupe": f"greeting-{name}"[:64]}, reach="banner_now")
            delivered = name in ((got or {}).get("delivered") or []) if isinstance(got, dict) else False
            log.info("%s: greeting (%s): %s, %s", name, why, words, "shown" if delivered else
                     f"not shown ({', '.join(k for k, v in ((got or {}).get('skipped') or {}).items() if v) or 'not delivered'})"
                     if isinstance(got, dict) else "not shown (no answer)")
            if not delivered:
                return None
            self.greeter.given(name, house)
            return words
        except Exception:  # noqa: BLE001 - no greeting, nothing else changes; never an unread task exception
            log.warning("greeting for %s failed", name, exc_info=True)
            return None
        finally:
            self._greeting.discard(name)

    def all_alert_screens(self) -> tuple[list[str], dict[str, list[str]]]:
        """Where a banner for every screen may go (MQTT `to: all`, D135): each screen with a file that is enabled and
        not a quiet screen at night (a nightstand stays dark, D105). Returns those, and the rest by why. The voice
        engine then keeps only the ones out of their alert quiet hours, linked now and drawing banners."""
        self.house = _house(self.root)   # the quiet devices and the night as saved now
        ok: list[str] = []
        skipped: dict[str, list[str]] = {"not enabled": [], "quiet at night": []}
        for name, doc in sorted(self.docs.items()):
            if not doc.get("enabled"):
                skipped["not enabled"].append(name)
            elif self.quiet_now(name, doc):
                skipped["quiet at night"].append(name)
            else:
                ok.append(name)
        return ok, skipped

    def quiet_now(self, name: str, doc: dict[str, Any]) -> bool:
        """Is it night and is this screen (or the voice device it is paired with) set never to break quiet?"""
        quiet = self.house["quiet"]
        if name not in quiet and str(doc.get("paired_voice") or "") not in quiet:
            return False
        return self._night_now()

    def _night_now(self) -> bool:
        from ..voice.sounds.wake import is_night       # the voice engine's own test: equal ends are no night
        return is_night(self._house_time().timestamp(), *self.house["night_min"], self.house.get("tz") or "UTC")

    def _house_time(self) -> datetime:
        now = self.now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.astimezone(ZoneInfo(self.house.get("tz") or "UTC"))

    async def _doorbell_chip(self, name: str, doc: dict[str, Any], page: dict[str, Any]) -> None:
        """An info alert to this screen alone: a chip that doesn't light the room, up until the morning is well
        under way (the night's end and 4 hours). Rings in one night are one chip, with the last ring's time."""
        if self.post_event is None:
            return
        house = self._house_time()          # the night ends in the house's time; the ring's time is the screen's
        end_h, end_m = (int(x) for x in self.house["night"][1].split(":"))
        until = house.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
        if until <= house:
            until += timedelta(days=1)
        at = local_now(doc, self.now()).strftime("%I:%M %p").lstrip("0")
        title = str(page.get("title") or "Doorbell")
        try:
            await self.post_event({
                "severity": "info", "title": f"{title} rang {at}", "text": f"The doorbell rang at {at}.",
                "icon": "mdi:doorbell", "category": "doorbell", "source_label": "Doorbell",
                "to": {"screens": [name]}, "dedupe": _night_key(name),
                "expires_at": (until + timedelta(hours=4)).isoformat()})
        except Exception as e:      # the voice engine down: the ring is only logged
            log.warning("doorbell chip for %s: %s", name, e)

    async def on_ha(self, entity: str, previous: str | None, current: str | None) -> None:
        """A Home Assistant state change: ring a doorbell on the rising edge, then refresh a page that shows it."""
        await self.consider_doorbell(entity, previous, current)
        await self.refresh_current(entity)

    async def refresh_current(self, entity: str) -> None:
        for name, doc in self.docs.items():
            live = self.live.get(name) or {}
            page_id = live.get("page")
            if not doc["enabled"] or not page_id:
                continue
            detail = live.get("detail")
            if detail and detail["entity"] == entity:
                # The open popup follows its entity, as the add-on's did: opened on a light that was off, it has no
                # brightness slider until it is sent again with the light on.
                await self._detail(name, detail["popup"], entity, slot=detail["slot"])
            frame = self._render(name, doc, page_id)
            if entity not in frame.entities:
                continue
            await self._publish_frame(doc, frame)

    def _enabled(self, name: str) -> dict[str, Any]:
        doc = self.docs.get(name)
        if doc is None:
            raise ScreenError(f"no screen {name!r}")
        if not doc["enabled"]:
            raise ScreenError(f"{name} is disabled; enable it when this screen is ready to leave the add-on")
        return doc

    def unit_system(self) -> str | None:
        return getattr(self.ha, "unit_system", None) or None

    def watched_entities(self) -> set[str]:
        """Entity ids this process asks Home Assistant to keep. Everything else stays out of the cache."""
        return self._watched()[0]

    def watched_domains(self) -> set[str]:
        """Domains a data page's template reads whole (`states.switch`): every entity in them is kept."""
        return self._watched()[1]

    def _watched(self) -> tuple[set[str], set[str]]:
        found: set[str] = set()
        domains: set[str] = set()

        def text(value: Any) -> None:
            ents, doms = tpl.refs(value)
            found.update(ents)
            domains.update(doms)

        def add(entity: Any) -> None:
            text = str(entity or "")
            if "." in text and not text.startswith("navigate.") and text != "delete":
                found.add(text)

        for doc in self.docs.values():
            photos = self._photo_settings(doc)
            if photos is not None:
                if photos["weather"]:
                    add(photos["weather"])
                else:
                    domains.add("weather")
            for key in ("sleep_brightness", "screen_brightness"):
                if isinstance(doc.get(key), str):
                    add(doc[key])
            for page in doc["pages"]:
                if page["type"] in ("grid", "entities"):
                    for item in page["items"]:
                        add(item.get("entity"))
                elif page["type"] == "thermo":
                    add(page.get("entity"))
                elif page["type"] == "doorbell":
                    add(page.get("doorbell"))
                elif page["type"] == "data":
                    for sec in page["sections"]:
                        add(sec.get("entity"))
                        for value in (sec.get("summary"), sec.get("title"), *(sec.get("footer") or [])):
                            text(value)
                        for row in list(sec.get("entities") or []) + list(sec.get("rules") or []):
                            if isinstance(row, dict):
                                add(row.get("entity"))
                                for value in row.values():
                                    text(value)
        return found, domains

    def _sync_watch(self) -> None:
        watch = getattr(self.ha, "watch", None)
        if callable(watch):
            entities, domains = self._watched()
            if domains:
                watch(entities, domains=domains)
            else:
                watch(entities)

    async def _track_watch(self) -> None:
        """_sync_watch, and the current state of anything newly watched (a page's new entity, the weather for photos
        just turned on); without it that shows blank until it next changes in Home Assistant."""
        track = getattr(self.ha, "track", None)
        if not callable(track):
            self._sync_watch()
            return
        entities, domains = self._watched()
        try:
            await track(entities, domains)
        except Exception as e:  # noqa: BLE001 - the watch is set; states fill in as they change
            log.warning("states for newly watched entities: %s", e)

    def _by_topic(self, panel: str) -> str | None:
        for name, doc in self.docs.items():
            if doc["topic"] == panel:
                return name
        return None

    async def _publish_frame(self, doc: dict[str, Any], frame: Any, force: bool = False) -> None:
        name = self._by_topic(doc["topic"])
        link = self._p2(name) if name else None
        if link is not None and getattr(frame, "page_id", "") == PHOTO_PAGE and name:
            await self._photo_publish(name, doc, link, frame, force)
            return
        if link is not None:
            await self._p2_frame(link, frame.messages, force, doc)
            return
        topic = wire.command_topic(doc["topic"])
        # Skip a repeat of the same payload so a state that did not change does not rebuild the page.
        # startup, renderCurrentPage and reload pass force, because the panel may have rebooted or
        # missed the previous copy while the broker was down.
        if not force and self._last.get(doc["topic"]) == frame.messages:
            return
        self._last.pop(doc["topic"], None)
        sent = True
        for message in frame.messages:
            ok = await self.bus.publish(topic, message)
            if ok is False:
                sent = False
        if sent:
            self._last[doc["topic"]] = list(frame.messages)

    async def _detail(self, name: str, popup: str, entity: str, slot: int | None = None) -> None:
        """A light or shutter popup's content: when the screen opens it, and again when its entity changes while it
        is open (until the screen shows a page, which closes it)."""
        doc = self.docs[name]
        if popup == "popupLight":
            fields = light_detail(entity, self.state_of)
        elif popup == "popupShutter":
            fields = shutter_detail(entity, self.state_of)
        else:
            return
        self.live.setdefault(name, {})["detail"] = {"popup": popup, "entity": entity, "slot": slot}
        link = self._p2(name)
        if link is not None:
            if slot is not None:
                kind = p2.P_LIGHT if popup == "popupLight" else p2.P_SHUTTER
                await link.send([p2.msg_popup(kind, slot, fields[1:])])
            return
        await self.bus.publish(wire.command_topic(doc["topic"]), wire.detail_upd(fields))

    async def _press(self, name: str, entity: str, action: str, value: str) -> None:
        doc = self.docs[name]
        live = self.live.setdefault(name, {})
        if entity.startswith("navigate."):
            target = entity.split(".", 1)[1]
            if value in ("swipe_next", "swipe_prev"):
                # A swipe on a page of a page group moves through the group, either way (firmware that says
                # swipes: homespeak-hardware e98b4f9); anywhere else it is the press of that side's button.
                group = page_group(doc, str(live.get("page") or ""))
                if group:
                    step = 1 if value == "swipe_next" else -1
                    target = group[(group.index(live["page"]) + step) % len(group)]
            if page_by_id(doc, target):
                await self.show(name, target)
            return
        if action == "swipe":
            self._photo_swipe(name, value)
            return
        if action == "bExit":
            if live.get("page") == PICTURE_PAGE:
                await self._picture_back(name)
                return
            woke = live.get("page") in ("screensaver", PHOTO_PAGE)
            if woke:
                back = wake_page(doc)
            elif _is_doorbell(doc, live.get("page")):
                prev = str(live.get("doorbell_from") or "")
                back = prev if prev and page_by_id(doc, prev) else wake_page(doc)
                live["doorbell_from"] = ""
            else:
                fallback = doc["default_page"] or wake_page(doc)
                back = fallback if fallback and fallback != live.get("page") else wake_page(doc)
            if back and back != "screensaver":
                await self.show(name, back)
                if woke:
                    self.greet_soon(name, "tap")        # after the page, so the banner comes over it
            return
        page = page_by_id(doc, live.get("page") or "")
        if page and _item_action(page, entity) == "mute":
            await self._mute(name, doc, action, value)
            return
        await self._service(name, entity, action, value)

    async def _mute(self, name: str, doc: dict[str, Any], action: str, value: str) -> None:
        on = value != "0" if action == "OnOff" and value else True
        # A plain button toggles. We don't know the voice side's current bit here; the voice engine does.
        if action == "button":
            on = True
            self.actions.append({"screen": name, "action": "mute-toggle"})
        else:
            self.actions.append({"screen": name, "action": "mute", "state": on})
        if self.voice_mute and doc.get("paired_voice"):
            await self.voice_mute(doc["paired_voice"], None if action == "button" else on)

    async def _service(self, name: str, entity: str, action: str, value: str) -> None:
        domain = entity.split(".", 1)[0]
        call = _service_call(domain, entity, action, value, self.state_of)
        if call is None:
            log.info("%s: ignored %s %s on %s", name, action, value, entity)
            return
        self.actions.append({"screen": name, **call})
        if self.ha is None:
            return
        await self.ha.call_service(call["domain"], call["service"], call.get("data") or {},
                                   target={"entity_id": entity})
        await self.refresh_current(entity)

    async def tick(self) -> None:
        """Resend the clock and a brightness schedule when the minute changes. An unchanged frame is not published."""
        for name, doc in self.docs.items():
            live = self.live.get(name) or {}
            page_id = live.get("page") or ""
            if not doc["enabled"] or not live.get("online") or not page_id:
                continue
            try:
                if await self._resume_saver(name, doc):
                    continue
            except (ScreenError, KeyError) as e:
                log.warning("screensaver %s: %s", name, e)
            try:
                frame = self._render(name, doc, page_id)
            except KeyError:
                continue
            await self._publish_frame(doc, frame)

    # ---------------------------------------------------------------- the photo screensaver

    @staticmethod
    def _photo_settings(doc: dict[str, Any]) -> dict[str, Any] | None:
        saver = doc.get("screensaver") or {}
        if not saver.get("enabled") or saver.get("kind") != "photos":
            return None
        return saver.get("photos") or None

    def _p2_away(self, name: str) -> bool:
        """A protocol 2 screen whose link is down (a reboot, a Wi-Fi drop): it is not there to show anything, and
        its hello puts back the page it was on. Not the same as firmware without the photo page."""
        doc = self.docs.get(name)
        return bool(doc and doc["enabled"] and doc["protocol"] == wire.PROTOCOL_2 and self._p2(name) is None)

    def _photo_capable(self, name: str) -> bool:
        """Protocol 2 firmware whose hello names the `photo` page; older firmware keeps the clock."""
        link = self._p2(name)
        return link is not None and link.has_cap("photo")

    def _split_home(self, name: str, doc: dict[str, Any]) -> bool:
        """`home_layout: split`, on protocol 2 firmware that takes it (hello caps `layout`)."""
        link = self._p2(name)
        return doc.get("home_layout") == "split" and link is not None and link.has_cap("layout")

    def _p2_layout(self, link: P2Link, doc: dict[str, Any]) -> list[bytes]:
        """Screen keys 5 (density) and 6 (home layout) from the screen's file, to firmware whose hello caps say
        `layout`, ahead of the page so it is built at them. Sent once after each hello (Screen.hello() forgets what
        was sent), and again when a save changes them (reload() forces every page, which forgets them too)."""
        if not link.has_cap("layout"):
            return []
        return link.screen.layout(doc.get("density") or "comfortable", doc.get("home_layout") or "classic")

    def _photo_hours(self, doc: dict[str, Any], settings: dict[str, Any]) -> bool:
        local = local_now(doc, self.now())
        return in_hours(local.hour * 60 + local.minute, settings["hours"]["start"], settings["hours"]["end"])

    def _saver_on(self, name: str, doc: dict[str, Any]) -> bool:
        """Whether the screen's screensaver takes over when it idles. A photos screensaver does only while photos
        can be had: set up, with photos to show, and firmware with the photo page. Without them the screen stays
        on its pages, as with the screensaver off (the clock is for outside the photo hours and the wait before
        the first photo, not a stand-in for photos that aren't there)."""
        if not doc["screensaver"]["enabled"]:
            return False
        if self._photo_settings(doc) is None:
            return True
        return bool(self.photos is not None and self.photos.usable() and self._photo_capable(name))

    def _photo_ok(self, name: str, doc: dict[str, Any]) -> bool:
        settings = self._photo_settings(doc)
        return bool(settings is not None and self.photos is not None and self.photos.ready()
                    and self._photo_capable(name) and self._photo_hours(doc, settings))

    def _photo_weather_entity(self, doc: dict[str, Any]) -> str:
        settings = self._photo_settings(doc) or {}
        if settings.get("weather"):
            return str(settings["weather"])
        found = sorted(self.domain_entities("weather"))
        return found[0] if found else ""

    def _photo_status(self, name: str, doc: dict[str, Any]) -> dict[str, Any]:
        settings = self._photo_settings(doc)
        if settings is None:
            return {}
        note = ""
        if self.photos is None or not self.photos.ready():
            note = ((self.photos.error if self.photos is not None else "") or "photos are not set up (Settings, Photos)"
                    ) + ": the screen stays on its pages"
        elif not self.photos.usable():
            note = (self.photos.error or "no photos in the chosen albums") + ": the screen stays on its pages for now"
        elif not self._photo_capable(name):
            note = "the screen's firmware has no photo page: the screen stays on its pages"
        elif not self._photo_hours(doc, settings):
            note = "outside the photo hours: the clock"
        page = (self.live.get(name) or {}).get("page")
        return {"photos": {"showing": page == PHOTO_PAGE, "note": note}}

    def _sync_photos(self, name: str, page_id: str, previous: str, force: bool) -> None:
        """Start, keep or stop the screen's photo loop for the page it is now on."""
        task = self._photo_tasks.get(name)
        running = task is not None and not task.done()
        doc = self.docs.get(name) or {}
        if page_id == PHOTO_PAGE:
            if not running:
                shown = self._photo_shown.get(name)
                # A new photo now: the first one, or after a reconnect when the photo on the page was from the
                # screen's card (a rebooted screen can't open it before its key comes, so it is not sent again)
                fresh = shown is None or (name in self._rejoining and not isinstance(shown[1], (bytes, bytearray)))
                self._start_photos(name, 0 if fresh else self._every(doc))
            return
        if page_id == "screensaver":
            settings = self._photo_settings(doc)
            if settings is None:
                self._stop_photos(name)
                return
            if running and previous == "screensaver" and task is not asyncio.current_task():
                return
            wait = PHOTO_RETRY_S if previous == PHOTO_PAGE else max(0, settings["after"] - int(doc["sleep_timeout"]))
            self._start_photos(name, wait)
            return
        self._stop_photos(name)

    @staticmethod
    def _every(doc: dict[str, Any]) -> float:
        return float(((doc.get("screensaver") or {}).get("photos") or {}).get("every") or 60)

    def _start_photos(self, name: str, wait: float) -> None:
        old = self._photo_tasks.get(name)
        if old is not None and not old.done() and old is not asyncio.current_task():
            old.cancel()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._photo_tasks[name] = asyncio.create_task(self._photo_loop(name, wait), name=f"photos-{name}")

    def _stop_photos(self, name: str) -> None:
        task = self._photo_tasks.pop(name, None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        self._photo_shown.pop(name, None)
        self._photo_hist.pop(name, None)
        self._photo_pos.pop(name, None)
        self._photo_swipes.pop(name, None)

    def _photo_swipe(self, name: str, way: str) -> None:
        """A swipe across the photo page (the screen sends `screensaver`, `swipe`, `next` or `prev`): the loop shows
        the next or the previous photo now, and the one it shows then gets its full `every`. Off the photo page,
        nothing."""
        if (self.live.get(name) or {}).get("page") != PHOTO_PAGE or way not in ("next", "prev"):
            return
        self._photo_swipes[name] = 1 if way == "next" else -1
        self._photo_wake.setdefault(name, asyncio.Event()).set()

    async def _next_shot(self, name: str, doc: dict[str, Any], step: int) -> Any:
        """The shot to show for a step (+1: on, by the timer or a swipe left; -1: a swipe right). Forward walks
        back up the history first, then a new photo (the card's, else the source's); back is the history only,
        None at its start."""
        gen = getattr(self.photos, "generation", 0)
        if self._photo_hist_gen.get(name) != gen:
            # The albums (or the source) changed: photos from the old choice must not come back by a swipe
            self._photo_hist[name], self._photo_pos[name] = [], -1
            self._photo_hist_gen[name] = gen
        hist = self._photo_hist.setdefault(name, [])
        pos = self._photo_pos.get(name, len(hist) - 1)
        if step < 0:
            if pos <= 0:
                return None
            self._photo_pos[name] = pos - 1
            return hist[pos - 1]
        if pos < len(hist) - 1:
            self._photo_pos[name] = pos + 1
            return hist[pos + 1]
        if self.cards is not None:
            # Just linked: the card says what it holds within a second or so of the key; a photo from it beats one
            # over Wi-Fi (no wait for firmware without the card, or once it has said)
            await self.cards.settled(name)
        shot = self.cards.pick(name) if self.cards is not None else None
        if shot is not None:
            shot = await self.cards.describe(name, shot)
        else:
            shot = await self.photos.next(str(doc.get("board") or ""), local_now(doc, self.now()).date())
        if shot is not None:
            self._remember_shot(name, shot)
        return shot

    def _remember_shot(self, name: str, shot: Any, replace: bool = False) -> None:
        hist = self._photo_hist.setdefault(name, [])
        if replace and hist:
            hist[self._photo_pos.get(name, len(hist) - 1)] = shot
            return
        hist.append(shot)
        del hist[:-PHOTO_HISTORY]
        self._photo_pos[name] = len(hist) - 1

    async def _photo_loop(self, name: str, wait: float) -> None:
        """While the screen idles on the clock or the photos: the next photo every `every` seconds, inside the
        photo hours. Leaving the hours (or the photos turned off) goes back to the clock, which starts this again."""
        me = asyncio.current_task()
        try:
            if wait > 0:
                await asyncio.sleep(wait)
            while self._photo_tasks.get(name) is me:
                doc = self.docs.get(name)
                live = self.live.get(name) or {}
                page = live.get("page")
                if not doc or not doc["enabled"] or not live.get("online") or page not in ("screensaver", PHOTO_PAGE):
                    return
                if self._p2_away(name):
                    # The link went down (a reboot): the page stays as it is, so the hello takes the screen straight
                    # back to the photos instead of to its pages and the idle wait again
                    return
                if not self._saver_on(name, doc):
                    # No photos to be had (not set up, none in the albums, the source down, old firmware): the
                    # screen's pages, as with no screensaver, rather than a bare clock
                    await self.show(name, wake_page(doc))
                    return
                if not self._photo_ok(name, doc):
                    if page == PHOTO_PAGE:
                        await self.show(name, "screensaver")
                        return
                    await asyncio.sleep(PHOTO_RETRY_S)
                    continue
                step = self._photo_swipes.pop(name, 1)
                shot = await self._next_shot(name, doc, step)
                if (self.live.get(name) or {}).get("page") not in ("screensaver", PHOTO_PAGE):
                    return
                if shot is None and step < 0:
                    shot = False   # a swipe back past the first photo: it stays, with its full time again
                elif shot is None:
                    if not self._saver_on(name, doc):
                        continue   # the top of the loop takes the screen back to its pages
                    await asyncio.sleep(PHOTO_RETRY_S)
                    continue
                if shot is not False and not await self._photo_send(name, doc, shot) \
                        and self._photo_missed(name, shot):
                    # Not on the screen's card after all: this time over Wi-Fi, as before the card.
                    live_shot = await self.photos.next(str(doc.get("board") or ""), local_now(doc, self.now()).date())
                    if live_shot is not None:
                        self._remember_shot(name, live_shot, replace=True)
                        await self._photo_send(name, doc, live_shot)
                # Wait for the next photo, but not past the end of the hours (or anything else that ends them):
                # the loop's top then puts the clock back. A swipe ends the wait at once.
                wake = self._photo_wake.setdefault(name, asyncio.Event())
                if name not in self._photo_swipes:
                    wake.clear()
                due = time.monotonic() + self._every(doc)
                while (left := due - time.monotonic()) > 0 and self._photo_tasks.get(name) is me:
                    try:
                        await asyncio.wait_for(wake.wait(), min(left, PHOTO_CHECK_S))
                    except asyncio.TimeoutError:
                        pass
                    if name in self._photo_swipes:
                        break
                    doc = self.docs.get(name)
                    if not doc or not self._photo_ok(name, doc):
                        break
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the photos are not worth the screen; logged without a photo's details
            log.exception("%s: the photo screensaver stopped", name)

    async def _photo_send(self, name: str, doc: dict[str, Any], shot: Any) -> bool:
        """Puts the shot on the screen; False when it did not get there (no ack, or a card miss: _photo_missed)."""
        live = self.live.setdefault(name, {})
        if live.get("page") != PHOTO_PAGE:
            # The page first (its date and place), then the frame: the screen fades the photo in.
            self._photo_shown[name] = (shot.photos, shot.jpeg)
            await self.show(name, PHOTO_PAGE)
            return await self._photo_frame(name, shot.jpeg)
        # The frame first, then its date and place once the screen says it is up (frameAck). Without the ack the
        # panel may still show the last photo, so its caption stays.
        if not await self._photo_frame(name, shot.jpeg):
            return False
        if (self.live.get(name) or {}).get("page") != PHOTO_PAGE:
            return True
        self._photo_shown[name] = (shot.photos, shot.jpeg)
        await self._publish_frame(doc, self._render(name, doc, PHOTO_PAGE))
        return True

    def _photo_missed(self, name: str, shot: Any) -> bool:
        """The last photo was meant to come from the screen's card and the screen said it does not hold it."""
        from .cache_sync import CardRef
        live = self.live.get(name) or {}
        if not isinstance(shot.jpeg, CardRef) or not live.pop("frame_missed", False):
            return False
        if self.cards is not None:
            self.cards.missed(name, shot.jpeg)
        return True

    async def _photo_frame(self, name: str, jpeg: Any, wait: bool = True) -> bool:
        link = self._p2(name)
        if link is None:
            return False
        live = self.live.setdefault(name, {})
        self._picture_seq = self._picture_seq % 60000 + 1
        seq = self._picture_seq
        ack = asyncio.Event()
        live["frame_seq"], live["frame_wait"] = seq, ack
        live.pop("frame_missed", None)
        t0 = time.monotonic()
        from .cache_sync import CardRef
        if isinstance(jpeg, CardRef):
            ok = await link.send([p2.msg_frame_from_cache(seq, jpeg.id)])
        else:
            ok = await link.send(p2.msg_frame(seq, jpeg, P2_FRAME_CHUNK))
        if not wait or ok is False:
            return ok is not False
        try:
            await asyncio.wait_for(ack.wait(), PHOTO_ACK_TIMEOUT_S)
            if live.get("frame_missed"):
                log.info("%s: photo not on the screen's card: sent live instead", name)
                return False
            if isinstance(jpeg, CardRef):
                log.info("%s: photo from the screen's card, on the panel in %.1f s", name, time.monotonic() - t0)
            else:
                log.info("%s: photo %d bytes, on the panel in %.1f s", name, len(jpeg), time.monotonic() - t0)
        except asyncio.TimeoutError:
            log.info("%s: no frameAck for a photo in %.0f s", name, PHOTO_ACK_TIMEOUT_S)
            return False
        finally:
            if live.get("frame_wait") is ack:
                live.pop("frame_wait", None)
                live.pop("frame_seq", None)
        return True

    def _photo_page(self, name: str, doc: dict[str, Any]) -> tuple[Any, ...]:
        from ..photos.frames import caption
        settings = self._photo_settings(doc) or {"overlay": [], "transition": "dip"}
        overlay = settings["overlay"]
        show = (p2.SHOW_TIME if "time" in overlay else 0) | (p2.SHOW_DATE if "date" in overlay else 0)
        icon, value = 0, ""
        if "weather" in overlay:
            icon, value = weather_now(self.state_of(self._photo_weather_entity(doc)))
        photos = (self._photo_shown.get(name) or ((), b""))[0]
        taken, place = caption(photos, local_now(doc, self.now())) if photos else ("", "")
        taken = taken if "photo_date" in overlay else ""
        place = place if "place" in overlay else ""
        return p2.photo_page(settings["transition"], show, icon, 0xFFFF, value, taken, place)

    async def _photo_publish(self, name: str, doc: dict[str, Any], link: P2Link, frame: Any, force: bool) -> None:
        """The photo page: the clock's settings from the screensaver frame, then the page and what changed on it.
        Forced (a reconnect), the photo on it is sent again too."""
        if force:
            link.screen.shown = None
            link.screen.settings = {}
        if link.window_full(time.monotonic()):
            link.dirty = True
            return
        out = self._p2_layout(link, doc)
        for m in frame.messages:
            if m.split("~", 1)[0] in ("time", "date", "dimmode", "timeout"):
                out += link.screen.feed(m)
        out += link.screen.show_page(self._photo_page(name, doc))
        await link.send(out)
        shown = self._photo_shown.get(name)
        if force and shown is not None and (name not in self._rejoining or isinstance(shown[1], (bytes, bytearray))):
            # A card photo is not sent again: a rebooted screen gets its card key only after this (_sync_photos
            # starts a new photo at once instead)
            await self._photo_frame(name, shown[1], wait=False)

    # ---------------------------------------------------------------- protocol 2

    def _p2(self, name: str) -> P2Link | None:
        """The screen's protocol 2 link when it drives the screen; None while the screen is on 1.0."""
        link = self.p2links.get(name)
        doc = self.docs.get(name)
        if link is None or not link.active or not doc or not doc["enabled"] or doc["protocol"] != wire.PROTOCOL_2:
            return None
        return link

    def _p2_note(self, name: str, doc: dict[str, Any]) -> str:
        if doc["protocol"] != wire.PROTOCOL_2:
            return ""
        link = self.p2links.get(name)
        if link is None:
            return "protocol 2 asked; no link from the screen yet, driving 1.0"
        if not link.active:
            return "protocol 2 asked; the screen has not said hello on its link, driving 1.0"
        return ""

    def _reported(self, name: str, live: dict[str, Any]) -> dict[str, Any]:
        """What the screen said it can do (core/capabilities.py): its protocol 2 hello when its link has one (also
        one kept on 1.0 by its file), else its last announcement; {} for a screen never heard."""
        link = self.p2links.get(name)
        if link is not None and len(link.hello) >= 7:
            return {"via": "2", "caps": _hello_caps(link.hello), "size": _hello_size(link.hello),
                    "board": str(link.hello[3])}
        ann = live.get("announcement") or {}
        if not ann:
            return {}
        return {"via": ann.get("via") or "1.0", "caps": list(ann.get("caps") or []), "size": ann.get("screen") or "",
                "board": ann.get("board") or ""}

    def _p2_status(self, name: str) -> dict[str, Any]:
        link = self._p2(name)
        if link is None:
            return {}
        minutes = max((time.monotonic() - link.since) / 60, 1 / 60)
        return {"p2": {"layouts": len(link.screen.cached), "unacked": len(link.unacked),
                       "bytes_per_minute": round(link.sent_bytes / minutes)}}

    def p2_attach(self, name: str, send: Callable[[bytes], Awaitable[bool]], owner: Any = None) -> P2Link:
        """The voice process's relay opened a link for screen `name` (it says hello next, or replays it)."""
        link = P2Link(send, owner)
        self.p2links[name] = link
        return link

    def p2_detach(self, name: str, owner: Any = None) -> None:
        link = self.p2links.get(name)
        if link is not None and (owner is None or link.owner is owner):
            self.p2links.pop(name, None)
            self.greeter.forget(name)
            log.info("%s: protocol 2 link closed", name)

    async def p2_release(self, name: str) -> None:
        """`[8]`: the screen goes back to 1.0 now, and is served 1.0 from its next startup on MQTT."""
        link = self.p2links.get(name)
        if link is None:
            return
        await link.send_raw(p2.msg_release())
        link.active = False
        (self.live.get(name) or {}).pop("sensors", None)   # its readings were protocol 2's
        log.info("%s: released to protocol 1.0", name)

    async def p2_message(self, name: str, data: bytes) -> None:
        link = self.p2links.get(name)
        if link is None:
            return
        try:
            msg = p2.parse(data)
        except p2.P2Error as e:
            log.warning("%s: protocol 2: %s", name, e)
            return
        kind = msg[0]
        if kind == p2.HELLO:
            await self._p2_hello(name, link, msg)
            return
        if self._p2(name) is not link:
            return
        live = self.live.setdefault(name, {"online": True, "page": "", "announcement": None, "doorbell_from": ""})
        scr = link.screen
        if kind == p2.ACK and len(msg) >= 3 and isinstance(msg[2], int):
            link.acked(msg[2])
            if link.dirty and not link.window_full(time.monotonic()):
                link.dirty = False
                await self._p2_refresh(name)
        elif kind == p2.NEED and len(msg) >= 2 and isinstance(msg[1], int):
            await link.send(scr.need(msg[1]))
        elif kind == p2.RESYNC:
            live.pop("detail", None)  # what the screen sends when its popup closes
            link.unacked.clear()
            await link.send(scr.resync())
        elif kind == p2.TAP and len(msg) >= 4 and msg[1] == scr.page_id:
            live["idle"] = False
            entity = self._p2_entity(scr, msg[2])
            if entity:
                value = msg[4] if len(msg) > 4 and isinstance(msg[4], str) else ""
                await self._press(name, entity, str(msg[3]), value)
        elif kind == p2.OPEN and len(msg) >= 3 and msg[1] == scr.page_id and isinstance(msg[2], int):
            live["idle"] = False
            entity, item = scr.ents.get(msg[2], ("", ""))
            popup = _P2_POPUP.get(item)
            if entity and popup:
                await self._detail(name, popup[1], entity, slot=msg[2])
        elif kind == p2.SLEEP and (len(msg) < 2 or msg[1] == scr.page_id):
            await self._sleep(name)
        elif kind in (p2.CACHE_STATE, p2.CACHE_ACK):
            if self.cards is not None:
                self.cards.on_message(name, msg)
        elif kind == p2.CACHE_MISS and len(msg) >= 2 and isinstance(msg[1], int):
            waiter = live.get("frame_wait")
            if isinstance(waiter, asyncio.Event) and msg[1] == live.get("frame_seq"):
                live["frame_missed"] = True
                waiter.set()
        elif kind == p2.SENSOR:
            # The screen's readings, for Home Assistant (#163, screens/ha_mqtt.py): the last of each kind. Kept
            # across a reconnect, which sends them all again.
            reading = p2.sensor_reading(msg)
            if reading is not None:
                live.setdefault("sensors", {})[reading[0]] = reading[1]
                if reading[0] == "lux" and self.greeter.lux(name, float(reading[1]), self.clock()):
                    self.greet_soon(name, "light")
        elif kind == p2.FRAME_ACK and len(msg) >= 2 and isinstance(msg[1], int):
            live["acked"] = msg[1]
            waiter = live.get("frame_wait")
            expected = live.get("frame_seq")
            if isinstance(waiter, asyncio.Event) and (expected is None or msg[1] == expected):
                waiter.set()

    async def _sleep(self, name: str) -> None:
        """The screen's sleep timeout passed on its page (1.0 `sleepReached`, protocol 2 `sleep`). With the
        screensaver on it is shown; with it off the screen goes home (the default page), as the add-on did with
        `defaultCard`. Already home, on the screensaver or on the doorbell (its own timeout), nothing is sent."""
        doc = self.docs[name]
        current = str(self.live.get(name, {}).get("page") or "")
        if current in ("screensaver", PICTURE_PAGE, PHOTO_PAGE) or _is_doorbell(doc, current):
            return
        target = "screensaver" if self._saver_on(name, doc) else wake_page(doc)
        if target and target != current:
            await self.show(name, target)
        # The screen sends its sleep once per page or touch. Left on a page here (the screensaver off, or photos not
        # to be had yet), it is idle until touched: the screensaver takes over if it comes on meanwhile (_resume_saver).
        self.live.setdefault(name, {})["idle"] = True

    async def _resume_saver(self, name: str, doc: dict[str, Any]) -> bool:
        """An idle screen left on a page by `_sleep` goes to the screensaver once it is on: turned on in its settings,
        or photos to be had again. Without this it stays on the page until someone touches it, since the screen
        does not send its sleep again (2026-12-20, the spare after Photos was turned on)."""
        live = self.live.get(name) or {}
        current = str(live.get("page") or "")
        if (not live.get("idle") or not live.get("online") or current in ("", "screensaver", PICTURE_PAGE, PHOTO_PAGE)
                or _is_doorbell(doc, current) or not self._saver_on(name, doc)):
            return False
        await self.show(name, "screensaver")
        return True

    @staticmethod
    def _p2_entity(scr: p2.Screen, target: Any) -> str:
        if isinstance(target, int):
            return scr.ents.get(target, ("", ""))[0]
        return target if isinstance(target, str) else ""

    async def _p2_hello(self, name: str, link: P2Link, msg: list[Any]) -> None:
        """`[32, [2, 0], fw, board, w, h, caps, [hashes]]`. Taken up only for an enabled screen whose config says
        `protocol: 2`. Otherwise the answer is `[8]`: a no-op for a screen that is on 1.0, and the way back for one
        still on 2 (a release that could not be sent while the relay was down)."""
        if len(msg) < 8 or not isinstance(msg[7], list):
            log.warning("%s: protocol 2 hello without its fields", name)
            return
        self.greeter.forget(name)            # a new link: its first lux reading is the room's level, not a step
        link.hello = msg
        doc = self.docs.get(name)
        if not doc or not doc["enabled"] or doc["protocol"] != wire.PROTOCOL_2:
            log.info("%s said protocol 2 hello; its config keeps it on 1.0", name)
            link.active = False
            await link.send_raw(p2.msg_release())
            return
        link.screen.hello([h for h in msg[7] if isinstance(h, int)])
        link.unacked.clear()
        link.dirty = False
        link.active = True
        live = self.live.setdefault(name, {"online": False, "page": "", "announcement": None, "doorbell_from": ""})
        live["online"] = True
        live["announcement"] = {"device": "custom", "firmware": str(msg[2]), "screen": _hello_size(msg),
                                "board": str(msg[3]), "caps": _hello_caps(msg), "model": "", "via": "2"}
        log.info("%s on protocol 2 (%s, %s, %d layouts held)", name, msg[2], msg[3], len(link.screen.cached))
        page = str(live.get("page") or "")
        if page not in ("screensaver", PHOTO_PAGE) and not page_by_id(doc, page):
            page = startup_page(doc) or (doc["pages"][0]["id"] if doc["pages"] else "")
        if page:
            self._rejoining.add(name)
            try:
                await self.show(name, page, force=True)
            finally:
                self._rejoining.discard(name)
        if self.cards is not None:
            await self.cards.on_hello(name, link)
        if page == "screensaver" and self._photo_ok(name, doc):
            # Linked onto the clock (the screens process restarted and doesn't know the screen was on the photos,
            # or it was idle on the clock): a photo now, not after the idle wait again
            self._start_photos(name, 0)

    async def _p2_frame(self, link: P2Link, messages: list[str], force: bool,
                        doc: dict[str, Any] | None = None) -> None:
        if force:
            link.screen.shown = None
            link.screen.settings = {}
        if link.window_full(time.monotonic()):
            link.dirty = True  # sent, merged, on the next ack: the screen sees the newest value of each field
            return
        layout = self._p2_layout(link, doc) if doc is not None else []
        await link.send(layout + link.screen.feed_frame(messages))

    async def _p2_refresh(self, name: str) -> None:
        doc = self.docs[name]
        page_id = (self.live.get(name) or {}).get("page") or ""
        if not page_id:
            return
        try:
            frame = self._render(name, doc, page_id)
        except KeyError:
            return
        await self._publish_frame(doc, frame)

    def _sync_camera(self, name: str, page_id: str) -> None:
        doc = self.docs.get(name) or {}
        page = page_by_id(doc, page_id) if doc else None   # a screen just deleted from the config has no doc
        active = bool(page and page.get("type") == "doorbell" and doc.get("enabled")
                      and getattr(self.ha, "camera_jpeg", None))
        task = self._camera_tasks.get(name)
        if not active:
            if task and not task.done():
                task.cancel()
            self._camera_tasks.pop(name, None)
            return
        if task and not task.done():
            return
        self._camera_tasks[name] = asyncio.create_task(self._camera_loop(name, page_id), name=f"doorbell-{name}")

    async def _camera_loop(self, name: str, page_id: str) -> None:
        """One JPEG at a time. On 1.0, on cmnd/<panel>/Image as ``<seq>\\n<bytes>``, the next frame after its
        frameAck or one second. On 2, in chunks on the voice link, which the frames share with speech and the
        screen's heartbeat: the next frame goes only after the screen acks this one (or P2_FRAME_ACK_TIMEOUT_S, for
        a lost ack), so the link never fills up with frames the screen has not drawn yet."""
        seq = 0
        try:
            while True:
                doc = self.docs.get(name)
                live = self.live.get(name) or {}
                if not doc or not doc.get("enabled") or live.get("page") != page_id:
                    return
                page = page_by_id(doc, page_id)
                if not page or page.get("type") != "doorbell":
                    return
                budget = P2_MAX_FRAME_BYTES if self._p2(name) is not None else MAX_FRAME_BYTES
                jpeg = await self._fetch_jpeg(str(page.get("camera") or ""), str(doc.get("board") or ""), budget)
                if jpeg is None:
                    await asyncio.sleep(1)
                    continue
                seq += 1
                payload = f"{seq}\n".encode() + jpeg
                ack = asyncio.Event()
                live["frame_seq"] = seq
                live["frame_wait"] = ack
                link = self._p2(name)
                if link is not None:
                    ok = await link.send(p2.msg_frame(seq, jpeg, P2_FRAME_CHUNK))
                    wait = P2_FRAME_ACK_TIMEOUT_S
                else:
                    ok = await self.bus.publish(wire.image_topic(doc["topic"]), payload)
                    wait = FRAME_INTERVAL_S
                if ok is False:
                    await asyncio.sleep(1)
                    continue
                try:
                    await asyncio.wait_for(ack.wait(), wait)
                except asyncio.TimeoutError:
                    if link is not None:
                        log.info("%s: no frameAck for camera frame %d in %.0f s; sending the next", name, seq, wait)
        except asyncio.CancelledError:
            raise
        finally:
            current = self.live.get(name)
            if current:
                current.pop("frame_wait", None)
                current.pop("frame_seq", None)

    async def _fetch_jpeg(self, entity: str, board: str = "", max_bytes: int = 0) -> bytes | None:
        fetch = getattr(self.ha, "camera_jpeg", None)
        if not entity or fetch is None:
            return None
        try:
            data = await fetch(entity)
        except Exception as e:  # noqa: BLE001 - a camera blip must not take the screen down
            log.warning("doorbell camera %s: %s", entity, e)
            return None
        if not isinstance(data, (bytes, bytearray)) or len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
            log.warning("doorbell camera %s did not return a JPEG", entity)
            return None
        raw = bytes(data)
        budget = (max_bytes or MAX_FRAME_BYTES) - 12
        if len(raw) <= budget and not _is_progressive_jpeg(raw):
            return raw
        fitted = await asyncio.to_thread(_fit_jpeg, raw, board, budget, MAX_FRAME_BYTES - 12)
        if fitted is None:
            log.warning("doorbell camera frame is %d bytes; the panel drops anything over 60KB", len(raw))
            return None
        return fitted


def _night_key(name: str) -> str:
    """The morning chip's dedupe key: the screen's name, or a hash of it when that would pass the 64 the API takes."""
    key = f"doorbell-night:{name}"
    if len(key) > 64:
        import hashlib
        key = "doorbell-night:" + hashlib.sha1(name.encode()).hexdigest()[:24]
    return key


def _house(root: Path) -> dict[str, Any]:
    """What the screens take from the voice config: the night (voice.yaml `night:`, 21:00 to 07:00 when unset) and
    the devices set never to break quiet (`quiet: always` in devices.yaml: a nightstand), with their screens."""
    import yaml

    from ..voice.config import DEVICES_FILE, VOICE_FILE, expand_env

    def read(path: Path) -> dict[str, Any]:
        try:
            data = yaml.safe_load(path.read_text()) if path.exists() else {}
        except (OSError, yaml.YAMLError) as e:
            log.warning("screens: %s: %s", path.name, e)
            return {}
        # ${TZ:-America/Los_Angeles} and the like, as the voice engine reads them
        return expand_env(data) if isinstance(data, dict) else {}

    from ..voice.sounds.wake import WakeSoundError, clock_minutes
    voice = read(Path(root) / VOICE_FILE)
    night = voice.get("night") or {}
    tz = str(voice.get("timezone") or "UTC")      # the house's, as the voice engine reads it
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("screens: voice.yaml timezone %r isn't known; using UTC", tz)
        tz = "UTC"
    try:   # as the voice engine reads it: an unquoted 22:30 is YAML's 1350 (base 60)
        a = clock_minutes(night.get("start", "21:00"), "night.start")
        b = clock_minutes(night.get("end", "07:00"), "night.end")
    except WakeSoundError as e:
        log.warning("screens: voice.yaml %s; using 21:00 to 07:00", e)
        a, b = 21 * 60, 7 * 60
    start, end = f"{a // 60:02d}:{a % 60:02d}", f"{b // 60:02d}:{b % 60:02d}"
    quiet: set[str] = set()
    for dev_name, dev in (read(Path(root) / DEVICES_FILE).get("devices") or {}).items():
        if isinstance(dev, dict) and str(dev.get("quiet") or "").strip().lower() == "always":
            # every name it goes by, as voice/config.py resolves them: its key, its voice_id, its screen
            quiet.update(str(v).strip() for v in (dev_name, dev.get("voice_id"), dev.get("screen")) if v)
    return {"night": (start, end), "night_min": (a, b), "quiet": quiet, "tz": tz}


def in_hours(minute: int, start: str, end: str) -> bool:
    """Is the minute of the day inside start..end (HH:MM, end not included)? Across midnight when end < start;
    the whole day when they are equal."""
    a = int(start[:2]) * 60 + int(start[3:5])
    b = int(end[:2]) * 60 + int(end[3:5])
    if a == b:
        return True
    return a <= minute < b if a < b else (minute >= a or minute < b)


_WEATHER_ICONS = {"clear-night": "weather-night", "cloudy": "weather-cloudy", "exceptional": "alert-circle-outline",
                  "fog": "weather-fog", "hail": "weather-hail", "lightning": "weather-lightning",
                  "lightning-rainy": "weather-lightning-rainy", "partlycloudy": "weather-partly-cloudy",
                  "pouring": "weather-pouring", "rainy": "weather-rainy", "snowy": "weather-snowy",
                  "snowy-rainy": "weather-snowy-rainy", "sunny": "weather-sunny", "windy": "weather-windy",
                  "windy-variant": "weather-windy-variant"}


def weather_now(state: dict[str, Any] | None) -> tuple[int, str]:
    """A weather entity's condition as an MDI index and its temperature as "54°F" (0 and "" when unknown)."""
    if not state or state.get("state") in (None, "unknown", "unavailable"):
        return 0, ""
    attrs = state.get("attributes") or {}
    icon = p2.icon_only(wire.glyph(_WEATHER_ICONS.get(str(state.get("state")), "")))
    temp = attrs.get("temperature")
    try:
        value = f"{round(float(temp))}{attrs.get('temperature_unit') or '°'}"
    except (TypeError, ValueError):
        value = ""
    return icon, value


class FrameResult:
    def __init__(self, frame: Any):
        self.page = frame.page_id
        self.messages = frame.messages
        self.note = frame.note


def _ann_dict(ann: Any) -> dict[str, Any]:
    return {"device": ann.device, "firmware": ann.firmware, "screen": ann.screen, "board": ann.board,
            "caps": sorted(ann.caps), "model": ann.model, "via": "1.0"}


def _hello_caps(msg: list[Any]) -> list[str]:
    """A protocol 2 hello's caps (`photo+layout+...`), sorted."""
    return sorted({c for c in str(msg[6]).split("+") if c}) if len(msg) > 6 and isinstance(msg[6], str) else []


def _hello_size(msg: list[Any]) -> str:
    """A protocol 2 hello's width and height as `WxH` ("" when it has none)."""
    if len(msg) > 5 and isinstance(msg[4], int) and isinstance(msg[5], int) and msg[4] > 0 and msg[5] > 0:
        return f"{msg[4]}x{msg[5]}"
    return ""


def _is_doorbell(doc: dict[str, Any], page_id: str | None) -> bool:
    page = page_by_id(doc, page_id or "")
    return bool(page and page["type"] == "doorbell")


def _item_action(page: dict[str, Any], entity: str) -> str:
    for it in page.get("items") or []:
        if it.get("entity") == entity:
            return it.get("action") or ""
    return ""


def _service_call(domain: str, entity: str, action: str, value: str, ha: Any) -> dict[str, Any] | None:
    st = ha(entity) or {"state": "off", "attributes": {}}
    if domain in ("light", "switch", "input_boolean") and action in ("button", "OnOff"):
        if action == "OnOff":
            turn_on = value == "1"
        else:
            turn_on = st.get("state") != "on"
        service = "turn_on" if turn_on else "turn_off"
        return {"domain": domain, "service": service, "entity": entity}
    if domain == "cover" and action in ("up", "down", "stop", "button", "positionSlider"):
        if action == "positionSlider":
            return {"domain": "cover", "service": "set_cover_position", "entity": entity,
                    "data": {"position": _clamp(value)}}
        service = {"up": "open_cover", "down": "close_cover", "stop": "stop_cover",
                   "button": "toggle"}.get(action, "")
        if action == "button":
            service = "close_cover" if st.get("state") == "open" else "open_cover"
        return {"domain": "cover", "service": service, "entity": entity}
    if domain == "light" and action == "brightnessSlider":
        pct = _clamp(value)
        return {"domain": "light", "service": "turn_on", "entity": entity,
                "data": {"brightness_pct": pct}}
    if domain == "climate" and action == "hvac_action":
        return {"domain": "climate", "service": "set_hvac_mode", "entity": entity, "data": {"hvac_mode": value}}
    if domain == "climate" and action == "tempUpd":
        return {"domain": "climate", "service": "set_temperature", "entity": entity,
                "data": {"temperature": _tenths(value)}}
    if domain == "climate" and action == "tempUpdHighLow" and "|" in value:
        high, _, low = value.partition("|")
        return {"domain": "climate", "service": "set_temperature", "entity": entity,
                "data": {"target_temp_high": _tenths(high), "target_temp_low": _tenths(low)}}
    if domain in ("button", "input_button") and action == "button":
        return {"domain": domain, "service": "press", "entity": entity}
    if domain == "scene" and action == "button":
        return {"domain": "scene", "service": "turn_on", "entity": entity}
    if domain == "script" and action == "button":
        return {"domain": "script", "service": "turn_on", "entity": entity}
    return None


def _clamp(value: str) -> int:
    try:
        return max(0, min(100, int(float(value))))
    except ValueError:
        return 0


def _tenths(value: str) -> float:
    try:
        return int(value) / 10
    except ValueError:
        return 0


def _rang(page: dict[str, Any], previous: str | None, current: str | None, now: datetime) -> bool:
    if not current or current == previous:
        return False
    if page["doorbell"].startswith("binary_sensor."):
        return previous in (None, "off", "unknown", "unavailable") and current == "on"
    if page["doorbell"].startswith("event."):
        try:
            stamp = datetime.fromisoformat(current.replace("Z", "+00:00"))
        except ValueError:
            return False
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=now.tzinfo)
        age = abs((now - stamp).total_seconds())
        return age < 120
    return False


MAX_FRAME_BYTES = 60 * 1024
_BOARD_SIZE = {"waveshare-7b": (1024, 600), "sunton-4.3": (800, 480), "crowpanel-7": (800, 480),
               "rpi-hdmi-1024x600": (1024, 600)}


def _is_progressive_jpeg(data: bytes) -> bool:
    """Walk JPEG markers to spot SOF2 (0xFFC2, progressive), which LVGL's TJpgDec cannot decode."""
    i = 2
    n = len(data)
    while i + 3 < n:
        if data[i] != 0xFF:
            return False
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            return False
        marker = data[i]
        i += 1
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0xDA:  # Start of Scan: image data follows
            return False
        if marker == 0xC2:  # SOF2 progressive
            return True
        if marker == 0xC0:  # SOF0 baseline
            return False
        if i + 2 > n:
            return False
        seg_len = (data[i] << 8) | data[i + 1]
        if seg_len < 2:
            return False
        i += seg_len
    return False


def _fit_jpeg(data: bytes, board: str, max_bytes: int, hard_max: int = 0) -> bytes | None:
    """Scale to the panel geometry and re-encode as baseline JPEG within max_bytes when Pillow is available. With
    hard_max, max_bytes is a target: when no quality reaches it, the smallest encoding within hard_max."""
    try:
        import io
        from PIL import Image
    except ImportError:
        return None
    w, h = _BOARD_SIZE.get(board, (800, 480))
    try:
        with Image.open(io.BytesIO(data)) as img:
            rgb = img.convert("RGB")
            rgb.thumbnail((w, h))
            smallest = b""
            for quality in (80, 65, 50, 38, 28, 20):
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=quality, progressive=False, optimize=True)
                out = buf.getvalue()
                if len(out) <= max_bytes:
                    return out
                if not smallest or len(out) < len(smallest):
                    smallest = out
    except Exception:  # noqa: BLE001
        return None
    return smallest if smallest and len(smallest) <= hard_max else None


def mqtt_configured() -> bool:
    """A broker is set (MQTT_HOST). On its own it starts nothing: each use has its own switch (D124)."""
    return bool(os.environ.get("MQTT_HOST"))


def _switch(name: str) -> bool:
    return str(os.environ.get(name) or "").strip().lower() in ("1", "on", "true", "yes")


def screens_mqtt_enabled() -> bool:
    """Protocol 1.0 screens over MQTT: MQTT_HOST and SCREENS_MQTT=on."""
    return mqtt_configured() and _switch("SCREENS_MQTT")


def ha_mqtt_enabled() -> bool:
    """Homespeak's devices to Home Assistant by MQTT discovery (#75, screens/ha_mqtt.py): MQTT_HOST and HA_MQTT=on."""
    return mqtt_configured() and _switch("HA_MQTT")


def screens_port() -> int:
    return int(os.environ.get("HOMESPEAK_SCREENS_PORT") or 8791)


async def serve() -> None:
    """Control API on localhost. MQTT and Home Assistant start only when their own env vars are set."""
    import signal

    from ..paths import config_dir
    from .service import Control

    engine = ScreenEngine(config_dir(), bus=NullBus())
    try:
        engine.load()
    except ScreenError as e:
        log.error("screen config: %s", e)
        raise SystemExit(2) from None
    control = Control(engine)
    runner = await control.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        await stop.wait()
    finally:
        await runner.cleanup()


# ---------------------------------------------------------------- recorder series

def _ts(value: Any) -> float | None:
    """A recorder timestamp: epoch seconds or milliseconds, or ISO text."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1000.0 if value > 1e11 else float(value)
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def bucket_means(samples: list[tuple[float, float]], start: float, end: float, points: int,
                 sample_s: float = 300.0) -> list[float | None]:
    """5-minute statistics (each `(start, mean)` covering `sample_s`) as `points` time-weighted means over
    [start, end); a bucket no sample overlaps is None (a gap)."""
    width = (end - start) / points
    sums = [0.0] * points
    weights = [0.0] * points
    for t0, value in samples:
        t1 = t0 + sample_s
        first = max(0, int((max(t0, start) - start) // width))
        for i in range(first, points):
            b0, b1 = start + i * width, start + (i + 1) * width
            if b0 >= t1:
                break
            overlap = min(t1, b1) - max(t0, b0)
            if overlap > 0:
                sums[i] += value * overlap
                weights[i] += overlap
    return [sums[i] / weights[i] if weights[i] else None for i in range(points)]


def bucket_steps(changes: list[tuple[float, float | None]], start: float, end: float,
                 points: int) -> list[float | None]:
    """State history (each `(time, value)` holds until the next; None is a non-number) as `points`
    time-weighted means over [start, end)."""
    segments = []
    for i, (t0, value) in enumerate(changes):
        t1 = changes[i + 1][0] if i + 1 < len(changes) else end
        if value is not None and t1 > t0:
            segments.append((t0, t1, value))
    out: list[float | None] = []
    width = (end - start) / points
    for i in range(points):
        b0, b1 = start + i * width, start + (i + 1) * width
        total = weight = 0.0
        for t0, t1, value in segments:
            overlap = min(t1, b1) - max(t0, b0)
            if overlap > 0:
                total += value * overlap
                weight += overlap
        out.append(total / weight if weight else None)
    return out


async def fetch_series(command: Callable[..., Awaitable[Any]], entity: str, window_s: int, points: int,
                       end: datetime) -> list[float | None]:
    """A sparkline's values from Home Assistant's recorder: 5-minute statistics (`recorder/statistics_during_period`,
    sensors with a state_class), else the state history (`history/history_during_period`)."""
    end_ts = end.timestamp()
    start_ts = end_ts - window_s
    start_iso = datetime.fromtimestamp(start_ts, timezone.utc).isoformat()
    end_iso = datetime.fromtimestamp(end_ts, timezone.utc).isoformat()
    stats = await command({"type": "recorder/statistics_during_period", "start_time": start_iso,
                           "end_time": end_iso, "statistic_ids": [entity], "period": "5minute",
                           "types": ["mean"]}, timeout=30.0)
    rows = (stats or {}).get(entity) if isinstance(stats, dict) else None
    samples = [(t, v) for t, v in ((_ts(r.get("start")), _num(r.get("mean"))) for r in rows or []
                                   if isinstance(r, dict)) if t is not None and v is not None]
    if samples:
        return bucket_means(samples, start_ts, end_ts, points)
    hist = await command({"type": "history/history_during_period", "start_time": start_iso, "end_time": end_iso,
                          "entity_ids": [entity], "minimal_response": True, "no_attributes": True,
                          "significant_changes_only": False}, timeout=30.0)
    rows = (hist or {}).get(entity) if isinstance(hist, dict) else None
    changes: list[tuple[float, float | None]] = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        t = _ts(r.get("lu") if "lu" in r else r.get("last_updated") or r.get("last_changed"))
        if t is None:
            continue
        changes.append((max(t, start_ts), _num(r.get("s") if "s" in r else r.get("state"))))
    return bucket_steps(sorted(changes, key=lambda c: c[0]), start_ts, end_ts, points)


def _loop_running() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True
