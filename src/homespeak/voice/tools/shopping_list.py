# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Shopping list (#11) through a Home Assistant to-do entity (`shopping_list:` in voice.yaml): add_to_shopping_list,
read_shopping_list, remove_from_shopping_list (some items, or clear it)."""
from __future__ import annotations

import re
from typing import Any

from ..ha.base import HAUnavailable
from .base import Tool, ToolContext, web_tainted
from .phone import remember_list

NO_LIST = "There's no shopping list set up for voice."
NO_HA = "I can't reach Home Assistant right now."
FILLER = {"a", "an", "the", "some", "more", "of", "and", "please", "few", "couple", "bottle", "bag", "pack", "box"}


def _key(s: str) -> str:
    """'Some eggs' -> 'egg': for matching what was said against what's on the list."""
    words = [w for w in re.findall(r"[a-z0-9']+", s.lower()) if w not in FILLER]
    return " ".join(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words)


def _items_arg(args: dict[str, Any]) -> list[str]:
    raw = args.get("items") or []
    if isinstance(raw, str):
        raw = [raw]
    return [str(x).strip() for x in raw if str(x).strip()]


async def _items(ctx: ToolContext) -> list[dict[str, Any]]:
    eid = ctx.services.features.shopping_list
    r = await ctx.services.ha.call_service("todo", "get_items", {"status": ["needs_action"]}, {"entity_id": [eid]},
                                           return_response=True)
    return list(((r or {}).get(eid) or {}).get("items") or [])


def _ready(ctx: ToolContext) -> dict[str, Any] | None:
    if not ctx.services.features.shopping_list:
        return {"not_set_up": True, "say": NO_LIST}
    if not ctx.services.ha.connected:
        return {"error": NO_HA}
    return None


async def add_to_shopping_list(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)) or (t := _ready(ctx)):
        return t
    items = _items_arg(args)
    if not items:
        return {"error": "what should go on the list?"}
    eid = ctx.services.features.shopping_list
    try:
        have = {_key(i["summary"]) for i in await _items(ctx)}
        added, already = [], []
        for it in items:
            if _key(it) in have:
                already.append(it)
                continue
            await ctx.services.ha.call_service("todo", "add_item", {"item": it}, {"entity_id": [eid]})
            have.add(_key(it))
            added.append(it)
    except HAUnavailable as e:
        return {"error": f"{NO_HA} ({e})"}
    return {"ok": True, "added": added, **({"already_on_list": already} if already else {})}


async def read_shopping_list(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := _ready(ctx)):
        return t
    try:
        items = [i["summary"] for i in await _items(ctx)]
    except HAUnavailable as e:
        return {"error": f"{NO_HA} ({e})"}
    remember_list(ctx.conversation, "Shopping list", items)       # "send me the list" (tools/phone.py)
    out: dict[str, Any] = {"items": items, "count": len(items)}
    if len(items) > 12:
        out["say"] = "Say how many there are and read the first few; offer the rest."
    return out


async def remove_from_shopping_list(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)) or (t := _ready(ctx)):
        return t
    eid = ctx.services.features.shopping_list
    try:
        current = await _items(ctx)
        if args.get("all"):
            if not current:
                return {"ok": True, "removed": [], "note": "the list was already empty"}
            await ctx.services.ha.call_service("todo", "remove_item", {"item": [i["uid"] for i in current]},
                                               {"entity_id": [eid]})
            return {"ok": True, "removed": [i["summary"] for i in current], "list_now": "empty"}
        want = _items_arg(args)
        if not want:
            return {"error": "which items? (or all=true to clear the list)"}
        found: dict[str, dict[str, Any]] = {}
        missing = []
        for w in want:
            k = _key(w)
            m = [i for i in current if _key(i["summary"]) == k] or \
                [i for i in current if k and (k in _key(i["summary"]) or _key(i["summary"]) in k)]
            if m:
                found.update({i["uid"]: i for i in m})
            else:
                missing.append(w)
        hit = list(found.values())
        if hit:
            await ctx.services.ha.call_service("todo", "remove_item", {"item": [i["uid"] for i in hit]},
                                               {"entity_id": [eid]})
    except HAUnavailable as e:
        return {"error": f"{NO_HA} ({e})"}
    out: dict[str, Any] = {"ok": bool(hit), "removed": [i["summary"] for i in hit]}
    if missing:
        out["not_on_list"] = missing
    return out


ITEMS = {"type": "array", "items": {"type": "string"},
         "description": "each item as a short name, as said ('milk', 'paper towels', '2 lemons')"}


def tools() -> list[Tool]:
    return [
        Tool("add_to_shopping_list", "Add items to the household shopping list: 'add milk and eggs to the shopping "
             "list', 'we need bread', 'put coffee on the list'. Items already on it are not added twice.",
             {"type": "object", "properties": {"items": ITEMS}, "required": ["items"],
              "additionalProperties": False},
             add_to_shopping_list),
        Tool("read_shopping_list", "What's on the shopping list ('what's on the shopping list', 'do we need "
             "milk?').",
             {"type": "object", "properties": {}, "additionalProperties": False}, read_shopping_list),
        Tool("remove_from_shopping_list", "Take items off the shopping list ('take eggs off the list', 'I got the "
             "milk'), or all=true to clear it ('clear the shopping list').",
             {"type": "object", "properties": {"items": ITEMS, "all": {"type": "boolean"}},
              "additionalProperties": False},
             remove_from_shopping_list),
    ]
