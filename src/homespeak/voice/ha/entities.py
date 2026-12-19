# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The entity file (entities.yaml): the only entities voice can see, grouped by room, with spoken names."""
from __future__ import annotations

import fnmatch
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import safety
from .snapshot import Snapshot

# Never brought in by an area include, only by listing them by name. Scenes and scripts are here because one can
# unlock or open something (safe mode refuses a scene that lists a security device; a script's steps can't be seen).
# Media players (#7) because a room is full of TVs and hubs that aren't the speaker anyone means.
NAME_ONLY_DOMAINS = {"lock", "alarm_control_panel", "scene", "script", "media_player"}   # speakers: by name too
NAME_ONLY_DEVICE_CLASSES = {"garage", "garage_door", "gate", "door"}
ENTITY_KEYS = {"names", "mine", "read_only", "confirm", "security", "default"}


class EntityFileError(ValueError):
    pass


@dataclass
class Exposed:
    entity_id: str
    room: str
    names: list[str]
    mine: str | None = None
    read_only: bool = False
    confirm: bool = False
    listed: bool = False          # named under entities:, not only from an area include
    security: str | None = None   # safe-mode class (lock, garage, status) when exposed; see ha/safety.py
    security_set: str | None = None   # the owner's `security:` from the file, if any (none included)
    default: bool = False         # the room's usual one of its kind when several (a speaker: `default: true`)

    @property
    def domain(self) -> str:
        return self.entity_id.split(".", 1)[0]


@dataclass
class Room:
    id: str
    names: list[str]
    include_area: str | None
    exclude: list[str]
    entities: dict[str, dict[str, Any]]


@dataclass
class EntityFile:
    path: Path | None
    version: int
    domains: list[str]
    rooms: dict[str, Room]
    groups: dict[str, list[str]]
    text_hash: str
    safe_mode: bool = True        # changed only in this file, never by voice

    @classmethod
    def parse(cls, text: str, path: Path | None = None) -> "EntityFile":
        data = yaml.safe_load(text) or {}
        if data.get("version") != 1:
            raise EntityFileError("version must be 1")
        domains = list(data.get("domains") or [])
        if not domains:
            raise EntityFileError("domains: must list at least one domain")
        rooms: dict[str, Room] = {}
        for rid, r in (data.get("rooms") or {}).items():
            r = r or {}
            ents = {}
            for eid, e in (r.get("entities") or {}).items():
                if "." not in eid:
                    raise EntityFileError(f"{rid}: {eid!r} is not an entity id")
                e = e or {}
                unknown = set(e) - ENTITY_KEYS
                if unknown:
                    raise EntityFileError(f"{eid}: unknown keys {sorted(unknown)}")
                sec = e.get("security")
                if sec is not None and sec not in safety.CLASSES:
                    raise EntityFileError(f"{eid}: security must be one of {list(safety.CLASSES)}")
                if sec == "none" and eid.split(".", 1)[0] in safety.ALWAYS_SECURE_DOMAINS:
                    raise EntityFileError(f"{eid}: a {eid.split('.', 1)[0]} is always a security device")
                if e.get("mine") is not None and not isinstance(e.get("mine"), str):
                    raise EntityFileError(f"{eid}: mine must be a device name (\"my ...\" said at that device)")
                ents[eid] = e
            rooms[rid] = Room(id=rid, names=[str(n) for n in (r.get("names") or [rid])],
                              include_area=r.get("include_area"), exclude=list(r.get("exclude") or []),
                              entities=ents)
        groups = {str(k): list(v) for k, v in (data.get("groups") or {}).items()}
        safe_mode = data.get("safe_mode", True)
        if not isinstance(safe_mode, bool):
            raise EntityFileError("safe_mode must be true or false")
        return cls(path=path, version=1, domains=domains, rooms=rooms, groups=groups,
                   text_hash=hashlib.sha256(text.encode()).hexdigest()[:12], safe_mode=safe_mode)

    def merged(self, other: "EntityFile") -> "EntityFile":
        """This file with another's rooms and groups added (evals add devices the house file doesn't list yet).
        This file's safe_mode stands."""
        rooms = dict(self.rooms)
        for rid, r in other.rooms.items():
            if rid in rooms:
                base = rooms[rid]
                rooms[rid] = Room(rid, base.names, base.include_area, base.exclude, {**base.entities, **r.entities})
            else:
                rooms[rid] = r
        return EntityFile(path=self.path, version=1, domains=sorted({*self.domains, *other.domains}), rooms=rooms,
                          groups={**self.groups, **other.groups}, text_hash=f"{self.text_hash}+{other.text_hash}",
                          safe_mode=self.safe_mode)

    @classmethod
    def load(cls, path: str | Path) -> "EntityFile":
        p = Path(path)
        return cls.parse(p.read_text(), p)

    def expose(self, snap: Snapshot) -> "Exposure":
        """Apply the file to a registry snapshot: what voice actually sees, plus problems found."""
        out: dict[str, Exposed] = {}
        problems: list[str] = []
        included_by_area: dict[str, list[str]] = {}
        known = snap.all_entity_ids()
        for room in self.rooms.values():
            if room.include_area:
                if room.include_area not in snap.areas:
                    problems.append(f"{room.id}: area {room.include_area!r} does not exist in HA")
                got = []
                for eid in sorted(known):
                    dom = eid.split(".", 1)[0]
                    if dom not in self.domains or dom in NAME_ONLY_DOMAINS:
                        continue
                    if snap.area_of(eid) != room.include_area or not snap.enabled(eid):
                        continue
                    dc = ((snap.states.get(eid) or {}).get("attributes") or {}).get("device_class")
                    if dom == "cover" and dc in NAME_ONLY_DEVICE_CLASSES:
                        continue
                    if any(fnmatch.fnmatch(eid, pat) for pat in room.exclude):
                        continue
                    got.append(eid)
                    if eid in out and out[eid].room != room.id:
                        continue
                    out[eid] = Exposed(eid, room.id, [snap.friendly_name(eid)])
                included_by_area[room.id] = got
            for eid, e in room.entities.items():
                if eid not in known:
                    problems.append(f"{room.id}: {eid} is not in HA")
                names = [str(n) for n in (e.get("names") or [])] or [snap.friendly_name(eid)]
                if eid in out and out[eid].listed and out[eid].room != room.id:
                    problems.append(f"{eid} is listed in both {out[eid].room} and {room.id}")
                out[eid] = Exposed(eid, room.id, names, mine=e.get("mine"),
                                   read_only=bool(e.get("read_only")), confirm=bool(e.get("confirm")),
                                   listed=True, security_set=e.get("security"), default=bool(e.get("default")))
        # safe-mode classes: every security device HA knows of (scenes and groups may list ones voice can't see)
        secure_ids = {eid for eid in snap.all_entity_ids()
                      if safety.infer(eid, (), (snap.states.get(eid) or {}).get("attributes"))}
        for _ in range(2):          # twice: a scene listing a device only its spoken names mark as a garage door
            for ex in out.values():
                attrs = (snap.states.get(ex.entity_id) or {}).get("attributes") or {}
                inferred = safety.infer(ex.entity_id, ex.names, attrs, secure_ids)
                ex.security = safety.effective_class(ex.security_set, inferred, ex.entity_id, ex.names, attrs,
                                                     secure_ids)
            secure_ids |= {eid for eid, ex in out.items() if ex.security}
        for g, members in self.groups.items():
            for m in members:
                if m not in out:
                    problems.append(f"group {g!r}: {m} is not exposed")
        # names used twice in one room
        for room in self.rooms:
            seen: dict[str, str] = {}
            for ex in out.values():
                if ex.room != room:
                    continue
                for n in ex.names:
                    k = normalize(n)
                    if k in seen and seen[k] != ex.entity_id:
                        problems.append(f"{room}: name {n!r} is used by {seen[k]} and {ex.entity_id}")
                    seen[k] = ex.entity_id
        return Exposure(self, out, problems, included_by_area, secure_ids)


@dataclass
class Exposure:
    file: EntityFile
    entities: dict[str, Exposed]
    problems: list[str] = field(default_factory=list)
    included_by_area: dict[str, list[str]] = field(default_factory=dict)
    secure_ids: set[str] = field(default_factory=set)    # every security device in the snapshot

    @property
    def safe_mode(self) -> bool:
        return self.file.safe_mode

    def in_room(self, room: str) -> list[Exposed]:
        return [e for e in self.entities.values() if e.room == room]

    def room_of_name(self, spoken: str) -> str | None:
        k = normalize(spoken)
        for r in self.file.rooms.values():
            if k in {normalize(n) for n in r.names} or k == normalize(r.id):
                return r.id
        return None


_FILLER = ("the ", "a ", "an ")


def normalize(s: str) -> str:
    s = s.lower().strip()
    for ch in ",.?!\"":
        s = s.replace(ch, "")
    s = s.replace("’", "'").replace("-", " ")
    s = " ".join(s.split())
    changed = True
    while changed:
        changed = False
        for f in _FILLER:
            if s.startswith(f):
                s = s[len(f):]
                changed = True
    return s
