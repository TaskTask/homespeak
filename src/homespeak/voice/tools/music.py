# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Music on Home Assistant's speakers (#7): play_music, music_control, whats_playing, move_music.

Speakers are the media_player entities listed in entities.yaml (by name only: a room's TVs and hubs never come in
from an area include). With no speaker named, the one in the nightstand's room is used.

How music is found, from `music:` in voice.yaml:
- provider search_media (the default): media_player.search_media on the speaker, then media_player.play_media with
  the best result (the right kind first, then the closest title).
- provider music_assistant: music_assistant.play_media with the name and kind; Music Assistant finds it.

"Play it here" (move_music) is Music Assistant's transfer_queue, from a listed speaker that's playing to another
listed one (this room's by default); with the search_media provider it isn't available.

Starting music on a speaker in the nightstand's own room stops the sleep sound (the nightstand can't pause it).

Speakers marked read_only in entities.yaml are never used, and ones marked confirm (or security) are refused: music
has no ask-first step. Titles and artists come from the music service, so they are outside text like the calendar:
cut short, marked untrusted, and nothing that changes the house runs after them in the same exchange."""
from __future__ import annotations

import difflib
from typing import Any

from ..ha.base import HAUnavailable
from ..ha.entities import Exposed, normalize
from ..sounds.controller import SoundError
from .base import Tool, ToolContext, web_tainted

KINDS = ["artist", "album", "track", "playlist", "radio", "any"]
NO_HA = "I can't reach Home Assistant right now."
CONTROL = {"pause": "media_pause", "resume": "media_play", "next": "media_next_track",
           "previous": "media_previous_track", "stop": "media_stop", "louder": "volume_up",
           "quieter": "volume_down", "volume": "volume_set"}


def speakers(ctx: ToolContext) -> list[Exposed]:
    return [e for e in ctx.services.exposure.entities.values()
            if e.domain == "media_player" and not (e.read_only or e.confirm or e.security)]


MAX_TITLE = 80


def untrusted(text: Any) -> str:
    """Outside text (a title or an artist), cut short."""
    return " ".join(str(text).split())[:MAX_TITLE]


def pick_speaker(ctx: ToolContext, spoken: str) -> Exposed | dict[str, Any]:
    """The speaker meant by `spoken` (a speaker's name or a room), or this room's; an error dict otherwise."""
    all_ = speakers(ctx)
    if not all_:
        return {"error": "No speakers are set up for voice yet."}
    x = ctx.services.exposure
    t = normalize(spoken or "")
    if not t or t in ("here", "in here", "this room"):
        found = _room_default([e for e in all_ if e.room == ctx.device.room])
        where = "in this room"
    elif (room := x.room_of_name(spoken)) is not None:
        found = _room_default([e for e in all_ if e.room == room])
        where = f"in the {spoken}"
    else:
        found = [e for e in all_ if any(normalize(n) == t for n in e.names)]
        if not found:
            found = [e for e in all_ if any(t in normalize(n) or normalize(n) in t for n in e.names)]
        if not found:
            r = ctx.services.resolver.resolve(spoken, ctx.device.room, ctx.device.name)
            ids = {e.entity_id for e in all_}
            found = [e for e in (r.entities if r.ok else r.candidates) if e.entity_id in ids]
        where = f"called {spoken}"
    if len(found) == 1:
        return found[0]
    if not found:
        return {"error": f"There's no speaker {where} that voice can use.",
                "speakers": [f"{e.names[0]} ({e.room})" for e in all_]}
    return {"error": "ambiguous", "candidates": [f"{e.names[0]} ({e.room})" for e in found],
            "say": "Ask which speaker."}


def _room_default(found: list[Exposed]) -> list[Exposed]:
    """A room's speakers, or just its usual one (`default: true` in entities.yaml) when it has several."""
    d = [e for e in found if e.default]
    return d if len(found) > 1 and len(d) == 1 else found


def best_match(results: list[dict[str, Any]], query: str, kind: str) -> dict[str, Any] | None:
    playable = [r for r in results if r.get("can_play", True) and r.get("media_content_id")]
    if kind not in ("any", "radio"):
        playable = [r for r in playable if r.get("media_class") == kind] or playable
    if not playable:
        return None
    q = query.lower()
    return max(playable, key=lambda r: (str(r.get("title", "")).lower() == q,
                                        difflib.SequenceMatcher(None, q, str(r.get("title", "")).lower()).ratio()))


async def _stop_sleep_sound_if_here(ctx: ToolContext, spk: Exposed) -> bool:
    d = ctx.services.sounds.dev(ctx.device.name)
    if spk.room != ctx.device.room or not d.playing:
        return False
    try:
        await ctx.services.sounds.stop(ctx.device.name)
        return True
    except SoundError:
        return False


async def play_music(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    query = str(args.get("query") or "").strip()
    kind = str(args.get("kind") or "any")
    if not query:
        return {"error": "what should I play?"}
    if kind not in KINDS:
        return {"error": f"kind must be one of {KINDS}"}
    spk = pick_speaker(ctx, str(args.get("speaker") or ""))
    if isinstance(spk, dict):
        return spk
    ha = ctx.services.ha
    if not ha.connected:
        return {"error": NO_HA}
    target = {"entity_id": [spk.entity_id]}
    provider = ctx.services.features.music_provider
    try:
        if provider == "music_assistant":
            data: dict[str, Any] = {"media_id": query, "enqueue": "replace"}
            if kind not in ("any",):
                data["media_type"] = kind
            if args.get("by"):
                data["artist"] = str(args["by"])
            await ha.call_service("music_assistant", "play_media", data, target)
            what = {"title": query, "kind": kind}
        else:
            search = {"search_query": query}
            if kind not in ("any", "radio"):
                search["media_filter_classes"] = [kind]
            r = await ha.call_service("media_player", "search_media", search, target, return_response=True)
            results = list(((r or {}).get(spk.entity_id) or {}).get("result") or [])
            if args.get("by"):
                by = str(args["by"]).lower()
                results = [x for x in results if by in str(x).lower()] or results
            item = best_match(results, query, kind)
            if item is None:
                return {"error": f"I couldn't find {query} to play.", "speaker": spk.names[0]}
            await ha.call_service("media_player", "play_media", {
                "media_content_id": item["media_content_id"], "media_content_type": item.get("media_content_type")
                or "music"}, target)
            what = {"untrusted_title": untrusted(item.get("title") or query), "kind": item.get("media_class")}
            ctx.conversation.web_used_in = ctx.conversation.turn_index     # outside text: see the module docstring
    except HAUnavailable as e:
        return {"error": f"That didn't work: {e}"}
    out = {"ok": True, "playing": what, "speaker": spk.names[0], "room": spk.room}
    if await _stop_sleep_sound_if_here(ctx, spk):
        out["sleep_sound_stopped"] = True
    return out


async def music_control(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    action = str(args.get("action") or "")
    if action not in CONTROL:
        return {"error": f"action must be one of {list(CONTROL)}"}
    spoken = str(args.get("speaker") or "")
    if not spoken:
        playing = _playing(ctx)
        here = [e for e in playing if e.room == ctx.device.room]
        spk: Exposed | dict[str, Any] = (here or playing)[0] if len(here or playing) == 1 else \
            pick_speaker(ctx, "")
    else:
        spk = pick_speaker(ctx, spoken)
    if isinstance(spk, dict):
        return spk
    if not ctx.services.ha.connected:
        return {"error": NO_HA}
    data: dict[str, Any] = {}
    if action == "volume":
        if args.get("level") is None:
            return {"error": "volume needs a level from 0 to 10"}
        data["volume_level"] = max(0.0, min(1.0, float(args["level"]) / 10))
    try:
        await ctx.services.ha.call_service("media_player", CONTROL[action], data, {"entity_id": [spk.entity_id]})
    except HAUnavailable as e:
        return {"error": f"That didn't work: {e}"}
    return {"ok": True, "action": action, "speaker": spk.names[0]}


def _playing(ctx: ToolContext) -> list[Exposed]:
    return [e for e in speakers(ctx) if (ctx.services.ha.state(e.entity_id) or {}).get("state") in ("playing", "paused")]


async def move_music(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    if ctx.services.features.music_provider != "music_assistant":
        return {"error": "Moving music between speakers needs Music Assistant, which isn't set up for voice."}
    to = pick_speaker(ctx, str(args.get("to") or ""))
    if isinstance(to, dict):
        return to
    if args.get("from"):
        src: Exposed | dict[str, Any] = pick_speaker(ctx, str(args["from"]))
    else:
        others = [e for e in _playing(ctx) if e.entity_id != to.entity_id]
        src = others[0] if len(others) == 1 else (
            {"error": "Nothing is playing on another speaker."} if not others else
            {"error": "ambiguous", "candidates": [f"{e.names[0]} ({e.room})" for e in others],
             "say": "Ask which speaker to move the music from."})
    if isinstance(src, dict):
        return src
    if src.entity_id == to.entity_id:
        return {"error": f"The music is already on the {to.names[0]}."}
    if not ctx.services.ha.connected:
        return {"error": NO_HA}
    try:
        await ctx.services.ha.call_service("music_assistant", "transfer_queue",
                                           {"source_player": src.entity_id, "auto_play": True},
                                           {"entity_id": [to.entity_id]})
    except HAUnavailable as e:
        return {"error": f"That didn't work: {e}"}
    out = {"ok": True, "from": src.names[0], "to": to.names[0], "room": to.room}
    if await _stop_sleep_sound_if_here(ctx, to):
        out["sleep_sound_stopped"] = True
    return out


async def whats_playing(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    spoken = str(args.get("speaker") or "")
    found: list[Any] = [pick_speaker(ctx, spoken)] if spoken else speakers(ctx)
    if found and isinstance(found[0], dict):
        return found[0]
    if not found:
        return {"error": "No speakers are set up for voice yet."}
    out = []
    for e in found:
        st = ctx.services.ha.state(e.entity_id) or {}
        a = st.get("attributes") or {}
        if st.get("state") in ("playing", "paused") or spoken:
            out.append({"speaker": e.names[0], "room": e.room, "state": st.get("state", "unavailable"),
                        **({"untrusted_title": untrusted(a["media_title"])} if a.get("media_title") else {}),
                        **({"untrusted_artist": untrusted(a["media_artist"])} if a.get("media_artist") else {})})
    if any(len(x) > 3 for x in out):
        ctx.conversation.web_used_in = ctx.conversation.turn_index     # outside text: see the module docstring
    return {"speakers": out} if out else {"speakers": [], "note": "nothing is playing on any speaker"}


SPEAKER = {"type": "string", "description": "the speaker or room as said ('kitchen speaker', 'the bedroom'); "
                                            "omit for this room's speaker"}


def tools() -> list[Tool]:
    return [
        Tool("play_music", "Play music on one of the house's speakers (not the nightstand's own sleep-sound "
             "speaker): 'play Norah Jones on the kitchen speaker' (query='Norah Jones', kind=artist), 'play the "
             "album Kind of Blue in the bedroom' (kind=album). by: the artist, when a song or album is named with "
             "one ('Come Away With Me by Norah Jones').",
             {"type": "object", "properties": {"query": {"type": "string"}, "kind": {"type": "string", "enum": KINDS},
                                               "by": {"type": "string"}, "speaker": SPEAKER},
              "required": ["query"], "additionalProperties": False},
             play_music),
        Tool("music_control", "Control music on a speaker: pause, resume, next, previous, stop, louder, quieter, or "
             "volume with level 0-10. With no speaker, the one that's playing.",
             {"type": "object", "properties": {"action": {"type": "string", "enum": list(CONTROL)},
                                               "level": {"type": "number"}, "speaker": SPEAKER},
              "required": ["action"], "additionalProperties": False},
             music_control),
        Tool("whats_playing", "What's playing on the speakers (or one speaker).",
             {"type": "object", "properties": {"speaker": SPEAKER}, "additionalProperties": False}, whats_playing),
        Tool("move_music", "Move the music that's playing to another speaker: 'play it here', 'move the music to "
             "the kitchen'. to: where it goes (omit for this room); from: where it's playing, only if several are.",
             {"type": "object", "properties": {"to": SPEAKER, "from": SPEAKER}, "additionalProperties": False},
             move_music),
    ]
