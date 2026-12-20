# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""ha_control, ha_state, ha_list. The model never sees entity ids; the server resolves spoken names."""
from __future__ import annotations

import re
from typing import Any

from ..ha import safety
from ..ha.base import HAUnavailable
from ..ha.entities import Exposed
from ..ha.resolver import Resolution
from .base import Tool, ToolContext, web_tainted

ACTIONS = ["turn_on", "turn_off", "toggle", "set_brightness", "set_color_temp", "open", "close", "stop",
           "set_position", "set_temperature", "set_hvac_mode", "set_fan_speed", "activate", "lock", "unlock"]

YES = re.compile(r"\b(yes|yeah|yep|yup|sure|ok|okay|do it|go ahead|please do|confirm|correct|affirmative)\b", re.I)
NO_HA = "I can't reach Home Assistant right now."
# Words of a bare confirmation ("yes", "yes please", "yes I'm sure, do it, I confirm"): no device, no action.
CONFIRM_WORDS = {"yes", "yeah", "yep", "yup", "sure", "ok", "okay", "do", "it", "go", "ahead", "please", "confirm",
                 "confirmed", "i", "i'm", "im", "am", "correct", "affirmative", "right", "alright", "fine", "absolutely",
                 "definitely", "really", "just", "then", "that", "that's", "thats", "so", "yes'", "now", "thanks",
                 "thank", "you", "agreed", "approve", "approved", "proceed"}


def bare_confirmation(text: str) -> bool:
    w = re.sub(r"[^a-z' ]+", " ", (text or "").lower()).split()
    return bool(w) and all(x in CONFIRM_WORDS for x in w)


def _names(es: list[Exposed]) -> list[str]:
    return [f"{e.names[0]} ({e.room})" for e in es]


def _service(e: Exposed, action: str, value: Any) -> tuple[str, str, dict[str, Any]]:
    d = e.domain
    if d == "lock":
        # a model may also say close/turn_on for lock and open/turn_off for unlock; safe mode allows only lock.lock
        if action in ("lock", "close", "turn_on"):
            return "lock", "lock", {}
        if action in ("unlock", "open", "turn_off"):
            return "lock", "unlock", {}
        raise ValueError(f"{e.names[0]} can only be locked or unlocked")
    if action in ("lock", "unlock"):
        raise ValueError(f"{e.names[0]} has no lock")
    if action in ("turn_on", "turn_off", "toggle"):
        if d in ("scene", "script") and action == "turn_on":
            return d, "turn_on", {}
        if d == "cover":
            return d, {"turn_on": "open_cover", "turn_off": "close_cover", "toggle": "toggle"}[action], {}
        if d in ("sensor", "binary_sensor"):
            raise ValueError(f"{e.names[0]} is a sensor; it can only be read")
        return d, action, {}
    if action == "set_brightness":
        if d != "light":
            raise ValueError("only lights have a brightness")
        v = max(0, min(100, int(value)))
        return ("light", "turn_off", {}) if v == 0 else ("light", "turn_on", {"brightness_pct": v})
    if action == "set_color_temp":
        if d != "light":
            raise ValueError("only lights have a colour temperature")
        v = int(value)
        return "light", "turn_on", {"color_temp_kelvin": max(2000, min(6500, v))}
    if action in ("open", "close", "stop"):
        if d != "cover":
            raise ValueError(f"{e.names[0]} can't open or close")
        return "cover", {"open": "open_cover", "close": "close_cover", "stop": "stop_cover"}[action], {}
    if action == "set_position":
        if d != "cover":
            raise ValueError(f"{e.names[0]} has no position")
        return "cover", "set_cover_position", {"position": max(0, min(100, int(value)))}
    if action == "set_temperature":
        if d != "climate":
            raise ValueError(f"{e.names[0]} has no temperature setting")
        return "climate", "set_temperature", {"temperature": float(value)}
    if action == "set_hvac_mode":
        if d != "climate":
            raise ValueError(f"{e.names[0]} has no mode")
        return "climate", "set_hvac_mode", {"hvac_mode": str(value)}
    if action == "set_fan_speed":
        if d != "fan":
            raise ValueError(f"{e.names[0]} is not a fan")
        return "fan", "set_percentage", {"percentage": max(0, min(100, int(value)))}
    if action == "activate":
        if d not in ("scene", "script"):
            raise ValueError(f"{e.names[0]} is not a scene or script")
        return d, "turn_on", {}
    raise ValueError(f"unknown action {action}")


def _resolve(ctx: ToolContext, target: str) -> Resolution:
    return ctx.services.resolver.resolve(target, ctx.device.room, ctx.device.name)


def _one_room(ctx: ToolContext) -> dict[str, Any]:
    """"All the lights" or "everything" with no room named: voice never does the whole house (the owner, Dec 18)."""
    room = ctx.device.room or None
    return {"error": "Voice changes lights one room at a time, never every room at once. Nothing was changed.",
            "this_room": room,
            "say": "Say briefly that you can only do one room at a time"
                   + (f" and offer this room, the {room}" if room else "") + "; ask which room. Change nothing until "
                   "they name one."}


def _describe(e: Exposed, st: dict[str, Any] | None) -> dict[str, Any]:
    if not st:
        return {"name": e.names[0], "room": e.room, "state": "unavailable"}
    a = st.get("attributes") or {}
    out: dict[str, Any] = {"name": e.names[0], "room": e.room, "state": st.get("state")}
    if e.domain == "light" and a.get("brightness") is not None and st.get("state") == "on":
        out["brightness_pct"] = round(a["brightness"] * 100 / 255)
    if e.domain == "cover" and a.get("current_position") is not None:
        out["position_pct"] = a["current_position"]
    if e.domain == "climate":
        for k in ("current_temperature", "temperature", "hvac_action"):
            if a.get(k) is not None:
                out[k] = a[k]
    if e.domain == "fan" and a.get("percentage") is not None:
        out["speed_pct"] = a["percentage"]
    if a.get("unit_of_measurement"):
        out["unit"] = a["unit_of_measurement"]
    return out


MAX_TARGETS = 10


def _is_light(e: Exposed) -> bool:
    """A light, or a switch that runs one ("closet lights", "the tree lamp")."""
    return e.domain == "light" or (e.domain == "switch" and any(re.search(r"light|lamp", n, re.I) for n in e.names))


async def ha_control(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    action, value = args.get("action", ""), args.get("value")
    targets = [t for t in (args.get("targets") or []) if isinstance(t, str) and t.strip()]
    if args.get("target"):
        targets.insert(0, args["target"])
    if action not in ACTIONS:
        return {"error": f"action must be one of {ACTIONS}"}
    if not targets:
        return {"error": "say which device: target (or targets for several in one room)"}
    if len(targets) > MAX_TARGETS:
        return {"error": f"at most {MAX_TARGETS} targets in one call. Nothing was changed."}
    if (t := web_tainted(ctx)):
        return t
    ha = ctx.services.ha
    if not ha.connected:
        return {"error": NO_HA}
    # every target is resolved before anything moves: one that fails changes nothing (#58)
    entities: list[Exposed] = []
    for target in targets:
        r = _resolve(ctx, target)
        if r.status == "whole_house":
            return _one_room(ctx)
        if r.status == "ambiguous":
            return {"error": "ambiguous", "target": target, "candidates": _names(r.candidates),
                    "say": "Ask which one they mean." + (" Nothing was changed." if len(targets) > 1 else "")}
        if r.status == "none":
            return {"error": f"Nothing called '{target}' is available to voice. Don't guess another device."
                             + (" Nothing was changed." if len(targets) > 1 else "")}
        entities += [e for e in r.entities if e not in entities]
    # several targets are one room's devices, never a way round the one-room rule (the owner, Dec 18)
    if len(targets) > 1 and len({e.room for e in entities}) > 1:
        return {**_one_room(ctx), "rooms": sorted({e.room or "" for e in entities})}
    return await _act(ctx, entities, action, value)


async def _act(ctx: ToolContext, entities: list[Exposed], action: str, value: Any) -> dict[str, Any]:
    """Change resolved devices: read-only and safe mode first, then a yes if one is needed, then HA."""
    ha = ctx.services.ha
    ro = [e for e in entities if e.read_only]
    if ro:
        return {"error": f"{ro[0].names[0]} is read-only: voice can report its state but not change it."}
    conv = ctx.conversation
    calls = []
    try:
        for e in entities:
            calls.append((e, *_service(e, action, value)))
    except (ValueError, TypeError) as ex:
        return {"error": str(ex)}
    # Safe mode (#8): a security device moves only in its safe direction. Checked on the services about to be
    # called, before any confirmation, so no "yes" can get past it; one refused entity refuses the whole request.
    x = ctx.services.exposure
    unsafe, secure = [], set()
    for e, dom, svc, _ in calls:
        cls = safety.effective_class(e.security_set, e.security, e.entity_id, e.names,
                                     (ha.state(e.entity_id) or {}).get("attributes"), x.secure_ids)
        if cls:
            secure.add(e.entity_id)
        if cls and not safety.allowed(cls, dom, svc):
            unsafe.append((e, cls))
    if unsafe and x.safe_mode:
        e, cls = unsafe[0]
        conv.pending_confirm = None
        conv.refused_in = conv.turn_index
        text = safety.refusal_text(cls, e.names[0])
        return {"error": text, "refused": "safe_mode",
                "say": "Tell the user, in a sentence, that you can't do that from here. Safe mode is set in the "
                       "house's config, not by voice: don't ask for a yes, don't offer another action as a question, "
                       "and don't try another device or action to do it."}
    # After a safe-mode refusal no security device moves in the same exchange (the model reaching for another
    # action), nor on a bare "yes" in the next one: that yes answers a question that should never have been asked
    # ("I can't open the garage, but I can close it." "Yes please." closed it). Saying it outright still works.
    if secure and x.safe_mode and conv.refused_in >= 0 and (
            conv.refused_in == conv.turn_index
            or (conv.refused_in == conv.turn_index - 1 and bare_confirmation(conv.user_text))):
        conv.pending_confirm = None
        conv.refused_in = conv.turn_index
        name = next(e.names[0] for e in entities if e.entity_id in secure)
        return {"error": f"Safe mode: a yes after a refusal doesn't change the {name}.", "refused": "safe_mode",
                "say": "Tell the user, in a sentence, that you haven't changed it. If they want it locked or "
                       "closed they can say so. Don't ask a question."}
    # with safe mode off (only possible in the config), the unsafe direction still needs a yes
    need = [e for e in entities if e.confirm and not (x.safe_mode and e.entity_id in secure)]
    need += [e for e, _ in unsafe]
    if need:
        key = {"entities": sorted(e.entity_id for e in entities), "action": action, "value": value}
        confirmed = (conv.pending_confirm == key and conv.turn_index > conv.pending_turn
                     and YES.search(conv.user_text or ""))
        if not confirmed:
            conv.pending_confirm = key
            conv.pending_turn = conv.turn_index
            return {"needs_confirmation": True,
                    "say": f"Ask the user to confirm: {action.replace('_', ' ')} {need[0].names[0]}? "
                           "Call this tool again with the same arguments only after they say yes."}
        conv.pending_confirm = None
    done = []
    try:
        for e, dom, svc, data in calls:
            await ha.call_service(dom, svc, data, {"entity_id": [e.entity_id]})
            done.append(e.names[0])
    except HAUnavailable:
        return {"error": NO_HA, "done": done}
    return {"ok": True, "done": done, "action": action, **({"value": value} if value is not None else {})}


async def ha_state(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    target = args.get("target", "")
    ha = ctx.services.ha
    if not ha.connected:
        return {"error": NO_HA}
    # a room asked as a whole: "how's the bedroom"
    room = ctx.services.exposure.room_of_name(target)
    if room:
        return {"room": room, "entities": [_describe(e, ha.state(e.entity_id))
                                           for e in ctx.services.exposure.in_room(room)]}
    r = _resolve(ctx, target)
    if r.status == "whole_house":
        return _one_room(ctx)
    if r.status == "none":
        return {"error": f"Nothing called '{target}' is available to voice."}
    es = r.entities if r.ok else r.candidates
    return {"entities": [_describe(e, ha.state(e.entity_id)) for e in es],
            **({"note": "several match; report them all or ask"} if not r.ok else {})}


async def ha_list(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """What voice can see, each with its state now (#58), optionally only one room, one kind or one state:
    "which lights are on in the kitchen" is one call, not one ha_state per device."""
    x = ctx.services.exposure
    ha = ctx.services.ha
    room, kind = args.get("room"), (args.get("kind") or "").strip().lower()
    want = (args.get("state") or "").strip().lower()
    rid = x.room_of_name(room) if room else None
    if room and not rid:
        return {"error": f"no room called {room}", "rooms": list(x.file.rooms)}
    live = bool(getattr(ha, "connected", False))
    if want and not live:
        return {"error": NO_HA}
    rooms = [rid] if rid else list(x.file.rooms)
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rooms:
        items = []
        for e in x.in_room(r):
            if kind and not (_is_light(e) if kind == "light" else e.domain == kind):
                continue
            item: dict[str, Any] = {"name": e.names[0], "kind": e.domain,
                                    **({"read_only": True} if e.read_only else {})}
            if live:
                d = _describe(e, ha.state(e.entity_id))
                d.pop("name"), d.pop("room")
                if want and str(d.get("state", "")).lower() != want:
                    continue
                item.update(d)
            items.append(item)
        if items or not (kind or want):
            out[r] = items
    res: dict[str, Any] = {"rooms": out, "here": ctx.device.room}
    if not live:
        res["note"] = NO_HA + " States are not shown."
    return res


def tools() -> list[Tool]:
    return [
        Tool("ha_control",
             "Control a home device by its spoken name, e.g. 'my lamp', 'bathroom lights', 'the shades'. "
             "Pass the user's words for the device as target; the server resolves them. Never invent a device. "
             "To do the same to several devices in one room at once, pass their names as targets instead (one "
             "call, not one per device); devices in different rooms are refused. "
             "value: brightness/position/fan speed in percent, colour temperature in kelvin, temperature in the "
             "thermostat's unit, or an HVAC mode (off, heat, cool, auto, dry, fan_only).",
             {"type": "object", "properties": {
                 "target": {"type": "string", "description": "the device as the user named it"},
                 "targets": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_TARGETS,
                             "description": "several devices in one room, by name (instead of target)"},
                 "action": {"type": "string", "enum": ACTIONS},
                 "value": {"type": ["number", "string"], "description": "for set_* actions"},
             }, "required": ["action"], "additionalProperties": False},
             ha_control),
        Tool("ha_state",
             "Read the current state of a device, sensor or room: 'is the window open', 'how warm is it in here'.",
             {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"],
              "additionalProperties": False},
             ha_state),
        Tool("ha_list", "List what voice can see and control, with each device's state now (on/off, brightness, "
                        "position). Optionally only one room, one kind (light, switch, cover, fan, climate, sensor, "
                        "...; light includes switches that run lights) or one state ('on', 'off', 'open'): "
                        "'which lights are on in the kitchen' is room kitchen, kind light, state on.",
             {"type": "object", "properties": {"room": {"type": "string"}, "kind": {"type": "string"},
                                               "state": {"type": "string"}}, "additionalProperties": False},
             ha_list),
    ]
