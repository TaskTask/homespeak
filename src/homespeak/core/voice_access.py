# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Voice access: which Home Assistant entities voice can use, as the web page shows and changes it (D69).

entities.yaml stays the only list of what voice can see (AGENTS.md). This module reads it against HA's registries
(the same `EntityFile.expose` the voice engine runs, so the page shows exactly what voice sees) and turns the page's
toggles into small edits of that file: an entity turned on is listed by id in the room for its HA area; one turned
off is unlisted (and excluded, if its room's `include_area` would still bring it in). The file is edited
round-trip (ruamel.yaml), so comments, groups, `mine:`, `default:` and `security:` stay as written, and every save
goes through Store.commit (checked by the voice loader, kept in .history/).

Safe mode is not a toggle here: locks, garage doors, alarm panels and door openers stay status-and-lock/close-only
whatever is turned on (ha/safety.py), and nothing here writes `security:` or `safe_mode:`."""
from __future__ import annotations

import fnmatch
import io
import re
from dataclasses import dataclass
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from ..voice.ha import safety
from ..voice.ha.entities import EntityFile, EntityFileError, Exposure, normalize
from ..voice.ha.snapshot import Snapshot

# What the "missing" hint looks for: the things people expect "the kitchen lights" to reach.
HINT_DOMAINS = ("light", "switch", "cover")
NO_AREA_ROOM = "house"          # an entity with no HA area goes in this room (names: house, home)
MAX_NAMES = 12
MAX_NAME_LEN = 60
# Scripts can do anything and their steps can't be checked (ha/entities.py), so a script is turned on for voice by a
# person on the page, never by an API token.
PERSON_ONLY_DOMAINS = {"script"}


class VoiceAccessError(ValueError):
    pass


def _yaml() -> YAML:
    y = YAML()
    y.preserve_quotes = True
    y.width = 4096                # never wrap: a wrapped flow list would come back with trailing spaces
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def load_doc(text: str) -> CommentedMap:
    doc = _yaml().load(text or "") or CommentedMap()
    if not isinstance(doc, CommentedMap):
        raise VoiceAccessError("entities.yaml is not a mapping")
    return doc


def dump_doc(doc: CommentedMap) -> str:
    buf = io.StringIO()
    _yaml().dump(doc, buf)
    return buf.getvalue()


def _norm_line(line: str) -> str:
    line = re.sub(r"\{\s+", "{", line)
    line = re.sub(r"\s+\}", "}", line)
    return " ".join(line.split())


def keep_layout(original: str, new: str) -> str:
    """ruamel writes `{a: 1}` for `{ a: 1 }` and re-spaces comments: a line that means the same as one of the
    original's comes back exactly as it was written, so a save changes only the lines it has to."""
    by_norm: dict[str, str] = {}
    for ln in original.splitlines():
        by_norm.setdefault(_norm_line(ln), ln)
    out = [by_norm.get(_norm_line(ln), ln) for ln in new.splitlines()]
    return "\n".join(out) + ("\n" if new.endswith("\n") else "")


def _flow(items: list[str]) -> CommentedSeq:
    s = CommentedSeq(items)
    s.fa.set_flow_style()
    return s


def clean_names(names: Any) -> list[str]:
    """Spoken names from the page: trimmed, no duplicates, a few at most."""
    if names is None:
        return []
    if isinstance(names, str):
        names = names.split(",")
    if not isinstance(names, list):
        raise VoiceAccessError("names must be a list of words")
    out: list[str] = []
    seen: set[str] = set()
    for n in names:
        n = " ".join(str(n or "").split())
        if not n:
            continue
        if len(n) > MAX_NAME_LEN:
            raise VoiceAccessError(f"{n[:20]}…: a spoken name is at most {MAX_NAME_LEN} characters")
        if any(c in n for c in "{}[]#\n"):
            raise VoiceAccessError(f"{n!r}: a spoken name is plain words")
        k = normalize(n)
        if k and k not in seen:
            seen.add(k)
            out.append(n)
    if len(out) > MAX_NAMES:
        raise VoiceAccessError(f"at most {MAX_NAMES} spoken names")
    return out


def room_id_for_area(name: str) -> str:
    """A room id from an HA area's name: lowercase words, as entities.yaml's rooms are ("family room")."""
    rid = " ".join(re.sub(r"[^a-z0-9' ]+", " ", (name or "").lower()).split())
    return rid or NO_AREA_ROOM


@dataclass
class View:
    """What the page shows: every HA entity with whether voice uses it, and the room it is in for voice."""
    snapshot: Snapshot
    file: EntityFile
    exposure: Exposure

    def room_for_area(self, area_id: str | None) -> str:
        """The room an entity in this HA area joins when turned on: the room that includes the area, else the room
        named like the area, else a new room named after it."""
        if not area_id:
            return NO_AREA_ROOM
        for r in self.file.rooms.values():
            if r.include_area == area_id:
                return r.id
        area_name = self.snapshot.areas.get(area_id, area_id)
        keys = {normalize(area_name), normalize(area_id.replace("_", " "))}
        for r in self.file.rooms.values():
            if normalize(r.id) in keys or keys & {normalize(n) for n in r.names}:
                return r.id
        return room_id_for_area(area_name)

    def used_areas(self) -> set[str]:
        """HA areas Homespeak already uses for voice: a room includes it, or something voice uses is in it."""
        out = {r.include_area for r in self.file.rooms.values() if r.include_area}
        for eid in self.exposure.entities:
            a = self.snapshot.area_of(eid)
            if a:
                out.add(a)
        return out

    def excluded_on_purpose(self, eid: str) -> bool:
        """Left out by a room's `exclude:` for the area it includes: someone decided, so it's no gap."""
        area = self.snapshot.area_of(eid)
        return any(r.include_area and r.include_area == area and any(fnmatch.fnmatch(eid, p) for p in r.exclude)
                   for r in self.file.rooms.values())

    def missing(self) -> list[str]:
        """Lights, switches and covers in an area voice already uses that voice can't use, e.g. a kitchen light
        when the kitchen only lists its speaker."""
        areas = self.used_areas()
        out = []
        for eid in sorted(self.snapshot.all_entity_ids()):
            if eid.split(".", 1)[0] not in HINT_DOMAINS or eid in self.exposure.entities:
                continue
            reg = self.snapshot.entities.get(eid) or {}
            if not self.snapshot.enabled(eid) or reg.get("entity_category"):
                continue
            if self.snapshot.area_of(eid) in areas and not self.excluded_on_purpose(eid):
                out.append(eid)
        return out

    def security_of(self, eid: str) -> str | None:
        ex = self.exposure.entities.get(eid)
        if ex is not None:
            return ex.security
        attrs = (self.snapshot.states.get(eid) or {}).get("attributes") or {}
        return safety.infer(eid, (), attrs, self.exposure.secure_ids)

    def to_json(self) -> dict[str, Any]:
        snap, x = self.snapshot, self.exposure
        missing = set(self.missing())
        ids = sorted(snap.all_entity_ids() | set(x.entities))
        rows = []
        for eid in ids:
            reg = snap.entities.get(eid) or {}
            ex = x.entities.get(eid)
            area = snap.area_of(eid)
            dev = reg.get("device_id")
            listed = ex is not None and ex.listed
            rows.append({
                "entity_id": eid,
                "domain": eid.split(".", 1)[0],
                "name": snap.friendly_name(eid),
                "area_id": area or "",
                "device_id": dev or "",
                "on": ex is not None,
                "room": ex.room if ex else self.room_for_area(area),
                "names": list(ex.names) if (ex and listed and self._has_names(eid)) else [],
                "via": ("listed" if listed else "area") if ex else "",
                "read_only": bool(ex and ex.read_only),
                "security": self.security_of(eid) or "",
                "category": str(reg.get("entity_category") or ""),
                "hidden": not snap.enabled(eid),
                "in_ha": eid in snap.all_entity_ids(),
                "aliases": [str(a) for a in (reg.get("aliases") or []) if a],
                "missing": eid in missing,
            })
        devices = {d: {"id": d, "name": name, "area_id": snap.device_area.get(d) or ""}
                   for d, name in snap.devices.items()}
        for r in rows:              # devices the registry names but the snapshot doesn't (older snapshots)
            if r["device_id"] and r["device_id"] not in devices:
                devices[r["device_id"]] = {"id": r["device_id"], "name": "", "area_id": snap.device_area.get(
                    r["device_id"]) or ""}
        return {
            "safe_mode": self.file.safe_mode,
            "areas": sorted(({"id": a, "name": n} for a, n in snap.areas.items()), key=lambda a: a["name"].lower()),
            "devices": sorted(devices.values(), key=lambda d: (d["name"] or d["id"]).lower()),
            "rooms": [{"id": r.id, "names": r.names, "include_area": r.include_area or ""}
                      for r in self.file.rooms.values()],
            "entities": rows,
            "missing": sorted(missing),
            "voice_count": len(x.entities),
            "problems": x.problems,
        }

    def _has_names(self, eid: str) -> bool:
        for r in self.file.rooms.values():
            if eid in r.entities:
                return bool((r.entities[eid] or {}).get("names"))
        return False


def view(text: str, snap: Snapshot) -> View:
    try:
        ef = EntityFile.parse(text)
    except (EntityFileError, Exception) as e:  # noqa: BLE001 - yaml errors too
        raise VoiceAccessError(f"entities.yaml: {e}") from None
    return View(snap, ef, ef.expose(snap))


def apply_changes(text: str, snap: Snapshot, changes: list[dict[str, Any]], *, person: bool = True) -> tuple[str, str]:
    """entities.yaml's text with the page's changes in it, and a short summary for history. Each change is
    {entity_id, on: bool, names?: [...], room?: "kitchen"} (room: where one turned on goes, when not the room for
    its HA area). `person` is false for an API token (no scripts)."""
    if not isinstance(changes, list) or not changes:
        raise VoiceAccessError("no changes")
    v = view(text, snap)
    doc = load_doc(text)
    rooms = doc.setdefault("rooms", CommentedMap())
    if rooms is None:
        rooms = doc["rooms"] = CommentedMap()
    on_n = off_n = named_n = 0
    for c in changes:
        if not isinstance(c, dict):
            raise VoiceAccessError("each change is an object")
        eid = str(c.get("entity_id") or "")
        if not re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+", eid):
            raise VoiceAccessError(f"{eid!r} is not an entity id")
        want = c.get("on")
        if not isinstance(want, bool):
            raise VoiceAccessError(f"{eid}: on must be true or false")
        has_names = "names" in c
        names = clean_names(c.get("names")) if has_names else None
        now = v.exposure.entities.get(eid)
        listed_in = _listed_room(rooms, eid)
        if want:
            if eid not in v.snapshot.all_entity_ids() and now is None:
                raise VoiceAccessError(f"{eid} is not in Home Assistant")
            if not person and eid.split(".", 1)[0] in PERSON_ONLY_DOMAINS and now is None:
                raise VoiceAccessError(f"{eid}: a script is turned on for voice by a person on the page")
            if now is not None and not has_names:
                continue
            if now is None:
                on_n += 1
            else:
                named_n += 1
            rid = listed_in or (now.room if now else v.room_for_area(v.snapshot.area_of(eid)))
            if c.get("room") and now is None:
                rid = room_id_for_area(str(c["room"]))
            room = _room(rooms, rid, v.snapshot)
            _unexclude(room, eid)
            ents = room.get("entities")
            if ents is None:
                ents = room["entities"] = CommentedMap()
            entry = ents.get(eid)
            if entry is None:
                entry = ents[eid] = CommentedMap()
            if has_names:
                if names:
                    entry["names"] = _flow(names)
                elif "names" in entry:
                    del entry["names"]
        else:
            if now is None and listed_in is None:
                continue
            off_n += 1
            for room in rooms.values():
                if not isinstance(room, dict):
                    continue
                ents = room.get("entities")
                if isinstance(ents, dict) and eid in ents:
                    del ents[eid]
                    if not ents:
                        del room["entities"]
            area = v.snapshot.area_of(eid)
            for room in rooms.values():
                if isinstance(room, dict) and room.get("include_area") and room.get("include_area") == area \
                        and eid in v.exposure.included_by_area.get(_room_key(rooms, room), []):
                    ex = room.get("exclude")
                    if ex is None:
                        ex = room["exclude"] = CommentedSeq()
                    if eid not in ex:
                        ex.append(eid)
            _drop_from_groups(doc, eid)
    if not (on_n or off_n or named_n):
        return text, "voice access: no change"
    out = keep_layout(text, dump_doc(doc))
    try:
        EntityFile.parse(out)
    except EntityFileError as e:
        raise VoiceAccessError(str(e)) from None
    parts = [f"{n} {w}" for n, w in ((on_n, "on"), (off_n, "off"), (named_n, "renamed")) if n]
    return out, "voice access: " + (", ".join(parts) or "no change")


def _room_key(rooms: CommentedMap, room: Any) -> str:
    return next(str(k) for k, r in rooms.items() if r is room)


def _listed_room(rooms: CommentedMap, eid: str) -> str | None:
    for rid, room in rooms.items():
        if isinstance(room, dict) and isinstance(room.get("entities"), dict) and eid in room["entities"]:
            return str(rid)
    return None


def _room(rooms: CommentedMap, rid: str, snap: Snapshot) -> CommentedMap:
    room = rooms.get(rid)
    if room is None:
        names = ["house", "home"] if rid == NO_AREA_ROOM else [rid]
        room = rooms[rid] = CommentedMap()
        room["names"] = _flow(names)
    return room


def _unexclude(room: CommentedMap, eid: str) -> None:
    ex = room.get("exclude")
    if isinstance(ex, list) and eid in ex:
        ex.remove(eid)
        if not ex:
            del room["exclude"]


def _drop_from_groups(doc: CommentedMap, eid: str) -> None:
    groups = doc.get("groups")
    if not isinstance(groups, dict):
        return
    for g in list(groups):
        members = groups[g]
        if isinstance(members, list) and eid in members:
            members.remove(eid)
            if not members:
                del groups[g]
    if not groups:
        del doc["groups"]


def assist_import(v: View, exposed: set[str]) -> dict[str, Any]:
    """HA's "Exposed to Assist" as a starting point: what HA exposes that voice can't use yet (with HA's aliases as
    spoken names), how many it exposes that voice already uses, and what voice uses that HA doesn't expose. Nothing
    is applied here; the page sends what the person keeps as ordinary changes."""
    snap = v.snapshot
    add = []
    for eid in sorted(exposed):
        if eid in v.exposure.entities or eid not in snap.all_entity_ids():
            continue
        reg = snap.entities.get(eid) or {}
        add.append({"entity_id": eid, "name": snap.friendly_name(eid), "area_id": snap.area_of(eid) or "",
                    "room": v.room_for_area(snap.area_of(eid)),
                    "names": clean_names([a for a in (reg.get("aliases") or []) if a][:MAX_NAMES]),
                    "security": v.security_of(eid) or ""})
    return {"add": add, "already": sorted(e for e in exposed if e in v.exposure.entities),
            "only_here": sorted(e for e in v.exposure.entities if e not in exposed)}
