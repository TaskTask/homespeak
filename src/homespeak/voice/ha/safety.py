# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Safe mode (#8): locks, garage doors and other security devices answer status questions and move only in their
safe direction (lock, close). Everything else is refused here, on the server, before Home Assistant is called,
whatever the model asks for.

Safe mode is set in entities.yaml (`safe_mode:`, on when absent) and never by voice: no tool can change it.

Who is talking (speaker recognition, voice/speakers/, nightstand-voice #14) is never an input here, and never will
be: a voice can be recorded or imitated, so it must not unlock, open, disarm or allow anything. The check below takes
only the entity and the service (tests/test_speakers.py keeps it that way).

Each exposed entity has a security class, set with `security:` in entities.yaml or worked out from HA:

  lock    -> only lock.lock                     (any lock.* entity)
  garage  -> only cover.close_cover             (a cover with device_class garage, gate or door, or named so)
  status  -> no control at all, status only     (alarm panels; switches or buttons that work a door opener;
                                                 scenes and groups whose members include a security device)
  none    -> not a security device              (an owner's explicit "I checked it" for a scene or a cover;
                                                 not allowed for locks or alarm panels)

The check is an allowlist of (domain, service) pairs per class, applied to the service actually about to be called,
so toggle, set_position, stop, turn_on on a cover, and anything added later are refused unless they are listed.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

CLASSES = ("lock", "garage", "status", "none")
SAFE_SERVICES: dict[str, frozenset[tuple[str, str]]] = {
    "lock": frozenset({("lock", "lock")}),
    "garage": frozenset({("cover", "close_cover")}),
    "status": frozenset(),
}
ALWAYS_SECURE_DOMAINS = {"lock": "lock", "alarm_control_panel": "status"}
GARAGE_DEVICE_CLASSES = {"garage", "garage_door", "gate", "door"}
_COVER_WORDS = re.compile(r"\b(garage|gate)\b", re.I)
_OPENER_WORDS = re.compile(r"\b(garage door|garage opener|door opener|gate|deadbolt|door lock|door strike)\b", re.I)
OPENER_DOMAINS = {"switch", "button", "input_boolean", "input_button"}


def _text(entity_id: str, names: Iterable[str], attrs: dict[str, Any]) -> str:
    return " ".join([entity_id.split(".", 1)[-1].replace("_", " "), *names, str(attrs.get("friendly_name") or "")])


def members(attrs: dict[str, Any]) -> list[str]:
    """The entity ids a scene or group state lists in its entity_id attribute."""
    m = attrs.get("entity_id")
    if isinstance(m, str):
        return [m]
    return [str(x) for x in m] if isinstance(m, (list, tuple)) else []


def infer(entity_id: str, names: Iterable[str] = (), attrs: dict[str, Any] | None = None,
          secure_ids: Iterable[str] = ()) -> str | None:
    """The security class HA's data implies for an entity, or None. `secure_ids`: entities known to be security
    devices, for scenes and groups that list them."""
    attrs = attrs or {}
    dom = entity_id.split(".", 1)[0]
    if dom in ALWAYS_SECURE_DOMAINS:
        return ALWAYS_SECURE_DOMAINS[dom]
    text = _text(entity_id, names, attrs)
    if dom == "cover" and (attrs.get("device_class") in GARAGE_DEVICE_CLASSES or _COVER_WORDS.search(text)):
        return "garage"
    if dom in OPENER_DOMAINS and _OPENER_WORDS.search(text):
        return "status"
    sec = set(secure_ids)
    for m in members(attrs):
        if m in sec or m.split(".", 1)[0] in ALWAYS_SECURE_DOMAINS:
            return "status"
    return None


def effective_class(explicit: str | None, at_expose: str | None, entity_id: str, names: Iterable[str],
                    live_attrs: dict[str, Any] | None, secure_ids: Iterable[str]) -> str | None:
    """The class in force now: the owner's `security:` if set, else whatever the snapshot or HA's live state imply
    (live state can only add a class the snapshot missed, never remove one)."""
    if explicit:
        return None if explicit == "none" else explicit
    return at_expose or infer(entity_id, names, live_attrs, secure_ids)


def allowed(cls: str | None, domain: str, service: str) -> bool:
    return cls is None or (domain, service) in SAFE_SERVICES.get(cls, frozenset())


def refusal_text(cls: str, name: str) -> str:
    if cls == "lock":
        return f"Safe mode: I can't unlock the {name} from here. Voice can only lock it or say if it's locked."
    if cls == "garage":
        return f"Safe mode: I can't open the {name} from here. Voice can only close it or say if it's open."
    return f"Safe mode: I can't change the {name} from here. Voice can only say how it is."
