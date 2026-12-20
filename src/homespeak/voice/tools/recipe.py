# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""show_recipe (#2): a recipe on the nightstand screen as a title, an ingredients list and numbered steps.

The model passes the recipe as structured fields and says a short spoken summary; it never has to read lists or
markup aloud. The hub sends the cleaned-up recipe to the paired screen (`recipe`, docs/protocol.md), which holds it
until it is closed (homespeak-hardware). normalize_recipe() makes that robust to a model that doesn't follow the
schema exactly: a list given as one string, items with their own bullets or numbers, markdown, "Step 3:", an
ingredient as {amount, name}, fractions the screen's font can't draw.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .base import Tool, ToolContext
from .phone import remember_recipe

MAX_INGREDIENTS = 40
MAX_STEPS = 25
MAX_ITEM = 160          # characters per ingredient
MAX_STEP = 400          # characters per step
MAX_TITLE = 80
MAX_META = 40

SAY = ("The recipe is on the screen. Now say it the way a person would in two or three short sentences: what it is, "
       "the main ingredients and roughly how long it takes, and that it's on the screen. Don't read out the "
       "ingredient list or the numbered steps, and no markdown.")
NO_SCREEN = "There's no screen here, so nothing was shown: give the recipe in a few short spoken sentences instead."
EMPTY = "Give the ingredients and the steps."

# Fractions outside the screen font's Latin-1 set, spelled out (½ ¼ ¾ draw as they are).
FRACTIONS = {"⅓": "1/3", "⅔": "2/3", "⅕": "1/5", "⅖": "2/5", "⅗": "3/5", "⅘": "4/5", "⅙": "1/6", "⅚": "5/6",
             "⅛": "1/8", "⅜": "3/8", "⅝": "5/8", "⅞": "7/8", "⅐": "1/7", "⅑": "1/9", "⅒": "1/10"}
_BULLET = re.compile(r"^\s*(?:[-*•·–—]+|\(?\d{1,2}[.):]|\(?[a-z][.)])\s+", re.I)
_STEP_WORD = re.compile(r"^\s*step\s*\d{1,2}\s*[.):\-–—]?\s*", re.I)
_HEADING = re.compile(r"^\s*(?:#+\s*)?(?:ingredients|instructions|method|directions|steps)\s*:?\s*$", re.I)


def clean_text(s: Any, limit: int) -> str:
    """One line of plain text: no markdown emphasis or headings, fractions the screen can draw, at most `limit`."""
    if s is None:
        return ""
    if isinstance(s, dict):          # {"amount": "2 cups", "name": "flour"} and the like
        s = " ".join(str(s[k]) for k in ("quantity", "amount", "qty", "unit", "item", "name", "ingredient", "text",
                                         "note") if s.get(k) not in (None, ""))
    t = str(s)
    for k, v in FRACTIONS.items():
        t = t.replace(k, v)
    t = re.sub(r"^\s*#+\s*", "", t)
    t = re.sub(r"(\*\*|__|`)", "", t)
    t = re.sub(r"(?<![\w*])\*(?=\S)(.+?)(?<=\S)\*(?![\w*])", r"\1", t)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > limit:
        t = t[:limit - 1].rstrip() + "…"
    return t


def _split(raw: Any) -> list[Any]:
    """A list as given, or one string split into items (by line; else by ';'; else by commas if there are many)."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        out: list[Any] = []
        for x in raw:
            out.extend(_split(x) if isinstance(x, str) and "\n" in x else [x])
        return out
    if isinstance(raw, dict):
        return [raw]
    s = str(raw)
    if "\n" in s:
        return s.split("\n")
    if ";" in s:
        return s.split(";")
    if s.count(",") >= 3 and len(s) < 600:
        return s.split(",")
    return [s]


def _items(raw: Any, limit: int, most: int, steps: bool) -> list[str]:
    out = []
    for x in _split(raw):
        if isinstance(x, str):
            if _HEADING.match(x):
                continue                         # an "Ingredients:" line inside the list
            x = _STEP_WORD.sub("", x) if steps else x
            x = _BULLET.sub("", x)
        t = clean_text(x, limit)
        if t:
            out.append(t)
        if len(out) >= most:
            break
    return out


def normalize_recipe(args: dict[str, Any] | str | None) -> dict[str, Any] | None:
    """The recipe as the screen gets it: {title, serves?, time?, ingredients, steps}. None if there's nothing to show."""
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except json.JSONDecodeError:
            return None
    if not isinstance(args, dict):
        return None
    ingredients = _items(args.get("ingredients"), MAX_ITEM, MAX_INGREDIENTS, steps=False)
    steps = _items(args.get("steps") or args.get("instructions") or args.get("method"), MAX_STEP, MAX_STEPS,
                   steps=True)
    if not ingredients and not steps:
        return None
    out: dict[str, Any] = {"title": clean_text(args.get("title") or args.get("name"), MAX_TITLE) or "Recipe"}
    for key, alt in (("serves", "servings"), ("time", "total_time")):
        v = clean_text(args.get(key) or args.get(alt), MAX_META)
        if v:
            out[key] = v
    out["ingredients"] = ingredients
    out["steps"] = steps
    return out


async def show_recipe(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    r = normalize_recipe(args)
    if r is not None:
        remember_recipe(ctx.conversation, r)          # "send me the recipe" (tools/phone.py), screen or not
    if not ctx.services.display_screen(ctx.device):
        return {"no_screen": True, "say": NO_SCREEN}
    if r is None:
        return {"error": EMPTY}
    # the hub sends the recipe itself to the screen (devices/hub.py), from the call's arguments
    return {"ok": True, "shown": True, "ingredients": len(r["ingredients"]), "steps": len(r["steps"]), "say": SAY}


def tools() -> list[Tool]:
    return [
        Tool(
            "show_recipe",
            "Show a recipe on the nightstand screen, where it stays until closed: a title, the ingredients with "
            "amounts (one per item) and the steps in order (one per item, without numbers). Use it whenever someone "
            "asks for a recipe or how to cook or bake a dish. Plain text only, no markdown. Afterwards say a short "
            "spoken summary; never read the lists aloud.",
            {"type": "object",
             "properties": {
                 "title": {"type": "string", "description": "the dish, e.g. 'Banana bread'"},
                 "serves": {"type": "string", "description": "optional, e.g. '4'"},
                 "time": {"type": "string", "description": "optional total time, e.g. '1 hour 10 minutes'"},
                 "ingredients": {"type": "array", "items": {"type": "string"},
                                 "description": "e.g. ['3 ripe bananas', '2 cups flour']"},
                 "steps": {"type": "array", "items": {"type": "string"},
                           "description": "e.g. ['Heat the oven to 350°F.', 'Mash the bananas.']"}},
             "required": ["title", "ingredients", "steps"]},
            show_recipe),
    ]
