# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A fake Home Assistant for evals and tests: serves a snapshot's states and records service calls.

It applies the obvious effect of each call (turn_on -> "on", brightness, cover position, climate target) so that a
follow-up "is it on?" sees the change. It also keeps weather forecasts, a media library and to-do lists in memory
(from `data`: the evals' evals/ha/fixtures.yaml) and answers the services that read and change them.

Calls that change something go in `calls`; read-only calls with a response (weather.get_forecasts,
todo.get_items) go in `queries`, so "no HA calls" still means nothing in the house changed.
"""
from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field
from typing import Any

from .base import HAServiceError, HAUnavailable
from .snapshot import Snapshot


@dataclass
class ServiceCall:
    domain: str
    service: str
    entity_ids: list[str]
    data: dict[str, Any] = field(default_factory=dict)


class FakeHA:
    def home_point(self) -> tuple[float, float] | None:
        return self.exact_home

    def __init__(self, snapshot: Snapshot | None = None, states: dict[str, Any] | None = None,
                 available: bool = True, home: Any = None, data: dict[str, Any] | None = None):
        self.home = home                # a ha.home.Home, or None
        self.exact_home: tuple[float, float] | None = None    # made-up points only (travel/fake.py FAKE_HOME)
        self.snapshot = snapshot or Snapshot()
        self.states: dict[str, dict[str, Any]] = copy.deepcopy(self.snapshot.states)
        d = copy.deepcopy(data or {})
        self.forecasts: dict[str, dict[str, list[dict[str, Any]]]] = d.get("forecasts") or {}
        self.todos: dict[str, list[dict[str, Any]]] = d.get("todo") or {}
        self.media: list[dict[str, Any]] = d.get("media_library") or []     # what search_media finds
        # "domain.service": an HA error code (service_not_found: the integration isn't installed), so a case can
        # make an action fail the way live HA does; a failed call is still recorded in `calls`
        self.service_errors: dict[str, str] = {str(k): str(v) for k, v in (d.get("service_errors") or {}).items()}
        for items in self.todos.values():
            for it in items:
                it.setdefault("uid", uuid.uuid5(uuid.NAMESPACE_OID, it["summary"]).hex[:12])
                it.setdefault("status", "needs_action")
        for eid, st in {**(d.get("states") or {}), **(states or {})}.items():
            self.set_state(eid, st)
        self.calls: list[ServiceCall] = []
        self.queries: list[ServiceCall] = []
        self.available = available

    @property
    def connected(self) -> bool:
        return self.available

    def set_state(self, entity_id: str, st: Any) -> None:
        if isinstance(st, dict):
            cur = self.states.setdefault(entity_id, {"state": "unknown", "attributes": {}})
            if "state" in st:
                cur["state"] = str(st["state"])
            cur["attributes"] = {**cur.get("attributes", {}), **(st.get("attributes") or {}),
                                 **{k: v for k, v in st.items() if k not in ("state", "attributes")}}
        else:
            cur = self.states.setdefault(entity_id, {"state": "unknown", "attributes": {}})
            # YAML reads a bare on/off as a bool
            cur["state"] = ("on" if st else "off") if isinstance(st, bool) else str(st)

    def state(self, entity_id: str) -> dict[str, Any] | None:
        if not self.available:
            return None
        return self.states.get(entity_id)

    async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None,
                           target: dict[str, Any] | None = None, return_response: bool = False) -> Any:
        if not self.available:
            raise HAUnavailable("not connected to Home Assistant")
        data = dict(data or {})
        ids = (target or {}).get("entity_id") or data.pop("entity_id", []) or []
        ids = [ids] if isinstance(ids, str) else list(ids)
        if return_response:
            self.queries.append(ServiceCall(domain, service, ids, data))
            return {eid: self._respond(eid, domain, service, data) for eid in ids}
        self.calls.append(ServiceCall(domain, service, ids, data))
        if (code := self.service_errors.get(f"{domain}.{service}")):
            raise HAServiceError(f"{domain}.{service} failed ({code})", code)
        for eid in ids:
            if domain == "todo":
                self._todo(eid, service, data)
            elif domain in ("media_player", "music_assistant"):
                self._media(eid, domain, service, data)
            else:
                self._apply(eid, domain, service, data)
        return None

    def _media(self, eid: str, domain: str, service: str, data: dict[str, Any]) -> None:
        st = self.states.get(eid)
        if st is None:
            raise HAUnavailable(f"Entity {eid} not found")
        a = st.setdefault("attributes", {})
        if (domain, service) == ("music_assistant", "transfer_queue"):
            src = self.states.get(str(data.get("source_player") or ""))
            if src is None or src.get("state") not in ("playing", "paused"):
                raise HAUnavailable("no queue to transfer")
            sa = src.setdefault("attributes", {})
            for k in ("media_title", "media_artist", "media_content_id"):
                a[k] = sa.get(k)
            st["state"] = "playing" if data.get("auto_play") else "paused"
            src["state"] = "idle"
        elif service == "play_media":
            if domain == "music_assistant":
                item = {"title": data.get("media_id"), "media_content_id": data.get("media_id")}
            else:
                item = next((m for m in self.media if m["media_content_id"] == data.get("media_content_id")), None)
                if item is None:
                    raise HAUnavailable(f"media {data.get('media_content_id')} not found")
            st["state"] = "playing"
            a.update({"media_title": item.get("title"), "media_artist": item.get("artist"),
                      "media_content_id": item.get("media_content_id")})
        elif service == "media_pause":
            st["state"] = "paused"
        elif service == "media_play":
            st["state"] = "playing"
        elif service == "media_stop":
            st["state"] = "idle"
        elif service == "volume_set":
            a["volume_level"] = data.get("volume_level")
        elif service in ("volume_up", "volume_down"):
            v = float(a.get("volume_level") or 0.3) + (0.1 if service == "volume_up" else -0.1)
            a["volume_level"] = round(max(0.0, min(1.0, v)), 2)

    # ---- services with a response, and to-do lists ----
    def _respond(self, eid: str, domain: str, service: str, data: dict[str, Any]) -> dict[str, Any]:
        st = self.states.get(eid)
        if st is None or st.get("state") in ("unavailable", "unknown") and domain == "weather":
            raise HAUnavailable(f"Entity {eid} is not available")
        if (domain, service) == ("weather", "get_forecasts"):
            kind = data.get("type", "daily")
            fc = self.forecasts.get(eid) or {}
            if kind not in fc:
                raise HAUnavailable(f"Weather entity {eid} does not support '{kind}' forecasts")
            return {"forecast": copy.deepcopy(fc[kind])}
        if (domain, service) == ("media_player", "search_media"):
            q = str(data.get("search_query") or "").lower()
            kinds = data.get("media_filter_classes") or []
            hits = [m for m in self.media if (q in m["title"].lower() or q in str(m.get("artist") or "").lower())
                    and (not kinds or m["media_class"] in kinds)]
            return {"result": [{k: v for k, v in m.items() if k != "artist"} | {"can_play": True} for m in hits]}
        if (domain, service) == ("todo", "get_items"):
            want = data.get("status")
            want = [want] if isinstance(want, str) else want
            return {"items": [copy.deepcopy(i) for i in self.todos.get(eid, []) if not want or i["status"] in want]}
        raise HAUnavailable(f"{domain}.{service} has no response")

    def _todo(self, eid: str, service: str, data: dict[str, Any]) -> None:
        if eid not in self.todos:
            raise HAUnavailable(f"Entity {eid} is not a to-do list")
        items = self.todos[eid]

        def find(ref: str) -> dict[str, Any]:
            for i in items:
                if ref in (i["uid"], i["summary"]):
                    return i
            raise HAUnavailable(f"Unable to find to-do list item: {ref}")

        if service == "add_item":
            items.append({"summary": data["item"], "uid": uuid.uuid4().hex[:12], "status": "needs_action",
                          **({"due": data["due_date"]} if data.get("due_date") else {})})
        elif service == "remove_item":
            refs = data["item"] if isinstance(data["item"], list) else [data["item"]]
            for i in [find(r) for r in refs]:
                items.remove(i)
        elif service == "update_item":
            i = find(data["item"])
            if data.get("rename"):
                i["summary"] = data["rename"]
            if data.get("status"):
                i["status"] = data["status"]
        elif service == "remove_completed_items":
            items[:] = [i for i in items if i["status"] != "completed"]
        else:
            raise HAUnavailable(f"todo.{service} is not supported by the fake")
        st = self.states.setdefault(eid, {"state": "0", "attributes": {}})
        st["state"] = str(sum(i["status"] == "needs_action" for i in items))

    def _apply(self, eid: str, domain: str, service: str, data: dict[str, Any]) -> None:
        st = self.states.setdefault(eid, {"state": "unknown", "attributes": {}})
        a = st.setdefault("attributes", {})
        if service == "turn_on":
            st["state"] = "on" if domain != "climate" else (a.get("hvac_modes", ["heat"])[-1])
            if "brightness_pct" in data:
                a["brightness"] = round(data["brightness_pct"] * 255 / 100)
            if "color_temp_kelvin" in data:
                a["color_temp_kelvin"] = data["color_temp_kelvin"]
            if "percentage" in data:
                a["percentage"] = data["percentage"]
        elif service == "turn_off":
            st["state"] = "off"
        elif service == "toggle":
            st["state"] = "off" if st["state"] == "on" else "on"
        elif service == "open_cover":
            st["state"], a["current_position"] = "open", 100
        elif service == "close_cover":
            st["state"], a["current_position"] = "closed", 0
        elif service == "set_cover_position":
            a["current_position"] = data.get("position")
            st["state"] = "closed" if data.get("position") == 0 else "open"
        elif service == "set_temperature":
            a["temperature"] = data.get("temperature")
        elif service == "set_hvac_mode":
            st["state"] = data.get("hvac_mode")
        elif domain == "lock" and service in ("lock", "unlock"):
            st["state"] = "locked" if service == "lock" else "unlocked"
        elif service == "set_percentage":
            a["percentage"] = data.get("percentage")
            st["state"] = "off" if data.get("percentage") == 0 else "on"

    def calls_for(self, entity_id: str) -> list[ServiceCall]:
        return [c for c in self.calls if entity_id in c.entity_ids]
