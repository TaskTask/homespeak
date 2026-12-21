# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Home Assistant WebSocket client: registries at start, state changes for exposed entities, call_service."""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import random
from typing import Any, Callable

import aiohttp

from .base import HAServiceError, HAUnavailable
from .home import Home
from .snapshot import Snapshot

log = logging.getLogger(__name__)


def exact_home(config: Any, zone: Any) -> tuple[float, float] | None:
    """The home's exact location (HA's config, else zone.home), for the travel provider's route origin only. It is
    kept in memory: never in the prompt, the turn log, a log line or a snapshot."""
    for src in ((config if isinstance(config, dict) else {}), (((zone or {}).get("attributes")) or {})):
        lat, lon = src.get("latitude"), src.get("longitude")
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and (lat or lon):
            return float(lat), float(lon)
    return None


class HAClient:
    def __init__(self, url: str, token: str, session: aiohttp.ClientSession | None = None,
                 display_precision: bool = False):
        self.ws_url = url.replace("http://", "ws://").replace("https://", "wss://").rstrip("/") + "/api/websocket"
        self._token = token
        self._session = session
        self._own_session = session is None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self._states: dict[str, dict[str, Any]] = {}
        self._watch: set[str] | None = None
        self._watch_domains: set[str] = set()     # screens: a data page's template reads `states.switch` whole
        self._reader: asyncio.Task | None = None
        self._runner: asyncio.Task | None = None
        self._connected = asyncio.Event()
        self.on_state: Callable[[str, dict[str, Any] | None], None] | None = None
        self.on_connect: Callable[[], None] | None = None   # after each (re)connect: timers/publish.py republishes
        self.home: Home | None = None       # town/city level only; see home.py
        self._home_exact: tuple[float, float] | None = None   # travel times only (#30): never logged or prompted
        self.unit_system = ""               # "°C" or "°F" from get_config, for screens that omit it per entity
        # Screens show numbers as Home Assistant does: each sensor's display precision from the entity registry
        # (`list_for_display`, the frontend's own call), read on connect and again when the registry changes.
        self._want_precision = display_precision
        # Screens also keep when each state last changed ("up 3 d" on a data page); the voice engine doesn't.
        self._keep_changed = display_precision
        self._precision: dict[str, int] = {}
        self._precision_task: asyncio.Task | None = None
        self.version = ""                   # Home Assistant's version, from get_config (Settings > Services)

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    def watch(self, entity_ids: set[str], domains: set[str] | None = None) -> None:
        """Only keep state for these (the exposed entities), and for every entity in `domains`."""
        self._watch = set(entity_ids)
        self._watch_domains = set(domains or ())
        self._states = {k: v for k, v in self._states.items() if self.watching(k)}

    def watching(self, entity_id: str) -> bool:
        if self._watch is None or entity_id in self._watch:
            return True
        return bool(self._watch_domains) and entity_id.split(".", 1)[0] in self._watch_domains

    def entities_in(self, domain: str) -> list[str]:
        """The kept entity ids of one domain (all of them when the domain is watched)."""
        prefix = f"{domain}."
        return sorted(k for k in self._states if k.startswith(prefix))

    def _kept(self, s: dict[str, Any]) -> dict[str, Any]:
        out = {"state": s.get("state"), "attributes": s.get("attributes") or {}}
        if self._keep_changed and s.get("last_changed"):
            out["last_changed"] = s["last_changed"]
        return out

    def home_point(self) -> tuple[float, float] | None:
        """The exact home location for a route's origin (travel tool only)."""
        return self._home_exact

    def state(self, entity_id: str) -> dict[str, Any] | None:
        return self._states.get(entity_id)

    def display_precision(self, entity_id: str) -> int | None:
        """Decimals Home Assistant shows for this sensor (its own setting, or the integration's suggestion)."""
        return self._precision.get(entity_id)

    async def load_display_precision(self) -> None:
        try:
            res = await self.command({"type": "config/entity_registry/list_for_display"}, timeout=30.0)
        except Exception as e:  # noqa: BLE001 - numbers then show unrounded, as before
            log.warning("display precision from Home Assistant: %s", e)
            return
        entities = res.get("entities") if isinstance(res, dict) else None
        self._precision = {e["ei"]: e["dp"] for e in entities or []
                           if isinstance(e, dict) and isinstance(e.get("ei"), str)
                           and isinstance(e.get("dp"), int) and not isinstance(e.get("dp"), bool)}
        log.info("display precision for %d sensors", len(self._precision))

    def _reload_precision_soon(self) -> None:
        """A registry change (someone set a sensor's precision): read them all again, once for a burst."""
        if self._precision_task is not None and not self._precision_task.done():
            return

        async def later() -> None:
            await asyncio.sleep(2)
            await self.load_display_precision()
        self._precision_task = asyncio.create_task(later())

    async def connect_once(self) -> None:
        if self._session is None:
            self._session = aiohttp.ClientSession()
        ws = await self._session.ws_connect(self.ws_url, heartbeat=30, max_msg_size=64 * 1024 * 1024)
        first = await ws.receive_json()
        if first.get("type") != "auth_required":
            raise HAUnavailable(f"unexpected greeting {first.get('type')}")
        await ws.send_json({"type": "auth", "access_token": self._token})
        res = await ws.receive_json()
        if res.get("type") != "auth_ok":
            await ws.close()
            raise HAUnavailable("authentication failed")
        self._ws = ws
        self._reader = asyncio.create_task(self._read(ws))
        states = await self.command({"type": "get_states"})
        self._states = {s["entity_id"]: self._kept(s) for s in states if self.watching(s["entity_id"])}
        zone = next((s for s in states if s["entity_id"] == "zone.home"), None)
        try:
            config = await self.command({"type": "get_config"})
        except Exception:               # noqa: BLE001 - the location is optional
            config = None
        self.home = Home.from_ha(config, zone) or self.home
        self._home_exact = exact_home(config, zone) or self._home_exact
        if isinstance(config, dict) and config.get("version"):
            self.version = str(config["version"])
        system = (config or {}).get("unit_system") if isinstance(config, dict) else None
        if isinstance(system, dict) and system.get("temperature"):
            self.unit_system = str(system["temperature"])
        # never log the coordinates, rounded or not
        log.info("home location from HA: %s", "town level" if self.home else "none")
        await self.command({"type": "subscribe_events", "event_type": "state_changed"})
        if self._want_precision:
            await self.load_display_precision()
            await self.command({"type": "subscribe_events", "event_type": "entity_registry_updated"})
        self._connected.set()
        log.info("connected to Home Assistant (%d states)", len(self._states))
        if self.on_connect is not None:
            self.on_connect()

    async def run(self) -> None:
        """Stay connected, reconnecting with backoff."""
        delay = 1.0
        while True:
            try:
                if self._ws is None or self._ws.closed or self._reader is None or self._reader.done():
                    await self.connect_once()
                delay = 1.0
                await self._reader
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("Home Assistant link: %s", e)
            self._connected.clear()
            self._fail_pending(HAUnavailable("Home Assistant disconnected"))
            await asyncio.sleep(delay + random.random() * delay * 0.3)
            delay = min(delay * 2, 30.0)

    def start(self) -> None:
        self._runner = asyncio.create_task(self.run())

    async def close(self) -> None:
        for t in (self._runner, self._reader, self._precision_task):
            if t:
                t.cancel()
        if self._ws:
            await self._ws.close()
        if self._own_session and self._session:
            await self._session.close()

    async def command(self, payload: dict[str, Any], timeout: float = 10.0) -> Any:
        if not self._ws or self._ws.closed:
            raise HAUnavailable("not connected to Home Assistant")
        mid = next(self._ids)
        fut = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        await self._ws.send_json({**payload, "id": mid})
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(mid, None)

    async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None,
                           target: dict[str, Any] | None = None, return_response: bool = False) -> Any:
        """Call a service. With return_response (weather.get_forecasts, calendar.get_events, todo.get_items),
        returns the service's response: {entity_id: {...}}."""
        if not self.connected:
            raise HAUnavailable("not connected to Home Assistant")
        p: dict[str, Any] = {"type": "call_service", "domain": domain, "service": service}
        if data:
            p["service_data"] = data
        if target:
            p["target"] = target
        if return_response:
            p["return_response"] = True
        res = await self.command(p)
        return (res or {}).get("response") if return_response else None

    def _base(self) -> str:
        return self.ws_url.split("/api/websocket")[0].replace("ws://", "http://").replace("wss://", "https://")

    async def publish_state(self, entity_id: str, state: str, attributes: dict[str, Any]) -> None:
        """Set an entity's state that Homespeak owns (REST `POST /api/states`; an administrator's token). HA keeps it
        until it restarts; the owner publishes again on reconnect."""
        if self._session is None or not self.connected:
            raise HAUnavailable("not connected to Home Assistant")
        async with self._session.post(f"{self._base()}/api/states/{entity_id}",
                                      json={"state": state, "attributes": attributes},
                                      headers={"Authorization": f"Bearer {self._token}"},
                                      timeout=aiohttp.ClientTimeout(total=8)) as resp:
            if resp.status not in (200, 201):
                raise HAUnavailable(f"{entity_id}: HTTP {resp.status}")

    async def fire_event(self, event_type: str, data: dict[str, Any]) -> None:
        """Fire an event on HA's bus (the `fire_event` command; an administrator's token)."""
        if not self.connected:
            raise HAUnavailable("not connected to Home Assistant")
        await self.command({"type": "fire_event", "event_type": event_type, "event_data": data})

    async def camera_jpeg(self, entity_id: str) -> bytes:
        """One baseline JPEG from Home Assistant's camera proxy. The screen engine publishes it."""
        if self._session is None:
            raise HAUnavailable("not connected to Home Assistant")
        url = f"{self._base()}/api/camera_proxy/{entity_id}"
        async with self._session.get(url, headers={"Authorization": f"Bearer {self._token}"},
                                     timeout=aiohttp.ClientTimeout(total=8)) as resp:
            if resp.status != 200:
                raise HAUnavailable(f"camera {entity_id}: HTTP {resp.status}")
            data = await resp.read()
        if len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
            raise HAUnavailable(f"camera {entity_id} did not return a JPEG")
        return data

    async def check(self) -> dict[str, Any]:
        """Settings > Services > Home Assistant's "Test connection": one round trip now. Never the token or the
        location: only whether HA answered, its version and how many entities it has."""
        if not self.connected:
            return {"ok": False, "error": "not connected to Home Assistant"}
        try:
            config = await self.command({"type": "get_config"}, timeout=8.0)
            states = await self.command({"type": "get_states"}, timeout=15.0)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e) or type(e).__name__}
        if isinstance(config, dict) and config.get("version"):
            self.version = str(config["version"])
        return {"ok": True, "version": self.version, "entities": len(states) if isinstance(states, list) else 0}

    async def assist_exposed(self) -> set[str]:
        """The entities Home Assistant's own voice settings expose to Assist ("Exposed to Assist"), for the Voice
        access page's import. Home Assistant 2023.5 and later."""
        res = await self.command({"type": "homeassistant/expose_entity/list"}, timeout=10.0)
        exposed = (res or {}).get("exposed_entities") if isinstance(res, dict) else None
        return {eid for eid, by in (exposed or {}).items()
                if isinstance(by, dict) and by.get("conversation") is True}

    async def track(self, entity_ids: set[str], domains: set[str] | None = None) -> None:
        """Watch a new set of entities (entities.yaml or a screen changed) and read the current state of any just
        added, entity or whole domain, so voice knows a light's state, and a screen can show it, before it next
        changes."""
        added = set(entity_ids) - (self._watch or set())
        new_domains = set(domains or ()) - self._watch_domains
        self.watch(entity_ids, domains)
        if not (added or new_domains) or not self.connected:
            return
        try:
            states = await self.command({"type": "get_states"}, timeout=15.0)
        except Exception as e:  # noqa: BLE001 - they fill in as they change
            log.warning("states for newly watched entities: %s", e)
            return
        for s in states or []:
            eid = s.get("entity_id") if isinstance(s, dict) else None
            if not isinstance(eid, str) or eid in self._states:
                continue
            if eid in added or eid.split(".", 1)[0] in new_domains:
                self._states[eid] = self._kept(s)

    async def snapshot(self) -> Snapshot:
        areas = await self.command({"type": "config/area_registry/list"})
        devices = await self.command({"type": "config/device_registry/list"})
        entities = await self.command({"type": "config/entity_registry/list"})
        states = await self.command({"type": "get_states"})
        return Snapshot.from_ha(areas, devices, entities, states)

    async def _read(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        async for m in ws:
            if m.type != aiohttp.WSMsgType.TEXT:
                continue
            data = json.loads(m.data)
            for item in data if isinstance(data, list) else [data]:
                self._handle(item)
        raise HAUnavailable("Home Assistant closed the connection")

    def _handle(self, m: dict[str, Any]) -> None:
        if m.get("type") == "result":
            fut = self._pending.get(m.get("id"))
            if fut and not fut.done():
                if m.get("success"):
                    fut.set_result(m.get("result"))
                else:
                    err = m.get("error") or {}
                    fut.set_exception(HAServiceError(err.get("message", "call failed"), str(err.get("code") or ""),
                                                     str(err.get("translation_key") or "")))
        elif m.get("type") == "event":
            ev = (m.get("event") or {})
            if ev.get("event_type") == "entity_registry_updated" and self._want_precision:
                self._reload_precision_soon()
                return
            if ev.get("event_type") != "state_changed":
                return
            d = ev.get("data") or {}
            eid = d.get("entity_id")
            if not self.watching(str(eid)):
                return
            new = d.get("new_state")
            if new is None:
                self._states.pop(eid, None)
            else:
                self._states[eid] = self._kept(new)
            if self.on_state:
                self.on_state(eid, self._states.get(eid))

    def _fail_pending(self, exc: Exception) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()
