# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The voice server: device and screen WebSockets, sleep-sound files, and a small read-only web page."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import json
import logging
import os
import time
import weakref
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from aiohttp import WSCloseCode, WSMsgType, web

from . import protocol
from .auth import DeviceAuth, hash_token, new_token
from .brains.factory import BrainCache
from .config import Config, load_config
from .devices.hub import Hub
from .ha.entities import EntityFile, Exposure
from .ha.snapshot import Snapshot
from .screen_relay import ScreenRelay
from .services import Services, build_toolset
from .sounds.catalog import Catalog
from .sounds.controller import SoundController
from .timers.store import TimerStore
from .tools.web_search import OpenRouterSearcher
from .turnlog.cost import Prices
from .turnlog.retention import EVERY_S as TEXT_PURGE_EVERY_S, describe as describe_retention, purge_text
from .turnlog.store import WEB_SESSION_GAP_S, TurnLog

log = logging.getLogger("homespeak.voice")
REFUSAL_LOG_S = 60.0


class QuietBadRequests(logging.Filter):
    """aiohttp logs a full traceback when a client sends non-HTTP bytes on a kept-alive connection (the
    Arduino WebSocket library writes 'This is a webSocket client!' after a refused upgrade). One line is enough."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        if exc is not None and type(exc).__name__ in ("BadHttpMethod", "BadStatusLine", "BadHttpMessage"):
            record.msg = "%s (%s)" % (record.getMessage(), type(exc).__name__)
            record.args = None
            record.exc_info = None
            record.exc_text = None
            record.levelno, record.levelname = logging.INFO, "INFO"
        return True


def quiet_aiohttp_bad_requests() -> None:
    lg = logging.getLogger("aiohttp.server")
    if not any(isinstance(f, QuietBadRequests) for f in lg.filters):
        lg.addFilter(QuietBadRequests())
PING_S = 10.0
DEAD_S = 30.0
# A screen's replies can wait behind a doorbell frame on a weak Wi-Fi link (voice_dev: about 20 s for 40 KB), and the
# screen itself calls its link dead after 45 s of silence (homespeak-hardware core/link_liveness.h): longer here.
SCREEN_DEAD_S = 60.0
# Shutdown, within the supervisor's 10 s: mDNS and the Music Assistant players (2.5 s, together), then both servers
# at once: they stop listening, the links close (on_shutdown, 1.5 s), and aiohttp waits for handlers still running (a
# /media stream, a chat turn) twice SHUTDOWN_TIMEOUT_S at most (it waits, cancels, and waits again): 8 s at worst.
SHUTDOWN_CLOSE_S = 1.5       # s: links that do not answer the close by then are dropped
SHUTDOWN_TIMEOUT_S = 2.0     # s: aiohttp cancels handlers still running after this
SHUTDOWN_STEP_S = 2.5        # s: mDNS's goodbye and the Music Assistant players' (their own limit is 1.5 s)


class Server:
    def __init__(self, cfg: Config, services: Services, hub: Hub, turnlog: TurnLog, auth: DeviceAuth,
                 ha_client: Any = None):
        self.cfg = cfg
        self.services = services
        self.hub = hub
        self.turnlog = turnlog
        self.auth = auth
        self.sockets: weakref.WeakSet[web.WebSocketResponse] = weakref.WeakSet()   # closed on shutdown
        self.ha_client = ha_client
        self.started = time.time()
        self.entity_error = ""
        self.tls_pin = ""                 # sha256 of the TLS certificate, when TLS is on
        self._plain_logged: set[tuple[str, str]] = set()
        self._refusals: dict[tuple[str, str], float] = {}
        self._reload_lock = asyncio.Lock()
        self.reloaded_at: float | None = None
        from .firmware import FirmwareRelay
        self.firmware = FirmwareRelay(self._firmware_send)
        if hub is not None:
            hub.firmware = self.firmware
        self._sessions = None
        self.webchat = None               # webchat.WebChat: the page's chat with the agents (build() sets it)
        self.screen_relay = ScreenRelay   # protocol 2 frames to the screens process (tests swap it)
        self.pairing = None               # pairing.Pairing: /v1/pair and the paired devices' tokens (build() sets it)
        self.mdns = None                  # mdns.Advert (build() starts it)
        self._links: dict[str, set[web.WebSocketResponse]] = {}   # token id -> the links it opened (for revoke)
        # voice and screen names the last reload's config no longer has (a voice or display turned off, a device
        # removed): their links close and new ones get 404 at once, though the device's own entry waits for a
        # restart and its paired token stays for when it is turned on again (#221)
        self.voices_off: set[str] = set()
        self.screens_off: set[str] = set()
        self._snap: tuple[float, Snapshot] | None = None   # the last registry snapshot read from HA, and when

    # ---------------------------------------------------------------- Home Assistant's registries
    async def ha_snapshot(self, max_age_s: float = 30.0) -> tuple[Snapshot, str]:
        """Areas, devices, entities and states: read from HA now (at most every `max_age_s`) and saved for the
        next start; the saved one when HA can't be reached. Returns the snapshot and where it came from
        ("ha", "saved" or "none")."""
        now = time.monotonic()
        if self._snap is not None and now - self._snap[0] < max_age_s:
            return self._snap[1], "ha"
        ha = self.ha_client
        if ha is not None and getattr(ha, "connected", False) and hasattr(ha, "snapshot"):
            try:
                snap = await asyncio.wait_for(ha.snapshot(), 30)
                self._snap = (now, snap)
                try:
                    snap.save(self.cfg.data_dir / "ha_snapshot.json")
                except OSError as e:
                    log.warning("saving the HA snapshot: %s", e)
                return snap, "ha"
            except Exception as e:  # noqa: BLE001 - the saved one below
                log.warning("HA registries: %s", e)
        p = Path(self.cfg.data_dir) / "ha_snapshot.json"
        if p.exists():
            try:
                return Snapshot.load(p), "saved"
            except (OSError, ValueError) as e:
                log.warning("saved HA snapshot: %s", e)
        return Snapshot(), "none"

    async def reload_entities(self, cfg: Config, force: bool = False) -> dict[str, Any] | None:
        """entities.yaml again (the Voice access page saved it): what voice can see changes between turns, with no
        restart. Unchanged text does nothing; a broken file keeps the last good one and says why. None when this
        server has no entity file to reload (tests)."""
        old = getattr(self.services, "exposure", None)
        old_file = getattr(old, "file", None)
        if old_file is None or not hasattr(self.services, "set_exposure"):
            return None
        try:
            text = Path(cfg.entities_path).read_text()
        except OSError as e:
            self.entity_error = f"{Path(cfg.entities_path).name}: {e}"
            return {"ok": False, "error": self.entity_error}
        if not force and hashlib.sha256(text.encode()).hexdigest()[:12] == old_file.text_hash:
            return {"ok": True, "changed": False, "entities": len(old.entities)}
        snap, source = await self.ha_snapshot(max_age_s=0 if force else 30.0)
        exposure, err = load_exposure(cfg, snap, last_good=old)
        self.services.set_exposure(exposure)
        self.entity_error = err
        if err:
            log.warning("entity file: %s", err)
        track = getattr(self.ha_client, "track", None)
        if track is not None:
            await track(set(exposure.entities) | cfg.features.entity_ids())
        log.info("entities reloaded: %d for voice (HA registries from %s)", len(exposure.entities), source)
        return {"ok": exposure is not old, "changed": True, "entities": len(exposure.entities), "error": err}

    # ---------------------------------------------------------------- reload (Homespeak core, no redeploy)
    def busy(self, rings: bool = True) -> list[str]:
        """Devices with a turn under way (a conversation, an alert turn) and, unless `rings` is off, devices with a
        timer or alarm ringing, even between its alert turns or with no device linked (a restart must not cut a
        ring off; a reload carries rings on, so it waits only for turns)."""
        out = {n for n, s in self.hub.satellites.items() if s.turn is not None}
        if rings:
            out |= {t.device for t in self.services.timers.ringing()}
        return sorted(out)

    async def reload(self, new: Config, idle_poll_s: float = 0.25) -> dict[str, Any]:
        """Take the agents, brains, each device's agent and the people from `new`, between turns: wait while any device has a
        turn under way, then swap them in and forget the brains made so far. Never restarts anything, so links,
        timers and ringing alarms carry on. What can't change this way (devices added or removed, a room or a
        paired screen) is reported as needing a restart of the voice engine."""
        async with self._reload_lock:
            waited = time.monotonic()
            while self.busy(rings=False):
                await asyncio.sleep(idle_poll_s)
            old_devs = {n: (d.room, d.screen) for n, d in self.cfg.devices.items()}
            new_devs = {n: (d.room, d.screen) for n, d in new.devices.items()}
            restart = sorted(n for n in set(old_devs) | set(new_devs) if old_devs.get(n) != new_devs.get(n))
            # Additions apply now (a device just paired must be able to connect): a new device, a new screen name.
            # So does a device's paired screen, given, changed or taken away (#222): the screens it concerns take
            # their new voice device below. A room change and a removed device still need a restart.
            for n in list(restart):
                if n not in old_devs:
                    self.cfg.devices[n] = new.devices[n]
                    restart.remove(n)
                    continue
                # a removed device (it waits for the restart, and can't link meanwhile) gives its screen up now
                self.cfg.devices[n].screen = new.devices[n].screen if n in new_devs else None
                if n in new_devs and old_devs[n][0] == new_devs[n][0]:
                    restart.remove(n)
            for n, d in new.devices.items():                 # what a reply calls it: no restart needed
                if n in self.cfg.devices:
                    self.cfg.devices[n].label = d.label
            # Each screen's voice device, from the devices as they are now. A screen the config no longer has keeps
            # its name until a restart, with no voice device unless one still lists it (and can't link, below).
            before = dict(self.cfg.screens)
            voices_off = set(self.cfg.devices) - set(new.devices)
            screens_off = set(before) - set(new.screens)
            owners = {scr: "" for scr in set(before) | set(new.screens)}
            for n, d in self.cfg.devices.items():
                if d.screen and not owners.get(d.screen):
                    owners[d.screen] = n
            for scr, sat in new.screens.items():             # two claim it (one waits for a restart): the new config's
                dev = self.cfg.device(sat) if sat else None
                if dev is not None and dev.screen == scr:
                    owners[scr] = sat
            self.cfg.screens.clear()
            self.cfg.screens.update(owners)
            repaired = sorted(scr for scr in owners if scr in before and (before[scr] or "") != owners[scr])
            self.voices_off, self.screens_off = voices_off, screens_off
            self.cfg.screen_areas = dict(new.screen_areas)   # only where alerts go by area: safe to apply now
            self.cfg.agents = new.agents
            self.cfg.brains, self.cfg.brain, self.cfg.fallback_brain = new.brains, new.brain, new.fallback_brain
            for name, dev in self.cfg.devices.items():
                dev.agent = new.agents.devices.get(name)
                if name in new.devices:
                    dev.wake_sound = new.devices[name].wake_sound
                    dev.wake_priority = new.devices[name].wake_priority
                    dev.wake_bias_db = new.devices[name].wake_bias_db
                    dev.earshot = new.devices[name].earshot
                    if dev.off != new.devices[name].off:
                        dev.off = new.devices[name].off
                        await self.hub.apply_off(name)
            self.cfg.night = new.night
            self.cfg.bug_reports = new.bug_reports
            n = (self.turnlog.set_prices(Prices.from_config(new.raw.get("costs")))    # a changed price list
                 if self.turnlog is not None else 0)
            if n:
                log.info("turn log: priced %d turns again", n)
            entities = await self.reload_entities(new)
            # who is who (people.yaml or phones: people:, saved on the People page): the services share this object
            self.cfg.features.phones = new.features.phones
            self.cfg.features.mcp = new.features.mcp        # MCP servers and allow lists (#84): from the next turn
            if getattr(self.services, "mcp", None) is not None:
                self.services.mcp.warm()
            clear = getattr(self.hub.brain_factory, "clear", None)
            if clear:
                clear()
            self.reloaded_at = time.time()
            try:
                await self.prune_tokens(new)        # a replaced board's token goes first: its link closes with 4004
            finally:
                await self._close_off_links(voices_off, screens_off)   # then every one off still linked (4006)
            paired = getattr(self.hub, "screen_paired", None)
            for scr in repaired:
                log.info("screen %s: paired with %s now", scr, self.cfg.screens.get(scr) or "no voice device")
                if paired:
                    await paired(scr)
            push = getattr(self.hub, "push_config", None)
            if push:
                await push()          # a wake sound changed on the Devices page reaches the device now
            log.info("reloaded: agent %s, device agents %s%s", new.agents.default, new.agents.devices or "{}",
                     f"; needs a restart for devices {restart}" if restart else "")
            out = {"ok": True, "agent": new.agents.default, "device_agents": new.agents.devices,
                   "waited_s": round(time.monotonic() - waited, 2), "restart_needed_for": restart}
            if entities is not None:
                out["entities"] = entities
            return out

    @staticmethod
    def _caps_status(sat: Any) -> dict[str, Any]:
        """A linked device's protocol and hello caps (core/capabilities.py); nothing for one that isn't linked."""
        if sat is None or not isinstance(getattr(sat, "caps", None), dict):
            return {}
        proto = getattr(sat, "proto", None)
        return {"proto": f"{proto[0]}.{proto[1]}" if proto else "1.0", "caps": dict(sat.caps)}

    def status(self) -> dict[str, Any]:
        """For Homespeak core's pages: who is connected and which agent answers each device. A device's `busy` is a
        turn under way ("Talking now" on the Devices page), not a ring."""
        talking = set(self.busy(rings=False))
        links = getattr(self.hub, "links", None)        # a partial hub (tests) has no link watch
        return {"agent": self.cfg.agents.default, "device_agents": self.cfg.agents.devices,
                "agents": sorted(self.cfg.agents.agents), "brain": self.cfg.brain, "brains": sorted(self.cfg.brains),
                "devices": {n: {"room": d.room, "screen": d.screen,
                                "agent": self.cfg.agents.for_device(n).name,
                                "connected": n in self.hub.satellites,
                                "secure": bool(getattr(self.hub.satellites.get(n), "secure", False)),
                                "fw": getattr(self.hub.satellites.get(n), "fw", "") or "",
                                "board": getattr(self.hub.satellites.get(n), "board", "") or "",
                                "variant": getattr(self.hub.satellites.get(n), "variant", "") or "",
                                **self._caps_status(self.hub.satellites.get(n)),
                                "diag": dict(getattr(self.hub.satellites.get(n), "diag", None) or {}),
                                "links": links.status(n) if links is not None else {},
                                "busy": n in talking,
                                "test_mode_until": (self.hub.test_mode_until(n)
                                                    if hasattr(self.hub, "test_mode_until") else 0.0)}
                            for n, d in self.cfg.devices.items()},
                "screens": sorted(self.hub.screens), "ha": bool(self.services.ha.connected),
                "ha_version": str(getattr(self.ha_client, "version", "") or ""),
                "entities": len(self.services.exposure.entities), "entity_error": self.entity_error,
                "tls_pin": self.tls_pin, "uptime_s": round(time.time() - self.started),
                "firmware": self.firmware_status(),
                "reloaded_at": self.reloaded_at}

    async def _firmware_send(self, kind: str, name: str, m: dict[str, Any]) -> bool:
        link = self.hub.screens.get(name) if kind == "screen" else self.hub.satellites.get(name)
        if link is None:
            return False
        t = m.pop("t")
        return bool(await link.send(protocol.msg(t, **m)))

    def firmware_status(self) -> dict[str, Any]:
        """For core (core/firmware_updates.py): the offers, what each device said of its firmware, and why each
        connected device couldn't take an update now."""
        from .firmware import blocker
        try:
            now = self.services.now()
            blockers = {**{f"voice {n}": blocker(self.hub, "voice", n, now) for n in self.hub.satellites},
                        **{f"screen {n}": blocker(self.hub, "screen", n, now) for n in self.hub.screens}}
        except AttributeError:       # a partial server (tests): no devices to say anything about
            blockers = {}
        return {**self.firmware.status(), "blockers": blockers}

    async def firmware_file(self, req: web.Request) -> web.StreamResponse:
        """`/v1/firmware/<offer>.bin`: the image of an offer, to the device it was offered to (its own token), over
        TLS only, while the offer stands (voice/firmware.py)."""
        o = self.firmware.for_download(req.match_info["oid"])
        if o is None:
            raise web.HTTPNotFound()
        if not req.secure:
            return self._refuse(req, "firmware", o.device, 403, "firmware over https only")
        if self.auth.identify(o.device, req.headers.get("Authorization"), req.remote or "") is None:
            return self._refuse(req, "firmware", o.device, 401, "bad device token")
        log.info("firmware: %s %s downloading %s", o.kind, o.device, o.version)
        return web.FileResponse(o.path, headers={"Content-Type": "application/octet-stream",
                                                 "Content-Length": str(o.size)})

    def _refuse(self, req: web.Request, kind: str, name: str, status: int, reason: str) -> web.Response:
        """Refuse a websocket upgrade: one log line per device and reason per minute (devices retry every few
        seconds), and close the connection so the device's next bytes are not parsed as a new request."""
        now = time.monotonic()
        key = (f"{kind} {name}", reason)
        if now - self._refusals.get(key, -REFUSAL_LOG_S) >= REFUSAL_LOG_S:
            self._refusals[key] = now
            log.warning("%s %r from %s refused: %s", kind, name, req.remote, reason)
        resp = web.Response(status=status, text=reason)
        resp.force_close()
        return resp

    def _note_link(self, kind: str, name: str, req: web.Request) -> None:
        """During the move to wss:// (#19): say once per link which clients are still on plain ws://."""
        if req.secure or not self.cfg.tls.enabled:
            return
        if (kind, name) not in self._plain_logged:
            self._plain_logged.add((kind, name))
            log.warning("%s %s is on plain ws://; move it to wss://<host>:%d with the certificate pin", kind, name,
                        self.cfg.tls.port)

    async def _refused(self, ws: web.WebSocketResponse, name: str, e: protocol.Refused) -> None:
        log.warning("%s: closing the link: %s", name, e.reason)
        await ws.close(code=e.code, message=e.reason.encode())

    # ---------------------------------------------------------------- websockets
    def _hold_link(self, tid: str, ws: web.WebSocketResponse) -> None:
        self._links.setdefault(tid, set()).add(ws)

    def _token_live(self, tid: str) -> bool:
        """Is the token that opened a link still valid (a revoke may land while the link is being set up)?"""
        if tid.startswith("paired:") and self.pairing is not None:
            return tid[7:] in self.pairing.store.records
        return True

    async def _open_link(self, req: web.Request, tid: str, ws: web.WebSocketResponse) -> bool:
        """Prepare a device's link, registered under its token first, so a revoke during the upgrade still finds
        it; a token revoked meanwhile closes the link at once (4004)."""
        self._hold_link(tid, ws)
        try:
            await ws.prepare(req)
        except BaseException:
            self._release_link(tid, ws)
            raise
        if not self._token_live(tid) or ws.closed:
            self._release_link(tid, ws)
            if not ws.closed:
                await ws.close(code=4004, message=b"device token revoked")
            return False
        return True

    def _release_link(self, tid: str, ws: web.WebSocketResponse) -> None:
        links = self._links.get(tid)
        if links is not None:
            links.discard(ws)
            if not links:
                del self._links[tid]

    async def drop_links(self, tid: str, reason: str = "device token revoked") -> int:
        """Close every link a token opened (it was revoked): 4004 and the reason."""
        links = list(self._links.pop(tid, ()))
        for ws in links:
            try:
                await ws.close(code=4004, message=reason.encode())
            except Exception:  # noqa: BLE001
                pass
        return len(links)

    async def device_ws(self, req: web.Request) -> web.StreamResponse:
        name = req.query.get("name", "")
        tid = self.auth.identify(name, req.headers.get("Authorization"), req.remote or "")
        if tid is None:
            return self._refuse(req, "satellite", name, 401, "bad device token")
        if not self.cfg.device(name) or name in self.voices_off:
            return self._refuse(req, "satellite", name, 404, "unknown device")
        if not self.hub.links.allow(name):
            # two devices on one token take the link from each other as fast as they retry (#24): a few links a
            # minute per device, then 429 until the oldest is a minute old (the Devices page says so)
            return self._refuse(req, "satellite", name, 429, "too many reconnects; try again in a minute")
        ws = web.WebSocketResponse(heartbeat=None, max_msg_size=1 << 20)
        self.sockets.add(ws)
        if not await self._open_link(req, tid, ws):
            return ws
        if name in self.voices_off:            # turned off while the link was being set up
            self._release_link(tid, ws)
            await ws.close(code=4006, message=b"turned off in Homespeak")
            return ws
        sat = await self.hub.satellite_connected(name, ws, req.remote or "")
        sat.secure = req.secure
        # a device downloads sounds from the origin it connected to (protocol 1.8): over the same pinned TLS on wss://
        self.services.sounds.set_base(name, f"{'https' if req.secure else 'http'}://{req.host}")
        if self.services.media is not None:
            self.services.media.set_base(name, media_base(req, self.cfg), req.remote or "")
        log.info("satellite %s connected (%s)", name, "wss" if req.secure else "ws")
        self._note_link("satellite", name, req)
        pinger = asyncio.create_task(self._pinger(ws, lambda: sat.last_seen))
        try:
            async for m in ws:
                if m.type == WSMsgType.TEXT:
                    try:
                        await self.hub.satellite_message(sat, protocol.parse(m.data))
                    except protocol.ProtocolError as e:
                        log.warning("%s: %s", name, e)
                elif m.type == WSMsgType.BINARY:
                    sat.last_seen = time.monotonic()
                    try:
                        fr = protocol.unpack_audio(m.data)
                    except protocol.ProtocolError:
                        continue
                    if fr.kind == protocol.KIND_MIC:
                        self.hub.satellite_audio(sat, fr.turn, fr.pcm)
                elif m.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
        except protocol.Refused as e:
            await self._refused(ws, name, e)
        finally:
            pinger.cancel()
            self._release_link(tid, ws)
            await self.hub.satellite_disconnected(sat)
            log.info("satellite %s disconnected", name)
        return ws

    async def screen_ws(self, req: web.Request) -> web.StreamResponse:
        name = req.query.get("name", "")
        tid = self.auth.identify(name, req.headers.get("Authorization"), req.remote or "")
        if tid is None:
            return self._refuse(req, "screen", name, 401, "bad device token")
        if name not in self.cfg.screens or name in self.screens_off:
            return self._refuse(req, "screen", name, 404, "unknown screen")
        ws = web.WebSocketResponse(heartbeat=None)
        self.sockets.add(ws)
        if not await self._open_link(req, tid, ws):
            return ws
        if name in self.screens_off:           # turned off while the link was being set up
            self._release_link(tid, ws)
            await ws.close(code=4006, message=b"turned off in Homespeak")
            return ws
        scr = await self.hub.screen_connected(name, ws)
        scr.secure = req.secure
        self._note_link("screen", name, req)
        seen = {"t": time.monotonic()}
        pinger = asyncio.create_task(self._pinger(ws, lambda: seen["t"], SCREEN_DEAD_S))
        relay = None
        try:
            async for m in ws:
                if m.type == WSMsgType.TEXT:
                    seen["t"] = time.monotonic()
                    try:
                        await self.hub.screen_message(scr, protocol.parse(m.data))
                    except protocol.ProtocolError as e:
                        log.warning("%s: %s", name, e)
                elif m.type == WSMsgType.BINARY:
                    # protocol 2 for the screens process; the voice side does not read it
                    seen["t"] = time.monotonic()
                    if relay is None:
                        relay = self.screen_relay(name, ws.send_bytes)
                    await relay.from_screen(m.data)
                elif m.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
        except protocol.Refused as e:
            await self._refused(ws, name, e)
        finally:
            pinger.cancel()
            self._release_link(tid, ws)
            if relay is not None:
                await relay.close()
            self.hub.screen_disconnected(scr)
        return ws

    async def pair_ws(self, req: web.Request) -> web.StreamResponse:
        """`/v1/pair`: a device with no token asks to pair (voice/pairing.py, docs/protocol.md#pairing). Over wss://
        only (refused on ws://, and so with TLS off): the token comes back down this link."""
        from .mdns import short_pin
        from .pairing import HELLO_TIMEOUT_S, Approved, PairRefused, parse_hello
        ip = req.remote or ""
        if self.pairing is None:
            return self._refuse(req, "pair", ip, 404, "pairing is off")
        if not req.secure:      # the token comes back down this link: never in clear, TLS off or not
            return self._refuse(req, "pair", ip, 403, f"pair over wss://<host>:{self.cfg.tls.port or 8766} only")
        why = self.pairing.admit(ip)
        if why:
            return self._refuse(req, "pair", ip, 429, why)
        ws = web.WebSocketResponse(heartbeat=None, max_msg_size=4096)
        self.sockets.add(ws)
        await ws.prepare(req)
        pr = None
        try:
            try:
                m = await ws.receive(timeout=HELLO_TIMEOUT_S)
            except asyncio.TimeoutError:
                raise PairRefused("hello must come first", 4002) from None
            if m.type != WSMsgType.TEXT:
                raise PairRefused("hello must come first", 4002)
            try:
                msg = protocol.parse(m.data)
            except protocol.ProtocolError:
                raise PairRefused("hello must come first", 4002) from None
            if msg.get("t") != "hello":
                raise PairRefused("hello must come first", 4002)
            major = ((msg.get("proto") or {}).get("major") if isinstance(msg.get("proto"), dict) else None)
            if major is not None and major != protocol.PROTO["major"]:
                raise PairRefused(f"protocol {major}.x not supported; server speaks "
                                  f"{protocol.PROTO['major']}.{protocol.PROTO['minor']}", 4001)
            hello = parse_hello(msg)
            pr = self.pairing.open(hello, ip)
            log.info("pairing: %s (%s, hw %s, fw %s) from %s is waiting for approval on the Devices page",
                     pr.name, pr.kind, pr.hw, pr.fw or "?", ip)
            await ws.send_str(protocol.msg("pair.code", code=pr.code, id=pr.id,
                                           expires_in=round(pr.expires - self.pairing.clock()),
                                           pin=short_pin(self.tls_pin) or None, proto=protocol.PROTO))
            seen = {"t": time.monotonic()}

            async def read() -> None:
                async for m in ws:
                    seen["t"] = time.monotonic()
                    if m.type == WSMsgType.TEXT:
                        try:
                            if protocol.parse(m.data).get("t") == "ping":
                                await ws.send_str(protocol.msg("pong"))
                        except protocol.ProtocolError:
                            pass
                    elif m.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                        return

            reader = asyncio.create_task(read())
            pinger = asyncio.create_task(self._pinger(ws, lambda: seen["t"]))
            try:
                left = max(0.0, pr.expires - self.pairing.clock())
                done, _ = await asyncio.wait({reader, pr.result}, timeout=left,
                                             return_when=asyncio.FIRST_COMPLETED)
            finally:
                pinger.cancel()
            gone = reader in done
            if not gone:            # stop reading before closing, or the close handshake has two readers
                reader.cancel()
                try:
                    await reader
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            outcome = pr.result.result() if pr.result.done() else ("gone" if gone else "expired")
            if isinstance(outcome, Approved):
                rec = outcome.record
                try:
                    await ws.send_str(protocol.msg("pair.ok", token=outcome.token, device=rec.device,
                                                   voice=rec.voice or None, screen=rec.screen or None,
                                                   pin=self.tls_pin or None))
                except Exception as e:  # noqa: BLE001 - the device never got it: take it back
                    self.pairing.store.revoke(rec.id)
                    log.warning("pairing: %s left before its token was sent (%s); token withdrawn", pr.name, e)
                else:               # sent: the device has it, whatever happens to the close
                    log.info("pairing: %s paired as %s by %s", pr.name, rec.device, rec.created_by)
                    try:
                        await ws.close(code=1000, message=b"paired")
                    except Exception:  # noqa: BLE001
                        pass
            elif outcome == "rejected":
                await ws.send_str(protocol.msg("pair.rejected"))
                await ws.close(code=4010, message=b"pairing rejected")
                log.info("pairing: %s from %s rejected", pr.name, ip)
            elif outcome in ("expired", "replaced"):
                await ws.send_str(protocol.msg("pair.expired"))
                await ws.close(code=4011, message=f"pairing request {outcome}".encode())
                log.info("pairing: %s from %s %s", pr.name, ip, outcome)
        except PairRefused as e:
            log.warning("pairing from %s refused: %s", ip, e.reason)
            if not ws.closed:
                try:
                    await ws.send_str(protocol.msg("pair.refused", reason=e.reason))
                except Exception:  # noqa: BLE001
                    pass
                await ws.close(code=e.code, message=e.reason.encode()[:123])
        finally:
            if pr is not None:
                self.pairing.drop(pr)
        return ws

    def slot_users(self, voice: str, screen: str, hw: str = "", also: tuple[str, ...] = ()) -> dict[str, Any]:
        """Who already holds these names: a `DEVICE_TOKENS` entry (can't be revoked from the page) and paired tokens
        of other hardware (the same hardware pairing again replaces its own). `also` are the names the device's slots
        had before this pairing moves them to the hardware id: whoever held them is displaced too."""
        names = {n for n in (voice, screen, *also) if n}
        env = sorted(n for n in names if n in self.auth.hashes)
        paired = [r.public() for r in self.pairing.store.records.values()
                  if r.names() & names and not (hw and r.hw == hw)]
        return {"env": env, "paired": paired}

    async def approve_pair(self, rid: str, code: str, device: str, voice: str, screen: str, by: str,
                           replace: bool = False, also: tuple[str, ...] = ()):
        """Approve a pending request (control API, from the Devices page). Pairing the same hardware again
        replaces its earlier token. A name another device already uses is refused (SlotInUse) unless `replace`,
        which revokes that device's token first; a `DEVICE_TOKENS` name is always refused."""
        from .pairing import SlotInUse
        req = self.pairing.get(rid)
        if req is None:
            raise KeyError(rid)
        users = self.slot_users(voice, screen, req.hw, also)
        if users["env"]:
            raise SlotInUse(f"{', '.join(users['env'])} uses a DEVICE_TOKENS token; take it out of DEVICE_TOKENS "
                            "before pairing another device under that name", users)
        if users["paired"] and not replace:
            raise SlotInUse("another paired device already uses " + ", ".join(sorted(
                {n for u in users["paired"] for n in (u["voice"], u["screen"]) if n in (voice, screen, *also)})),
                users)
        self.pairing.check(rid, code, voice, screen)        # wrong code etc. before revoking anything
        for u in users["paired"]:
            await self.revoke_tokens(tid=u["id"])
        replaced = self.pairing.store.replaced_by_hw(req.hw)
        rec = self.pairing.approve(rid, code, device, voice, screen, by)
        for tid in replaced:
            await self.drop_links(f"paired:{tid}", "paired again")
        return rec

    async def _close_off_links(self, voices: set[str], screens: set[str]) -> None:
        """A voice or screen turned off: a link it still has closes (4006); it reconnects as usual and gets 404
        until it is turned on again. Never 4004 or 401: the device keeps its token (#221)."""
        for kind, names, links in (("satellite", voices, getattr(self.hub, "satellites", {})),
                                   ("screen", screens, getattr(self.hub, "screens", {}))):
            for n in sorted(names):
                link = getattr(links.get(n), "link", None)
                if link is None:
                    continue
                log.info("%s %s: turned off in the config; closing its link", kind, n)
                try:
                    await link.close(code=4006, message=b"turned off in Homespeak")
                except Exception:  # noqa: BLE001
                    pass

    async def prune_tokens(self, cfg: Config) -> list[str]:
        """Paired tokens whose device was deleted go (and their links close); one whose device only turned its
        voice or display off stays (#221)."""
        if self.pairing is None:
            return []
        gone = self.pairing.store.prune(set(cfg.devices), set(cfg.screens), cfg.device_keys, cfg.voice_owners,
                                        cfg.screen_owners)
        for r in gone:
            await self.drop_links(f"paired:{r.id}", "device removed")
            log.info("device token %s (%s) revoked: the device is no longer in the config", r.id, r.device)
        return [r.id for r in gone]

    async def revoke_tokens(self, tid: str | None = None, device: str | None = None) -> list[str]:
        """Revoke one paired token or all of a device's, and close the links they opened."""
        store = self.pairing.store
        gone = [store.revoke(tid)] if tid else store.revoke_device(device or "")
        ids = [r.id for r in gone if r is not None]
        for i in ids:
            n = await self.drop_links(f"paired:{i}")
            log.info("device token %s revoked; %d link(s) closed", i, n)
        return ids

    async def _pinger(self, ws: web.WebSocketResponse, last_seen, dead_s: float = 0.0) -> None:
        dead_s = dead_s or DEAD_S
        while not ws.closed:
            await asyncio.sleep(PING_S)
            if time.monotonic() - last_seen() > dead_s:
                log.info("link dead (no traffic for %.0f s)", dead_s)
                await ws.close()
                return
            try:
                await ws.send_str(protocol.msg("ping"))
            except Exception:  # noqa: BLE001
                return

    # ---------------------------------------------------------------- http
    async def sound_file(self, req: web.Request) -> web.StreamResponse:
        sid = req.match_info["sid"]
        if sid not in self.services.catalog.sounds:
            raise web.HTTPNotFound()
        p = self.services.catalog.nsnd_path(sid)
        if not p.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(p, headers={"Content-Type": "application/octet-stream"})

    async def media_stream(self, req: web.Request) -> web.StreamResponse:
        if self.services.media is None:
            raise web.HTTPNotFound()
        return await self.services.media.relay.handle(req)

    async def health(self, req: web.Request) -> web.Response:
        return web.json_response({
            "ok": True, "uptime_s": round(time.time() - self.started), "brain": self.cfg.brain,
            "agent": self.cfg.agents.default, "device_agents": self.cfg.agents.devices,     # #27
            "ha": bool(self.services.ha.connected), "satellites": sorted(self.hub.satellites),
            "screens": sorted(self.hub.screens), "entities": len(self.services.exposure.entities),
            "entity_error": self.entity_error, "proto": protocol.PROTO,
            "tls": ({"port": self.cfg.tls.port, "pin": self.tls_pin, "plain": self.cfg.tls.plain,
                     # links still on ws://: when this is empty for good, set VOICE_PLAIN=false
                     "plain_links": sorted([*(n for n, s in self.hub.satellites.items() if not s.secure),
                                            *(n for n, s in self.hub.screens.items() if not s.secure)])}
                    if self.cfg.tls.enabled else None)})

    async def tls_cert(self, req: web.Request) -> web.Response:
        """The certificate (public) for provisioning a client that wants it as its trust anchor. Fetched over a
        network an attacker could touch, so compare its pin with the one in the server log before trusting it."""
        if not self.cfg.tls.enabled or not self.cfg.tls.cert or not self.cfg.tls.cert.exists():
            raise web.HTTPNotFound()
        return web.Response(body=self.cfg.tls.cert.read_bytes(), content_type="application/x-pem-file")

    async def api_turns(self, req: web.Request) -> web.Response:
        """The turns, newest first, as a list (filters and paging: turnlog/api.py; ?limit= up to 1000, ?offset=).
        X-Total-Count is how many match; X-Next-Offset, when there are more."""
        from .turnlog import api as turns_api
        try:
            page = turns_api.turns_page(self.turnlog, req.query)
        except ValueError as e:
            return turns_api.bad_request(e)
        headers = {"X-Total-Count": str(page["total"])}
        if page["next_offset"] is not None:
            headers["X-Next-Offset"] = str(page["next_offset"])
        return web.json_response(page["turns"], headers=headers)

    async def api_turns_export(self, req: web.Request) -> web.StreamResponse:
        """Every matching turn as JSON lines, oldest first (the same filters; source=all for evals too)."""
        from .turnlog import api as turns_api
        return await turns_api.export(req, self.turnlog)

    async def api_timer_history(self, req: web.Request) -> web.Response:
        """What happened to timers, alarms and reminders (set, rang, stopped, cancelled...), newest first."""
        from .turnlog import api as turns_api
        try:
            return web.json_response(turns_api.timers_page(self.turnlog, req.query))
        except ValueError as e:
            return turns_api.bad_request(e)

    async def api_timers(self, req: web.Request) -> web.Response:
        """Every device's timers, with the server's clock, so a page or script can show countdowns."""
        out: dict[str, list] = {}
        for t in self.services.timers.list(req.query.get("device") or None):
            out.setdefault(t.device, []).append({**t.public(), "remaining_s": round(t.remaining(self.services.now()), 1)})
        return web.json_response({"server_time": self.services.now(), "timers": out})

    async def api_timers_clear(self, req: web.Request) -> web.Response:
        """Cancel a device's timers (or every device's), ringing or not. For test runs that must clean up."""
        dev = req.query.get("device") or None
        gone = [t for t in self.services.timers.list(dev)]
        for t in gone:
            await self.services.timers.cancel(t.id)
        return web.json_response({"cancelled": [t.id for t in gone]})

    async def api_rate(self, req: web.Request) -> web.Response:
        tid = req.match_info["tid"]
        data = await req.post()
        rating = data.get("rating")
        self.turnlog.rate(tid, int(rating) if rating not in (None, "") else None, data.get("note"))
        raise web.HTTPSeeOther("/")

    async def turn_audio(self, req: web.Request) -> web.StreamResponse:
        name = req.match_info["name"]
        if "/" in name or ".." in name or not name.endswith(".wav") or not self.turnlog.audio_dir:
            raise web.HTTPNotFound()
        p = self.turnlog.audio_dir / name
        if not p.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(p)

    async def index(self, req: web.Request) -> web.Response:
        e = html.escape
        rows = []

        def who(sp: dict) -> str:
            """Speaker recognition's answer (#14): the name and score, or the closest and why not. A web turn with a
            signed-in person (D56) says who it was taken as and how first: "jordan sign-in; voice ? jordan 0.52 low_score"."""
            if not sp:
                return ""
            voice = ""
            if sp.get("person"):
                voice = f"{sp['person']} {sp.get('score', 0):.2f}"
            elif sp.get("reason"):
                voice = f"? {sp.get('best') or ''} {sp.get('score', 0):.2f} {sp.get('reason', '')}".replace("  ", " ")
            if sp.get("signed_in"):
                head = f"{sp.get('as') or 'nobody'} {sp.get('via')}"
                if sp.get("via") == "conflict":
                    head = f"nobody: signed in {sp['signed_in']}, conflict"
                return f"{head}; voice {voice}" if voice else head
            return voice
        def problem(r) -> str:
            """What went wrong, if anything: the status (unless it worked), why it was cut short, the error."""
            return " · ".join(x for x in (r.status if r.status not in ("ok", "announce") else "", r.ended, r.error) if x)
        for r in self.turnlog.recent(60):
            tools = "; ".join(f"{c['name']}({json.dumps(c.get('args', {}))})" for c in r.tool_calls)
            lat = r.latency.get("end_of_speech_to_audio", r.latency.get("end_of_speech_to_done", ""))
            audio = "".join(f' <a href="/audio/{e(a)}">{k}</a>' for k, a in (("in", r.audio_in), ("out", r.audio_out)) if a)
            rows.append(
                f"<tr><td>{time.strftime('%m-%d %H:%M:%S', time.localtime(r.started_at))}</td><td>{e(r.device)}</td>"
                f"<td>{e(r.brain)}</td><td>{e(who(r.speaker))}</td><td>{e(r.heard)}</td><td>{e(r.reply)}</td>"
                f"<td><code>{e(tools)}</code></td>"
                f"<td>{lat}</td><td>{e(problem(r))}</td><td>{audio}</td>"
                f"<td><form method=post action='/api/turns/{e(r.id)}/rate'>"
                f"<button name=rating value=1 {'class=on' if r.rating > 0 else ''}>👍</button>"
                f"<button name=rating value=-1 {'class=on' if r.rating < 0 else ''}>👎</button>"
                f"<input name=note value='{e(r.note)}' placeholder=note size=12></form></td></tr>")
        devs = ", ".join(f"{e(n)}{' (muted)' if s.muted else ''}{' (in a turn)' if s.turn else ''}"
                         for n, s in self.hub.satellites.items()) or "none"
        reports = sorted((self.cfg.data_dir / "evals").glob("*/report.md"), reverse=True)[:10] \
            if (self.cfg.data_dir / "evals").exists() else []
        page = f"""<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>Homespeak · turns</title><link rel=icon href="/favicon.ico" sizes="any">
<link rel=icon href="/icon.svg" type="image/svg+xml"><style>
body{{font:14px system-ui;margin:16px;background:#111;color:#ddd}} table{{border-collapse:collapse;width:100%}}
td,th{{border-bottom:1px solid #333;padding:4px;vertical-align:top;text-align:left}} code{{font-size:12px}}
a{{color:#8cf}} button{{background:#222;color:#ddd;border:1px solid #444}} .on{{background:#264}}
input{{background:#222;color:#ddd;border:1px solid #444}}</style></head><body>
<h1 style="display:flex;align-items:center;gap:.5rem"><img src="/icon.svg" alt="" width=28 height=28>Homespeak · turns
<form method=post action="/signout" style="margin-left:auto"><button>Sign out</button></form></h1>
<p>Brain <b>{e(self.cfg.brain)}</b> · HA {'connected' if self.services.ha.connected else '<b>offline</b>'}
 · {len(self.services.exposure.entities)} entities · satellites: {devs} · screens: {e(', '.join(self.hub.screens) or 'none')}
 {('· <b>entity file error: ' + e(self.entity_error) + '</b>') if self.entity_error else ''}</p>
<p>Eval reports: {' '.join(f'<a href="/evals/{e(p.parent.name)}">{e(p.parent.name)}</a>' for p in reports) or 'none yet'}</p>
<table><tr><th>When</th><th>Device</th><th>Brain</th><th>Who</th><th>Heard</th><th>Reply</th><th>Tools</th><th>ms</th>
<th>Error</th><th>Audio</th><th>Rate</th></tr>{''.join(rows)}</table></body></html>"""
        return web.Response(text=page, content_type="text/html")

    async def eval_report(self, req: web.Request) -> web.Response:
        run = req.match_info["run"]
        if "/" in run or ".." in run:
            raise web.HTTPNotFound()
        p = self.cfg.data_dir / "evals" / run / "report.html"
        if not p.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(p)

    # ---------------------------------------------------------------- sign-in (the same session as core's page)
    @property
    def sessions(self):
        """Core's sessions (core/auth.py): the same key and password, so a sign-in on either page covers both."""
        if self._sessions is None:
            from ..core.auth import Sessions
            from ..paths import data_dir
            self._sessions = Sessions(
                data_dir() / "core" / "session.key",
                lambda: os.environ.get("ADMIN_PASSWORD", ""),
                allow_without_password=lambda: bool(
                    os.environ.get("OIDC_ISSUER", "").strip() and os.environ.get("OIDC_CLIENT_ID", "").strip()
                ),
            )
        return self._sessions

    async def signin(self, req: web.Request) -> web.Response:
        from ..core.auth import client_of, set_session_cookie
        nxt = _local_path(req.query.get("next") or "/")
        if req.method == "GET":
            return signin_page(nxt)
        if not same_origin(req):
            return web.Response(status=403, text="cross-origin sign-in")
        form = await req.post()
        nxt = _local_path(str(form.get("next") or "/"))
        client = client_of(req)
        ok = self.sessions.try_password(str(form.get("password") or ""), client)
        if ok is None:
            log.warning("sign-in refused (too many tries) from %s", client)
            return signin_page(nxt, "Too many tries. Wait a few minutes and try again.", 429)
        if not ok:
            await asyncio.sleep(1)
            return signin_page(nxt, "That password isn't right.", 401)
        resp = web.HTTPSeeOther(nxt)
        set_session_cookie(resp, req, self.sessions.issue())
        log.info("signed in (voice page) from %s", client)
        raise resp

    async def signout(self, req: web.Request) -> web.Response:
        from ..core.auth import COOKIE
        self.sessions.revoke(req.cookies.get(COOKIE))
        resp = web.HTTPSeeOther("/signin")
        resp.del_cookie(COOKIE, path="/")
        raise resp

    async def icon(self, req: web.Request) -> web.StreamResponse:
        name = "favicon.ico" if req.path == "/favicon.ico" else "icon.svg"
        return web.FileResponse(Path(__file__).resolve().parents[1] / "core" / "ui" / name,
                                headers={"Cache-Control": "max-age=86400"})

    def _signed_in(self, req: web.Request, want: str) -> bool:
        """A script's HTTP Basic (any user, ADMIN_PASSWORD), or the page's session cookie."""
        import base64
        import hmac
        got = req.headers.get("Authorization", "")
        if got.startswith("Basic ") and want:
            try:
                _, _, pw = base64.b64decode(got[6:]).decode().partition(":")
                return hmac.compare_digest(pw.encode(), want.encode())
            except Exception:  # noqa: BLE001
                return False
        from ..core.auth import COOKIE
        cookie = req.cookies.get(COOKIE)
        return bool(cookie) and self.sessions.user(cookie) is not None

    @web.middleware
    async def admin_auth(self, req: web.Request, handler):
        """The web page and API show bedroom audio and transcripts: a signed-in session (the sign-in form, shared
        with core's page) or, for scripts, HTTP Basic with ADMIN_PASSWORD. No Basic challenge, so a browser never
        shows its password pop-up: it is sent to /signin instead. Device sockets carry their own tokens; /healthz,
        /sounds and the icons are open (no private data)."""
        p = req.path
        if p.startswith("/sounds/") or p in ("/healthz", "/tls/cert.pem", "/favicon.ico", "/icon.svg"):
            return await handler(req)
        if p.startswith("/media/"):
            # a device's music stream: the random one-per-play id is the only key, as a sound's name is;
            # plain http too, so an ESP32 board needn't open a second TLS session
            return await handler(req)
        tls = self.cfg.tls
        if tls.enabled and not req.secure:
            if p.startswith("/v1/"):
                if not tls.plain:
                    resp = web.Response(status=403, text=f"ws:// is off; use wss://<host>:{tls.port}")
                    resp.force_close()
                    return resp
                return await handler(req)
            # the admin password and bedroom audio never go over plain HTTP once TLS is on
            if req.method in ("GET", "HEAD"):
                host = req.url.host or "localhost"
                raise web.HTTPPermanentRedirect(f"https://{host}:{tls.port}{req.rel_url}")
            return web.Response(status=403, text=f"use https://<host>:{tls.port}")
        if p.startswith("/v1/"):
            return await handler(req)
        want = os.environ.get("ADMIN_PASSWORD", "")
        oidc_on = bool(os.environ.get("OIDC_ISSUER", "").strip() and os.environ.get("OIDC_CLIENT_ID", "").strip())
        if not want and not oidc_on:
            if self.auth.allow_open:
                return await handler(req)
            return web.Response(status=403, text="set ADMIN_PASSWORD to use the web page")
        if p == "/signin":
            return await handler(req)
        if not self._signed_in(req, want):
            if req.method in ("GET", "HEAD") and not p.startswith("/api/"):
                raise web.HTTPSeeOther(f"/signin?{urlencode({'next': str(req.rel_url)})}")
            return web.Response(status=401, text="sign in")
        if req.method == "POST" and not same_origin(req):
            return web.Response(status=403, text="cross-origin POST")
        return await handler(req)

    async def close_links(self, _app: web.Application | None = None) -> None:
        """On shutdown: every device's and screen's link closes now (1001, going away; it reconnects to the next
        server). Left open, aiohttp waits for each link's handler (its shutdown_timeout, 60 s) and the supervisor
        kills the server at 10 s."""
        socks = [ws for ws in list(self.sockets) if ws.prepared and not ws.closed]   # a handshake underway: aiohttp's
        if not socks:                                                                  # shutdown_timeout ends it
            return
        done, pending = await asyncio.wait(
            [asyncio.ensure_future(ws.close(code=WSCloseCode.GOING_AWAY, message=b"server stopping"))
             for ws in socks], timeout=SHUTDOWN_CLOSE_S)
        for t in pending:
            t.cancel()
        for t in done:
            if not t.cancelled() and t.exception() is not None:
                log.debug("shutdown: a link's close: %s", type(t.exception()).__name__)
        log.info("shutdown: closed %d link(s)%s", len(socks), f", {len(pending)} didn't answer" if pending else "")

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self.admin_auth])
        app.on_shutdown.append(self.close_links)
        app.router.add_get("/signin", self.signin)
        app.router.add_post("/signin", self.signin)
        app.router.add_post("/signout", self.signout)
        app.router.add_get("/favicon.ico", self.icon)
        app.router.add_get("/icon.svg", self.icon)
        app.router.add_get("/v1/device", self.device_ws)
        app.router.add_get("/v1/screen", self.screen_ws)
        app.router.add_get("/v1/pair", self.pair_ws)
        app.router.add_get("/sounds/{sid}.nsnd", self.sound_file)
        app.router.add_get("/media/{mid}", self.media_stream)
        app.router.add_get("/v1/firmware/{oid}.bin", self.firmware_file)
        app.router.add_get("/healthz", self.health)
        app.router.add_get("/tls/cert.pem", self.tls_cert)
        app.router.add_get("/api/turns", self.api_turns)
        app.router.add_get("/api/turns/export", self.api_turns_export)
        app.router.add_get("/api/timer-history", self.api_timer_history)
        app.router.add_post("/api/turns/{tid}/rate", self.api_rate)
        app.router.add_get("/api/timers", self.api_timers)
        app.router.add_post("/api/timers/clear", self.api_timers_clear)
        app.router.add_get("/audio/{name}", self.turn_audio)
        app.router.add_get("/evals/{run}", self.eval_report)
        app.router.add_get("/", self.index)
        return app


def same_origin(req: web.Request) -> bool:
    """POSTs must carry an Origin (or Referer) whose scheme://host:port is exactly this server's, as the browser
    reached it: directly, or through a reverse proxy that says so (X-Forwarded-Proto/-Host; a page on another site
    can't set those headers on the browser's request)."""
    from urllib.parse import urlsplit
    src = req.headers.get("Origin") or req.headers.get("Referer")
    if not src:
        return False
    u = urlsplit(src)
    seen = {(req.scheme, req.host)}
    proto = req.headers.get("X-Forwarded-Proto", "").split(",")[0].strip()
    fhost = req.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
    if proto or fhost:
        seen.add((proto or req.scheme, fhost or req.host))
    return (u.scheme, u.netloc) in seen


def _local_path(p: str) -> str:
    """Where to go after signing in: a path on this server only (never //other.site or a URL)."""
    from urllib.parse import urlsplit
    if (not p.startswith("/") or p.startswith("//") or "\\" in p or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in p)
            or urlsplit(p).scheme or urlsplit(p).netloc):
        return "/"          # browsers drop tabs and newlines, so "/\t/evil" would be "//evil": none of those
    return p


SIGNIN_CSS = """
:root{--bg:#f6f5f2;--panel:#fff;--ink:#1d1d1b;--muted:#6b6a66;--line:#dddbd5;--accent:#1e5a6e;--bad:#b3261e;
color-scheme:light dark;font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--panel:#1d1d1b;--ink:#ecebe7;--muted:#a09e98;--line:#34332f;
--accent:#f7c873;--bad:#ff8a80}}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--ink)}
form{width:min(340px,90vw);background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:2rem}
.brand{display:flex;align-items:center;gap:.7rem;margin-bottom:1.4rem}.brand img{width:40px;height:40px}
h1{font-size:1.25rem;margin:0}.sub{color:var(--muted);font-size:.85rem;margin:0}
label{display:block;font-size:.85rem;color:var(--muted);margin:0 0 .3rem}
input[type=password]{font:inherit;width:100%;box-sizing:border-box;padding:.6rem .7rem;border:1px solid var(--line);
border-radius:8px;background:var(--bg);color:var(--ink)}
button{margin-top:1rem;width:100%;font:inherit;font-weight:600;padding:.6rem;border-radius:8px;border:0;
background:var(--accent);color:var(--bg);cursor:pointer}.err{color:var(--bad);font-size:.9rem;margin:.8rem 0 0}
"""


def signin_page(nxt: str, error: str = "", status: int = 200) -> web.Response:
    e = html.escape
    page = f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1"><title>Sign in · Homespeak</title>
<link rel=icon href="/favicon.ico" sizes="any"><link rel=icon href="/icon.svg" type="image/svg+xml">
<style>{SIGNIN_CSS}</style></head><body>
<form method=post action="/signin">
<div class=brand><img src="/icon.svg" alt=""><div><h1>Homespeak</h1><p class=sub>Voice engine · turns</p></div></div>
<input type=hidden name=next value="{e(nxt)}">
<input type=text name=username value=admin autocomplete=username hidden>
<label for=pw>Password</label>
<input id=pw type=password name=password autocomplete=current-password required autofocus>
<button>Sign in</button>
{f'<p class=err role=alert>{e(error)}</p>' if error else ''}
</form></body></html>"""
    return web.Response(text=page, content_type="text/html", status=status,
                        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})


def load_exposure(cfg: Config, snapshot: Snapshot, last_good: Exposure | None = None) -> tuple[Exposure, str]:
    """Load the entity file against HA; on a bad file keep the last good one and say why."""
    try:
        ef = EntityFile.load(cfg.entities_path)
        x = ef.expose(snapshot)
        return x, "; ".join(x.problems)
    except Exception as e:  # noqa: BLE001
        if last_good is None:
            raise
        return last_good, f"{cfg.entities_path.name}: {e}"


async def build(cfg: Config) -> Server:
    from .ha.client import HAClient
    from .reminders.store import ReminderStore
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    token = os.environ.get(cfg.ha_token_env, "")
    ha = HAClient(cfg.ha_url, token)
    snapshot = Snapshot()
    entity_error = ""
    fresh = False
    try:
        await asyncio.wait_for(ha.connect_once(), 15)
        snapshot = await ha.snapshot()
        fresh = True
        snapshot.save(cfg.data_dir / "ha_snapshot.json")
    except Exception as e:  # noqa: BLE001
        log.warning("Home Assistant not reachable at start (%s); using the last snapshot", e)
        p = cfg.data_dir / "ha_snapshot.json"
        if p.exists():
            snapshot = Snapshot.load(p)
    exposure, entity_error = load_exposure(cfg, snapshot)
    if entity_error:
        log.warning("entity file: %s", entity_error)
    ha.watch(set(exposure.entities) | cfg.features.entity_ids())
    ha.start()

    catalog = Catalog.load(cfg.sounds_path, build_dir=cfg.sounds_path.parent / "build" / "sounds")
    timers = TimerStore(cfg.data_dir / "timers.sqlite")
    sounds = SoundController(catalog, send=None, public_url=cfg.public_url)   # hub wires send
    services = Services(ha=ha, exposure=exposure, timers=timers, catalog=catalog, sounds=sounds,
                        searcher=OpenRouterSearcher(), timezone=cfg.timezone, features=cfg.features,
                        reminders=ReminderStore(cfg.data_dir / "reminders.sqlite"),
                        calendar=make_calendar(cfg.features, cfg.timezone, ha=ha))
    from ..events import EventStore
    services.events = EventStore(cfg.data_dir / "events.jsonl")
    from .media.controller import MediaController
    # music on Homespeak's own devices: each device's player and the stream relay, with Music Assistant behind
    # them when MUSIC_ASSISTANT_URL and MUSIC_ASSISTANT_TOKEN are set (else device music says it isn't set up,
    # and HA's speakers play as before)
    services.media = MediaController(send=None, sounds=sounds,     # hub wires send
                                     backend=music_assistant_from_env(cfg.data_dir))
    from .screen_relay import show_picture
    from .travel import make_provider
    services.travel = make_provider(cfg.features.travel)
    services.show_picture = show_picture
    if services.calendar is not None:
        asyncio.create_task(_log_calendars(services.calendar, cfg.features.calendars))
    from .speakers import Settings as SpeakerSettings, Speakers
    from .speakers.store import SpeakerStore
    services.speakers = Speakers(SpeakerStore(cfg.data_dir / "speakers.json"),
                                 lambda: services.features.speakers or SpeakerSettings())
    services.speakers.warm()          # loads the model only if someone is enrolled
    from .mcp.tools import McpTools, store_token
    services.mcp = McpTools(lambda: services.features.mcp, store_token,      # core's store, not cfg.data_dir
                            lambda: (services.features.phones or {}).get("people") or {})
    services.mcp.warm()
    if cfg.turns.wake_verify != "off":
        from .wakecheck import load as load_wake_check
        services.wake_check = load_wake_check()
        if services.wake_check is not None:
            asyncio.get_running_loop().run_in_executor(None, services.wake_check.warm)   # the first check is slow
    turnlog = TurnLog(cfg.data_dir / "turns.sqlite", cfg.data_dir / "audio",
                      prices=Prices.from_config(cfg.raw.get("costs")))    # prices rows not priced yet (#141)
    turnlog.retention = describe_retention(cfg.turns.keep_text_days, cfg.turns.keep_audio_days)
    if cfg.turns.keep_text_days > 0 and turnlog.vacuum_mode() != 2:
        # once, before the server listens: a turn log from before the text retention gives deleted space back from
        # now on (item 275)
        t0 = time.monotonic()
        try:
            if turnlog.enable_incremental_vacuum():
                log.info("turn log: incremental vacuum on (took %.1f s)", time.monotonic() - t0)
        except Exception as e:  # noqa: BLE001 - busy or short of disk: deleted space is still reused, try next start
            log.warning("turn log: couldn't turn incremental vacuum on: %s", e)
    stale = turnlog.mark_interrupted()        # exchanges the last run was in the middle of when it stopped
    if stale:
        log.info("turn log: %d exchanges were cut off by the last stop", stale)
    toolset = build_toolset(catalog)
    brains = BrainCache(cfg, catalog.stt_keyterms())
    hub = Hub(cfg, services, toolset, brains, turnlog, barge_in=bool(cfg.raw.get("turns", {}).get("barge_in")))
    from .bugreport import logring
    from .bugreport.report import BugReporter
    from ..paths import data_dir
    hub.bugs = BugReporter(lambda: hub.cfg.bug_reports, turnlog, logs=logring.install(),    # "report a bug" (#160)
                           secrets=data_dir() / "secrets.yaml")         # the token, read at each report (no restart)
    timers.start()
    services.reminders.start()
    from .pairing import Pairing, TokenStore
    tokens = TokenStore(cfg.data_dir / "device_tokens.json")
    srv = Server(cfg, services, hub, turnlog,
                 DeviceAuth(allow_open=bool((cfg.raw.get("server") or {}).get("allow_open")), store=tokens),
                 ha_client=ha)
    srv.pairing = Pairing(tokens)
    await srv.prune_tokens(cfg)
    srv.entity_error = entity_error
    if fresh:
        srv._snap = (time.monotonic(), snapshot)
    from .webchat import WebChat
    srv.webchat = WebChat(hub)
    if cfg.tls.enabled:
        from .tls import ensure_certificate, pretty_pin
        srv.tls_pin = ensure_certificate(cfg.tls.cert, cfg.tls.key, cfg.tls.hosts)
        log.info("tls: wss:// and https:// on port %d; certificate pin (sha256) %s; plain ws:// %s", cfg.tls.port,
                 pretty_pin(srv.tls_pin), "on" if cfg.tls.plain else "off")
        from .mdns import Advert, MdnsSettings
        srv.mdns = Advert(MdnsSettings.from_env(), cfg.tls.port, srv.tls_pin)
        await srv.mdns.start()
    asyncio.create_task(_housekeeping(cfg, turnlog))
    srv.night_task = asyncio.create_task(hub.night_watch())
    srv.events_task = asyncio.create_task(hub.events_watch())
    return srv


def music_assistant_from_env(data_dir: Path, env: Any = None) -> Any:
    """Music Assistant for device music, from MUSIC_ASSISTANT_URL (http://<host>:8095) and MUSIC_ASSISTANT_TOKEN (a
    long-lived token made in Music Assistant's settings); MUSIC_ASSISTANT_SENDSPIN overrides its Sendspin URL
    (ws://<host>:8927/sendspin). None when either of the two is missing."""
    env = os.environ if env is None else env
    url, token = env.get("MUSIC_ASSISTANT_URL", "").strip(), env.get("MUSIC_ASSISTANT_TOKEN", "").strip()
    if not url and not token:
        return None
    if not url or not token or not url.startswith(("http://", "https://")):
        log.warning("Music Assistant: set both MUSIC_ASSISTANT_URL (http://<host>:8095) and MUSIC_ASSISTANT_TOKEN;"
                    " device music is off")
        return None
    from .media.music_assistant import MusicAssistant
    log.info("Music Assistant at %s: device music on", url)
    return MusicAssistant(url, token, data_dir / "music_assistant",
                          sendspin=env.get("MUSIC_ASSISTANT_SENDSPIN", "").strip() or None)


def media_base(req: web.Request, cfg: Config) -> str:
    """Where a device fetches its music from (protocol 1.9): the host its link came in on, over plain http on the
    plain port (an ESP32 board can't spare a second TLS session). The plain port is always there, as for /sounds:
    `tls.plain: false` turns off only ws:// on it. A link on the plain port fetches from its own origin."""
    from urllib.parse import urlsplit
    host = req.url.host or req.host.split(":")[0]
    if req.secure:
        h = f"[{host}]" if ":" in host else host
        # the plain port as the devices see it: public_url's (compose may map it), else the one listened on
        port = urlsplit(cfg.public_url).port if cfg.public_url else None
        return f"http://{h}:{port or cfg.listen_port}"
    return f"{'https' if req.secure else 'http'}://{req.host}"


def make_calendar(features, timezone: str, env: dict[str, str] | None = None, ha=None):
    """The calendar reader for `calendar:` in voice.yaml: CalDAV (`caldav:`, the login from the environment) and/or
    Home Assistant's calendars (`home_assistant: true`, over `ha`, the voice engine's link). None (and a log line)
    when neither is set up. The login is never logged."""
    from zoneinfo import ZoneInfo

    from .cal import CalendarReader
    from .cal.caldav import CalDAVSource
    from .cal.ha import HACalendarSource, MultiSource
    env = os.environ if env is None else env
    dav = features.caldav
    tz = ZoneInfo(timezone)
    caldav = None
    if dav.get("url"):
        user, pw = env.get(dav.get("username_env", ""), ""), env.get(dav.get("password_env", ""), "")
        if user and pw:
            caldav = CalDAVSource(dav["url"], user, pw, tz)
        else:
            log.warning("calendar: %s and %s are not both set; calendar questions will say the calendar can't be "
                        "reached", dav.get("username_env"), dav.get("password_env"))
    hac = HACalendarSource(ha, tz) if features.ha_calendars and ha is not None else None
    if caldav is None and hac is None:
        return None
    source = caldav if hac is None else MultiSource(caldav, hac)
    return CalendarReader(source, tz, ttl_s=features.calendar_cache_s)


async def _log_calendars(reader, configured: dict[str, str]) -> None:
    """At start: the calendars the account offers, by name only, so the ones to read can be picked in voice.yaml."""
    from .cal import CalendarError
    try:
        names = await reader.names()
    except CalendarError as e:
        log.warning("calendar: couldn't list the account's calendars: %s", e)
        return
    log.info("calendar: the account has %d calendars: %s", len(names), ", ".join(repr(n) for n in names))
    log.info("calendar: voice reads %s", ", ".join(repr(n) for n in configured) or "none yet (calendar: calendars: "
             "in voice.yaml)")
    for n in configured:
        if n not in names:
            log.warning("calendar: %r is in voice.yaml but not on the account", n)


async def _housekeeping(cfg: Config, turnlog: TurnLog) -> None:
    text_at: float | None = None          # when the text retention last ran (monotonic): at start, then daily
    while True:
        try:
            n = turnlog.purge_audio(cfg.turns.keep_audio_days)
            if n:
                log.info("deleted %d old turn audio files", n)
            # follow-up history is kept only to resume after a restart: past every window, it goes
            turnlog.prune_conversations(2 * WEB_SESSION_GAP_S)
        except Exception:  # noqa: BLE001
            log.exception("purge failed")
        if text_at is None or time.monotonic() - text_at >= TEXT_PURGE_EVERY_S:
            try:
                await purge_text(turnlog, cfg.turns.keep_text_days, dry_run_log=text_at is None)
            except Exception:  # noqa: BLE001
                log.exception("turn log text retention failed")
            text_at = time.monotonic()
        await asyncio.sleep(3600)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="voice-server")
    sub = ap.add_subparsers(dest="cmd")
    run = sub.add_parser("run", help="run the server (default)")
    run.add_argument("--config", default=os.environ.get("VOICE_CONFIG", "voice.yaml"))
    tok = sub.add_parser("token", help="make a device token; prints the token and its DEVICE_TOKENS entry")
    tok.add_argument("name")
    tp = sub.add_parser("tls", help="print the TLS certificate's pin and PEM (for clients to pin; nothing secret)")
    tp.add_argument("--config", default=os.environ.get("VOICE_CONFIG", "voice.yaml"))
    args = ap.parse_args(argv)
    if args.cmd == "tls":
        from .tls import pin_of_pem, pretty_pin
        c = load_config(args.config)
        if not c.tls.enabled:
            raise SystemExit("TLS is off (server.tls.port)")
        if not c.tls.cert.exists():
            raise SystemExit(f"no certificate yet at {c.tls.cert}: the server makes it when it starts")
        pem = c.tls.cert.read_text()
        pin = pin_of_pem(pem)
        print(f"pin (sha256 of the certificate): {pin}\n                                 {pretty_pin(pin)}\n"
              f"wss:// port {c.tls.port}; plain ws:// {'on' if c.tls.plain else 'off'}\n{pem}", end="")
        return
    if args.cmd == "token":
        t = new_token()
        print(f"token for {args.name} (put it on the device, keep it out of git): {t}")
        print(f"DEVICE_TOKENS entry: {args.name}={hash_token(t)}")
        return
    config = getattr(args, "config", None) or os.environ.get("VOICE_CONFIG", "voice.yaml")
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    quiet_aiohttp_bad_requests()
    cfg = load_config(config)

    asyncio.run(serve(cfg))


async def serve(cfg: Config, stop: asyncio.Event | None = None, reload_from=None) -> None:
    """The plain port (ws://, http://) and, with TLS on, the TLS port (wss://, https://): one app on both. With
    `reload_from` (a function that reads the config again), also the localhost control API for Homespeak core."""
    import signal
    srv = await build(cfg)
    control = None
    if reload_from is not None:
        from .control import start_control
        control = await start_control(srv, reload_from)
    runner = web.AppRunner(srv.app(), shutdown_timeout=SHUTDOWN_TIMEOUT_S)   # the supervisor waits 10 s
    await runner.setup()
    sites = [web.TCPSite(runner, cfg.listen_host, cfg.listen_port)]
    if cfg.tls.enabled:
        from .tls import server_context
        sites.append(web.TCPSite(runner, cfg.listen_host, cfg.tls.port,
                                 ssl_context=server_context(cfg.tls.cert, cfg.tls.key)))
    for s in sites:
        await s.start()
    log.info("listening on %s", ", ".join(s.name for s in sites))
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        await stop.wait()
    finally:
        await shutdown(srv, runner, control)


async def _bounded(what: str, aw: Any, s: float) -> None:
    try:
        await asyncio.wait_for(aw, s)
    except asyncio.TimeoutError:
        log.info("shutdown: %s took over %.0f s; left", what, s)
    except Exception as e:  # noqa: BLE001 - stopping anyway
        log.info("shutdown: %s: %s", what, type(e).__name__)


async def shutdown(srv: Any, runner: web.AppRunner, control: web.AppRunner | None) -> None:
    """Stop within the supervisor's 10 s (it kills the voice process then): see SHUTDOWN_*."""
    steps = []
    if srv.mdns is not None:
        steps.append(_bounded("mDNS", srv.mdns.stop(), SHUTDOWN_STEP_S))
    if srv.services.media is not None:
        steps.append(_bounded("Music Assistant", srv.services.media.close(), SHUTDOWN_STEP_S))  # players' goodbye
    await asyncio.gather(*steps)
    # both servers stop listening, then close their links (on_shutdown: close_links), then wait for handlers
    for r in await asyncio.gather(*(r.cleanup() for r in (runner, control) if r is not None),
                                  return_exceptions=True):
        if isinstance(r, BaseException):
            log.info("shutdown: a server's cleanup: %s", type(r).__name__)
