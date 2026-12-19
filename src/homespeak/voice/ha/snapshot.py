# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A Home Assistant registry snapshot: areas, devices, entities and states.

Taken from live HA by `voice-ents snapshot`, served by the fake HA in evals, and used to expand area includes.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# zone.home, people and trackers carry exact coordinates: snapshots (saved to disk, and to the repo for the
# evals) never keep them
LOCATION_ATTRS = frozenset({"latitude", "longitude", "gps_accuracy", "radius", "altitude"})


@dataclass
class Snapshot:
    areas: dict[str, str] = field(default_factory=dict)           # area_id -> name
    device_area: dict[str, str | None] = field(default_factory=dict)   # device_id -> area_id
    entities: dict[str, dict[str, Any]] = field(default_factory=dict)  # entity_id -> registry entry
    states: dict[str, dict[str, Any]] = field(default_factory=dict)    # entity_id -> {state, attributes}
    devices: dict[str, str] = field(default_factory=dict)              # device_id -> name (the Voice access page)

    def area_of(self, entity_id: str) -> str | None:
        e = self.entities.get(entity_id) or {}
        if e.get("area_id"):
            return e["area_id"]
        dev = e.get("device_id")
        return self.device_area.get(dev) if dev else None

    def friendly_name(self, entity_id: str) -> str:
        st = self.states.get(entity_id) or {}
        name = (st.get("attributes") or {}).get("friendly_name")
        if name:
            return name
        e = self.entities.get(entity_id) or {}
        return e.get("name") or e.get("original_name") or entity_id.split(".", 1)[1].replace("_", " ")

    def all_entity_ids(self) -> set[str]:
        return set(self.entities) | set(self.states)

    def enabled(self, entity_id: str) -> bool:
        e = self.entities.get(entity_id) or {}
        return not e.get("disabled_by") and not e.get("hidden_by")

    @classmethod
    def from_ha(cls, areas: list, devices: list, entities: list, states: list) -> "Snapshot":
        keep = ("entity_id", "area_id", "device_id", "name", "original_name", "disabled_by", "hidden_by", "platform",
                "entity_category", "aliases")
        return cls(
            areas={a["area_id"]: a.get("name", a["area_id"]) for a in areas},
            device_area={d["id"]: d.get("area_id") for d in devices},
            devices={d["id"]: str(d.get("name_by_user") or d.get("name") or d["id"]) for d in devices},
            entities={e["entity_id"]: {k: e.get(k) for k in keep} for e in entities},
            states={s["entity_id"]: {"state": s.get("state"), "attributes": {
                        k: v for k, v in (s.get("attributes") or {}).items() if k not in LOCATION_ATTRS}}
                    for s in states},
        )

    def to_json(self) -> dict[str, Any]:
        out = {"areas": self.areas, "device_area": self.device_area, "entities": self.entities,
               "states": self.states}
        if self.devices:
            out["devices"] = self.devices
        return out

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "Snapshot":
        return cls(areas=d.get("areas", {}), device_area=d.get("device_area", {}),
                   entities=d.get("entities", {}), states=d.get("states", {}), devices=d.get("devices", {}))

    @classmethod
    def load(cls, path: str | Path) -> "Snapshot":
        return cls.from_json(json.loads(Path(path).read_text()))

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.to_json(), indent=1, sort_keys=True))
