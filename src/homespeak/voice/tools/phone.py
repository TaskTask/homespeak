# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""send_to_phone: "send that to my phone" pushes the latest answer, route, recipe or list to a phone through Home
Assistant's notify service for that phone (the companion app's notify.mobile_app_*).

What can be sent is kept on the server, per conversation (Conversation.recent), by the tools that make it:
get_travel_time keeps the route (with a link that opens it in Maps), show_recipe the recipe, read_shopping_list the
list, and the hub, the web chat and the evals keep each exchange's spoken answer (remember_reply). The model only
says which kind ("latest" by default) and whose phone; it never writes the text or the link that is sent.

Whose phone (whose()): a name the user said, else who is talking (speaker recognition, nightstand-voice #14:
speakers.speaker_of(), only when the match is clear), else whose the device is (`phones: devices:`), else the only
person set up. Otherwise the tool asks "whose phone?" rather than guess.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode

from ..ha.base import HAUnavailable
from ..speakers.recognizer import speaker_of
from .base import Conversation, Tool, ToolContext, private_mark, private_owner

log = logging.getLogger(__name__)

KINDS = ("answer", "route", "recipe", "list")
KEEP_S = 30 * 60             # how long something stays sendable after it was said
MAX_BODY = 900               # characters per notification (iOS shows about this much expanded; payloads cap at 4 KB)
MAX_PARTS = 3                # a longer text is split into this many notifications at most, then cut
MAX_TITLE = 70
TRANSLATION = "the translation"   # an answer say_translation kept (tools/translate.py, #36): its line, both languages
SELF_WORDS = {"", "me", "my", "mine", "myself", "i", "my phone", "me phone", "self", "you", "us", "our"}

NOT_SET_UP = ("Sending to a phone isn't set up here (no phones in the config). Say so in a short sentence; don't "
              "offer anything else.")
NO_HA = "Home Assistant isn't answering, so nothing was sent. Say you couldn't send it right now."
SENT = ("Sent. Say in a few words that it's on their phone (whose, if someone else's), e.g. 'Sent it to your "
        "phone.' Don't repeat what was sent.")
WHOSE = "Ask whose phone, naming the people listed, in one short question. Then call send_to_phone again with person."


@dataclass
class Share:
    kind: str                   # answer, route, recipe, list
    title: str
    text: str
    url: str = ""               # opens on tap (a route: Apple Maps on iOS, Google Maps on Android)
    android_url: str = ""
    what: str = ""              # how to say it: "the route to Maple Middle School"
    place: Any = None           # a route's destination (cars.base.Destination), for send_to_car; never sent to a phone
    turn: int = 0               # the exchange it came from
    private_to: str | None = None  # made from a gated calendar for this person: sent only to them, by them (D44)
    at: float = 0.0             # monotonic


def remember(conv: Conversation, share: Share) -> None:
    share.turn = conv.turn_index
    share.at = time.monotonic()
    if conv.gated_in == conv.turn_index:          # made in an exchange that read a gated calendar (D44)
        share.private_to = private_mark(conv)
    conv.recent[share.kind] = share


def carry_over(old: Conversation | None, new: Conversation) -> None:
    """A device's conversation starts over after a quiet spell; what it can send stays for KEEP_S."""
    if old is not None:
        now = time.monotonic()
        new.recent = {k: v for k, v in old.recent.items() if now - v.at <= KEEP_S}


def remember_reply(conv: Conversation, added: list[dict[str, Any]]) -> None:
    """After an exchange: its spoken answer becomes what "send that" sends, unless the exchange already left
    something richer to send (a route, a recipe, a list, a translation) or was itself a send."""
    text, tools = "", set()
    for m in added:
        if m.get("role") == "assistant":
            tools.update(c.get("name") for c in m.get("tool_calls") or [])
            if (m.get("text") or "").strip():
                text = m["text"].strip()
    if not text or tools & {"send_to_phone", "send_to_car"}:
        return
    if any(s.turn == conv.turn_index and (s.kind != "answer" or s.what == TRANSLATION)
           for s in conv.recent.values()):
        return                              # a route, recipe, list or translation from this exchange stays
    question = re.sub(r"\s+", " ", conv.user_text or "").strip()
    title = question[:1].upper() + question[1:] if question else "Your answer"
    remember(conv, Share("answer", _cut(title, MAX_TITLE), text, what="the answer"))


# ------------------------------------------------------------------ what the other tools keep

def maps_links(dest_name: str, dest_address: str, dest_point: Any, origin_address: str = "") -> tuple[str, str]:
    """(Apple Maps, Google Maps) links for driving directions to the destination, from where the phone is unless
    another start was named. Never the home's location: from home the phone's own location is the start."""
    where = dest_address or dest_name
    if not where and dest_point is not None:
        where = f"{dest_point.lat:.5f},{dest_point.lon:.5f}"
    apple = {"daddr": where, "dirflg": "d"}
    google = {"api": "1", "destination": where, "travelmode": "driving"}
    if origin_address:
        apple["saddr"] = origin_address
        google["origin"] = origin_address
    return ("https://maps.apple.com/?" + urlencode(apple, quote_via=quote),
            "https://www.google.com/maps/dir/?" + urlencode(google, quote_via=quote))


def remember_route(conv: Conversation, title: str, address: str, summary: str, apple: str, google: str,
                   place: Any = None) -> None:
    text = "\n".join(x for x in (summary, address) if x)
    remember(conv, Share("route", _cut(f"Route to {title}", MAX_TITLE), text, url=apple, android_url=google,
                         what=f"the route to {title}", place=place))


def remember_recipe(conv: Conversation, r: dict[str, Any]) -> None:
    lines = []
    meta = " · ".join(x for x in (f"Serves {r['serves']}" if r.get("serves") else "", r.get("time") or "") if x)
    if meta:
        lines += [meta, ""]
    if r.get("ingredients"):
        lines += ["Ingredients", *[f"• {i}" for i in r["ingredients"]], ""]
    if r.get("steps"):
        lines += ["Steps", *[f"{n}. {s}" for n, s in enumerate(r["steps"], 1)]]
    remember(conv, Share("recipe", _cut(r.get("title") or "Recipe", MAX_TITLE), "\n".join(lines).strip(),
                         what=f"the recipe for {r.get('title') or 'that'}"))


def remember_list(conv: Conversation, title: str, items: list[str]) -> None:
    text = "\n".join(f"• {i}" for i in items) if items else "(empty)"
    remember(conv, Share("list", title, text, what=f"the {title.lower()}"))


# ------------------------------------------------------------------ whose phone

def whose(phones: dict[str, Any], device: str, speaker: str | None, said: str) -> tuple[str | None, str]:
    """(person key, how it was decided) or (None, "ask") / (None, "unknown"). The order: a name they said, who is
    talking (speaker recognition, #14), whose the device is, the only person set up."""
    people = phones.get("people") or {}
    s = re.sub(r"[’`]", "'", (said or "").strip().lower())
    s = re.sub(r"('s)?\s*(phone|iphone|cell|mobile)$", "", s).strip()
    s = re.sub(r"'s$", "", s).strip()
    if s not in SELF_WORDS:
        for key, p in people.items():
            if s == key or s == p["say"].lower() or s in p["aliases"]:
                return key, "named"
        return None, "unknown"
    if speaker and speaker in people:
        return speaker, "speaker"
    owner = (phones.get("devices") or {}).get(device)
    if owner in people:
        return owner, "device"
    if len(people) == 1:
        return next(iter(people)), "only"
    return None, "ask"


# ------------------------------------------------------------------ the notification

def _cut(s: str, n: int) -> str:
    s = s.strip()
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def split_body(text: str, limit: int = MAX_BODY, parts: int = MAX_PARTS) -> list[str]:
    """Notification bodies of at most `limit` characters, split between lines (or words), at most `parts` of them;
    what doesn't fit is cut with an ellipsis."""
    out: list[str] = []
    cur = ""
    for line in text.split("\n"):
        while len(line) > limit:                         # one line longer than a notification: split it by words
            cut = line.rfind(" ", 0, limit) if " " in line[:limit] else limit
            cut = cut if cut > limit // 2 else limit
            if cur:
                out.append(cur)
                cur = ""
            out.append(line[:cut].rstrip())
            line = line[cut:].lstrip()
        add = line if not cur else cur + "\n" + line
        if len(add) > limit:
            out.append(cur)
            cur = line
        else:
            cur = add
    if cur.strip():
        out.append(cur)
    out = [p.strip("\n") for p in out if p.strip()]
    if len(out) > parts:
        out = out[:parts]
        out[-1] = _cut(out[-1], limit - 1) + ("" if out[-1].endswith("…") else "…")
    return out or [""]


def notifications(share: Share, platform: str) -> list[dict[str, Any]]:
    """The notify service's data for each notification: title, message and, for a link, where a tap goes (iOS
    `url`, Android `clickAction`). Every part of a split text has the same group, so the phone stacks them."""
    bodies = split_body(share.text)
    url = share.android_url if platform == "android" and share.android_url else share.url
    out = []
    for i, body in enumerate(bodies, 1):
        title = share.title if len(bodies) == 1 else f"{share.title} ({i}/{len(bodies)})"
        data: dict[str, Any] = {"group": "homespeak"}
        if url:
            data["url"] = url
            data["clickAction"] = url
        out.append({"title": title, "message": body or share.what or "From Homespeak", "data": data})
    return out


# ------------------------------------------------------------------ the tool

def _pick(conv: Conversation, what: str) -> Share | None:
    now = time.monotonic()
    fresh = {k: v for k, v in conv.recent.items() if now - v.at <= KEEP_S}
    if what in KINDS and what != "answer":
        return fresh.get(what)
    # "answer" or "latest": whatever was said last ("send that" after a route is the route, with its link)
    return max(fresh.values(), key=lambda s: (s.turn, s.at), default=None)


PRIVATE = ("That came from {owner}'s private calendar, so it goes only to {owner}'s phone, when {owner} asks. "
           "Say so in one short sentence. Nothing was sent.")


async def private_refusal(share: Share, ctx: ToolContext, target: str | None,
                          people: dict[str, Any]) -> dict[str, Any] | None:
    """A share made from a gated calendar (D44) is sent only to the person it was read for, and only when they are
    the one asking (speaker_of: a clear voice match, or their sign-in on the page). None when that holds."""
    owner = private_owner(ctx.conversation, share)
    if owner is None:
        return None
    present = await speaker_of(ctx.device)
    if present == owner and (target is None or target == owner):
        return None
    name = (people.get(owner) or {}).get("say") or (owner or "someone").capitalize()
    log.info("send: refused a share private to %s (asked by %s, to %s)", owner, present or "nobody", target or "-")
    return {"error": "private", "say": PRIVATE.format(owner=name)}


async def send_to_phone(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    svc = ctx.services
    phones = svc.features.phones or {}
    if not any(p.get("notify") for p in (phones.get("people") or {}).values()):
        return {"not_set_up": True, "say": NOT_SET_UP}
    what = str(args.get("what") or "latest").strip().lower()
    what = {"directions": "route", "map": "route", "shopping list": "list", "reply": "answer"}.get(what, what)
    share = _pick(ctx.conversation, what)
    if share is None:
        thing = {"route": "route", "recipe": "recipe", "list": "list", "answer": "answer"}.get(what, "")
        return {"nothing_to_send": True,
                "say": f"There's no recent {thing or 'answer, route, recipe or list'} to send. Say so briefly and "
                       "offer to look it up first. Don't send anything else."}
    people = phones["people"]
    key, how = whose(phones, ctx.device.name, await speaker_of(ctx.device), str(args.get("person") or ""))
    if key is None:
        names = [p["say"] for p in people.values()]
        if how == "unknown":
            return {"error": f"There's no phone set up for {args.get('person')!r}. The phones are: "
                             f"{', '.join(names)}. Ask which of them."}
        return {"needs_person": True, "people": names, "say": WHOSE}
    person = people[key]
    refused = await private_refusal(share, ctx, key, people)
    if refused:
        return refused
    if not person.get("notify"):              # a person without a phone (people.yaml): never someone else's
        return {"error": "no_phone", "say": f"Say that {person['say']} has no phone set up here, so nothing was "
                                            "sent. It's added on the web page, under People."}
    if not svc.ha.connected:
        return {"error": NO_HA}
    notes = notifications(share, person["platform"])
    try:
        for n in notes:
            await svc.ha.call_service("notify", person["notify"], n)
    except HAUnavailable as e:
        log.info("phone: notify %s failed: %s", key, type(e).__name__)
        return {"error": NO_HA}
    except Exception as e:  # noqa: BLE001 - an unknown notify service is HA's error, said as not sent
        log.warning("phone: notify %s failed: %s", key, type(e).__name__)
        return {"error": f"Home Assistant didn't send it ({type(e).__name__}). Say it couldn't be sent to "
                         f"{person['say']}'s phone."}
    log.info("phone: sent %s to %s (%s, %d notification%s%s)", share.kind, key, how, len(notes),
             "" if len(notes) == 1 else "s", ", with a link" if share.url else "")
    own = how in ("speaker", "device", "only")
    out: dict[str, Any] = {"ok": True, "sent": share.what,
                           "to": "the user's own phone" if own else f"{person['say']}'s phone"}
    if share.url:
        out["opens_in"] = "Maps"
    if len(notes) > 1:
        out["notifications"] = len(notes)
    out["say"] = SENT
    return out


def tools() -> list[Tool]:
    return [Tool(
        "send_to_phone",
        "Send the latest answer, route, recipe or list from this conversation to someone's phone as a notification "
        "('send that to my phone', 'send me the recipe', 'text me the directions', 'send the list to Sam'). A route "
        "opens in Maps when tapped. The server keeps what was said and sends it: don't look it up again and don't "
        "write the text. "
        "what: latest (default), answer, route, recipe or list. person: whose phone, as said ('my', 'Sam'); leave "
        "it out for 'my phone' or 'me'. If it asks whose phone, ask that, then call again with person.",
        {"type": "object",
         "properties": {
             "what": {"type": "string", "enum": ["latest", "answer", "route", "recipe", "list"]},
             "person": {"type": "string", "description": "only when they name someone ('Sam', 'Sam's phone')"}},
         "additionalProperties": False},
        send_to_phone)]
