# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Resolve a spoken target ("my lamp", "the bathroom lights") to exposed entities. Never guesses."""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

from .entities import Exposed, Exposure, normalize

DOMAIN_WORDS = {
    "light": "light", "lights": "light", "lamps": "light",
    "shade": "cover", "shades": "cover", "blinds": "cover", "windows": "cover", "curtains": "cover",
    "fan": "fan", "fans": "fan",
}
FUZZY_THRESHOLD = 0.82
EVERYTHING_WORDS = {"everything", "all", "it all", "all of it", "all of everything", "everything else"}
# "all the lights", "every light", "all of the lamps in the house": with a room named, that room's lights; without one,
# never the whole house (the owner, Dec 18: no "all the lights" option). Voice changes one room at a time.
ALL_LIGHTS = re.compile(r"^(?:all|every|each)(?: of)?(?: the)? (?:lights?|lamps?)"
                        r"(?: (?:in the (?:whole )?house|everywhere|in every room|in all the rooms))?$")


@dataclass
class Resolution:
    status: str                       # ok | ambiguous | none | whole_house (every room asked: refused)
    entities: list[Exposed] = field(default_factory=list)
    candidates: list[Exposed] = field(default_factory=list)
    how: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


class Resolver:
    def __init__(self, exposure: Exposure):
        self.x = exposure
        self._names: list[tuple[str, Exposed]] = [
            (normalize(n), e) for e in exposure.entities.values() for n in e.names
        ]
        self._groups = {normalize(g): [exposure.entities[m] for m in members if m in exposure.entities]
                        for g, members in exposure.file.groups.items()}

    def resolve(self, target: str, room: str | None = None, device: str | None = None) -> Resolution:
        t = normalize(target)
        if not t:
            return Resolution("none", how="empty")

        # 1. "my X": the entity named X whose `mine` names the device being spoken to.
        if t.startswith("my "):
            rest = t[3:]
            mine = [e for n, e in self._names if n == rest and e.mine and e.mine == device]
            mine = _uniq(mine)
            if len(mine) == 1:
                return Resolution("ok", mine, how="mine")
            # "my lamp" with lamps that have `mine` set but are not named exactly "lamp"
            mine = _uniq([e for n, e in self._names if e.mine and e.mine == device and _token_subset(rest, n)])
            if len(mine) == 1:
                return Resolution("ok", mine, how="mine")
            t = rest

        # 2. explicit room: "bathroom lights", "the lamp in the bedroom", "lights in here"
        t, room_hint = self._split_room(t, room)
        scope = room_hint or room

        # a bare room name ("turn off the bathroom") means its lights
        whole_room = self.x.room_of_name(t)
        if whole_room and not any(n == t for n, _ in self._names):
            t, scope, room_hint = "lights", whole_room, whole_room
        # so does "everything in the bathroom" ("all", "it all") or "all the lights in the bathroom"
        if room_hint and (t in EVERYTHING_WORDS or ALL_LIGHTS.match(t)):
            t, scope = "lights", room_hint
        # no room named: every room is never one target
        elif t in EVERYTHING_WORDS or ALL_LIGHTS.match(t):
            return Resolution("whole_house", how="every room")

        # 3. groups
        if t in self._groups and self._groups[t]:
            return Resolution("ok", self._groups[t], how="group")

        # 4. exact names: in scope room first, then anywhere (only if no room was named)
        exact = _uniq([e for n, e in self._names if n == t])
        if exact:
            in_scope = [e for e in exact if e.room == scope]
            if len(in_scope) == 1:
                return Resolution("ok", in_scope, how="exact-room")
            if len(in_scope) > 1:
                return Resolution("ambiguous", candidates=in_scope, how="exact-room")
            if room_hint:
                pass  # a room was named and nothing in it has this name: fall through to class match
            elif len(exact) == 1:
                return Resolution("ok", exact, how="exact")
            else:
                return Resolution("ambiguous", candidates=exact, how="exact")

        # 5. a class of things in a room: "the lights" / "bathroom lights" -> every light there
        if t in DOMAIN_WORDS and scope:
            dom = DOMAIN_WORDS[t]
            # a security device (a garage door is a cover) never comes in with "the shades": it must be named
            ents = [e for e in self.x.in_room(scope) if not e.security and (e.domain == dom
                    or (dom == "light" and e.domain == "switch" and "light" in " ".join(e.names).lower()))]
            if ents:
                return Resolution("ok", ents, how="room-class")

        # 6. partial names: "lamp" -> left lamp / right lamp
        part = _uniq([e for n, e in self._names if _token_subset(t, n)])
        if scope:
            part_scope = [e for e in part if e.room == scope]
            if part_scope or room_hint:
                part = part_scope
        if len(part) == 1:
            return Resolution("ok", part, how="partial")
        if len(part) > 1:
            return Resolution("ambiguous", candidates=part, how="partial")

        # 7. fuzzy, above a threshold
        best: list[tuple[float, Exposed]] = []
        for n, e in self._names:
            if room_hint and e.room != room_hint:
                continue
            r = difflib.SequenceMatcher(None, t, n).ratio()
            if r >= FUZZY_THRESHOLD:
                best.append((r, e))
        best.sort(key=lambda p: -p[0])
        fz = _uniq([e for _, e in best])
        if len(fz) == 1:
            return Resolution("ok", fz, how="fuzzy")
        if len(fz) > 1:
            top = best[0][0]
            close = _uniq([e for r, e in best if top - r < 0.03])
            if len(close) == 1:
                return Resolution("ok", close, how="fuzzy")
            return Resolution("ambiguous", candidates=close, how="fuzzy")
        return Resolution("none", how="no match")

    def _split_room(self, t: str, here: str | None) -> tuple[str, str | None]:
        m = re.match(r"^(.*?)\s+(?:in|on|from)\s+(?:the\s+)?(.+)$", t)
        if m:
            r = self._room_named(m.group(2), here)
            if r:
                return m.group(1).strip(), r
        # leading room name: "bathroom lights", "bedroom fan"
        for r in self.x.file.rooms.values():
            for name in sorted([*r.names, r.id], key=len, reverse=True):
                k = normalize(name)
                if t.startswith(k + " ") and t[len(k) + 1:]:
                    rest = t[len(k) + 1:]
                    # don't split an entity's own name ("bedroom ac" might be a name)
                    if any(n == t for n, _ in self._names):
                        return t, None
                    return rest, (here if k == "in here" else r.id)
        return t, None

    def _room_named(self, spoken: str, here: str | None) -> str | None:
        k = normalize(spoken)
        if k in ("here", "this room", "in here") and here:
            return here
        return self.x.room_of_name(k)


def _token_subset(t: str, name: str) -> bool:
    a, b = t.split(), name.split()
    if not a:
        return False
    singular = lambda w: w[:-1] if w.endswith("s") and len(w) > 3 else w
    bs = {singular(w) for w in b}
    return all(singular(w) in bs for w in a)


def _uniq(es: list[Exposed]) -> list[Exposed]:
    seen, out = set(), []
    for e in es:
        if e.entity_id not in seen:
            seen.add(e.entity_id)
            out.append(e)
    return out
