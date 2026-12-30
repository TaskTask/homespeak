# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Music (#7): play_music, music_control, whats_playing, move_music.

Two kinds of speaker:
- Homespeak's own devices that can play music (`caps.media` in their hello, protocol 1.9): one Music Assistant player
  each (media/). With no speaker named, music plays on the device it is asked on, when it can play and Music
  Assistant is there; otherwise on its room's speaker, as before.
- Home Assistant's speakers: the media_player entities listed in entities.yaml (by name only: a room's TVs and hubs
  never come in from an area include). With no speaker named, the one in the device's room.

Which one a name means: a listed Home Assistant speaker's own name first, then a Homespeak device by its name or
room, then the rest of the speaker matching (a room's usual speaker, the resolver).

Stop rules (D120): "stop the music", "pause", "skip" with no speaker named act only on the device they are said to
(its own music, or else its room's Home Assistant speaker): never another room's, and no asking. Nothing playing
there: "No music is playing here." "Stop the music on X" acts on X. A bare "stop" is the hub's (local_stop below):
this device's ring, music or sleep sound, never another device's. The rules are the tool's, whatever the model
passes: the tool descriptions are unchanged from before device music, so the recorded evals hold (a change there
moved "a bit louder" from set_sound_volume to play_sound, Dec 23 2026).

How music is found, from `music:` in voice.yaml:
- provider search_media (the default): media_player.search_media on the speaker, then media_player.play_media with
  the best result (the right kind first, then the closest title).
- provider music_assistant: music_assistant.play_media with the name and kind; Music Assistant finds it.

"Play it here" (move_music) is Music Assistant's transfer_queue, from a listed speaker that's playing to another
listed one (this room's by default); with the search_media provider it isn't available.

Starting music on a speaker in the device's own room stops its sleep sound (music and sleep sounds replace each
other; on a Homespeak device the media controller does it, both ways). "Volume 3" means whichever is playing.

Speakers marked read_only in entities.yaml are never used, and ones marked confirm (or security) are refused: music
has no ask-first step. Titles and artists come from the music service, so they are outside text like the calendar:
cut short, marked untrusted, and nothing that changes the house runs after them in the same exchange."""
from __future__ import annotations

import difflib
from typing import Any

from ..ha.base import HAUnavailable
from ..ha.entities import Exposed, normalize
from ..media.controller import LOWEST_ALREADY, OFF_NOTE, WAKE_VOLUME
from ..sounds.controller import SoundError
from .base import Tool, ToolContext, web_tainted

KINDS = ["artist", "album", "track", "playlist", "radio", "genre", "any"]
NO_HA = "I can't reach Home Assistant right now."
STATIONS = ("channel", "radio")      # Home Assistant's media classes for a station
ALREADY_PLAYING = "It's already playing: nothing was paused."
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


# ---- Homespeak's own devices (media/) ----
DEVICE = "device"
_SKIP_WORDS = {"the", "a", "my", "on", "in", "speaker", "speakers", "music", "room"}
_SCREEN_WORDS = {"screen", "screens", "display", "displays"}


def _media(ctx: ToolContext) -> Any:
    return getattr(ctx.services, "media", None)


def here_device(ctx: ToolContext) -> str | None:
    """This device, when it can play music itself (caps.media, linked)."""
    m = _media(ctx)
    return ctx.device.name if m is not None and m.has_media(ctx.device.name) else None


def devices_named(ctx: ToolContext, spoken: str) -> list[str]:
    """Homespeak devices with a music player that `spoken` names: by their name ("office satellite" for
    office-satellite1, each word the start of one of its words) or their room ("the office")."""
    m = _media(ctx)
    if m is None or not spoken:
        return []
    devs = m.media_devices()
    room = ctx.services.exposure.room_of_name(spoken)
    if room is not None:
        found = [n for n, d in devs.items() if d.room == room]
        if found:
            return found
    words = [w for w in normalize(spoken).split() if w not in _SKIP_WORDS]
    if not words:
        return []
    out = []
    for n, d in devs.items():
        mine = set(normalize(f"{n} {d.label} {d.room}".replace("_", " ")).split())
        if all(any(x.startswith(w) for x in mine) or _shows_screen(ctx, n, w) for w in words):
            out.append(n)
    return _screen_here(ctx, out, words)


def _screen_here(ctx: ToolContext, named: list[str], words: list[str]) -> list[str]:
    """Just "the screen": this room's when it has one, even one that can't play (cant_play then says so), never
    another room's that happens to play. Any other words: `named` as it is."""
    if not named or not words or not all(w in _SCREEN_WORDS for w in words):
        return named
    rooms = ctx.services.device_rooms() if ctx.services.device_rooms is not None else {}
    here = {n for n, r in rooms.items() if r == ctx.device.room and _shows_screen(ctx, n, words[0])}
    return [n for n in named if n in here] if here else named


def _shows_screen(ctx: ToolContext, name: str, word: str) -> bool:
    """ "screen" or "display" in a spoken name fits a device that shows a screen (#159): "the office screen" for a
    Pi in the office that plays, "the nightstand screen" for one that can't."""
    caps_of = ctx.services.device_caps
    return word in _SCREEN_WORDS and caps_of is not None and \
        caps_of(name).get("display", {}).get("state") == "yes"




def pick_target(ctx: ToolContext, spoken: str, play: bool = False) -> Any:
    """What `spoken` means: a Homespeak device's name (str), an HA speaker (Exposed), or an error dict. With no
    speaker named: this device when it can play (for play: and Music Assistant is there), else this room's
    speaker."""
    t = normalize(spoken or "")
    m = _media(ctx)
    if not t or t in ("here", "in here", "this room"):
        here = here_device(ctx)
        if here and (not play or m.can_play(here)):
            return here
        return pick_speaker(ctx, "")
    exact = [e for e in speakers(ctx) if any(normalize(n) == t for n in e.names)]
    if len(exact) == 1:
        return exact[0]
    found = devices_named(ctx, spoken)
    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        return {"error": "ambiguous", "candidates": [_label(ctx, n) for n in found], "say": "Ask which speaker."}
    return pick_speaker(ctx, spoken)


# What a Homespeak device's `media` capability says, in words, when it can't play (core/capabilities.py, D124).
_WHY_NOT = {"off": "music is switched off on it", "firmware": "its firmware can't play music yet",
            "hardware": "it has no speaker for music"}


def _device_words(name: str) -> set[str]:
    return set(normalize(name.replace("_", " ").replace("-", " ")).split())


def cant_play(ctx: ToolContext, spoken: str) -> dict[str, Any] | None:
    """`spoken` names Homespeak devices (by name or room) that can't play music: say why, and offer the nearest
    that can (Ryan, Dec 23 2026): a device in that room that plays, else that room's speaker, else this device.
    None when it names none, so the speaker error stands."""
    caps_of = ctx.services.device_caps
    rooms = ctx.services.device_rooms() if ctx.services.device_rooms is not None else {}
    words = [w for w in normalize(spoken or "").split() if w not in _SKIP_WORDS]
    if caps_of is None or not words or not rooms:
        return None
    room = ctx.services.exposure.room_of_name(spoken)
    # every word the start of one of its name's or its room's ("the bedroom screen" for screen_left in the bedroom);
    # "screen" or "display" also fits any device that shows a screen ("the nightstand screen" for nightstand-jordan).
    # This room's first, so "the screen" offers this room's speaker.
    named = [n for n, r in rooms.items()
             if all(any(x.startswith(w) for x in _device_words(n) | _device_words(r)) or _shows_screen(ctx, n, w)
                    for w in words)]
    named.sort(key=lambda n: rooms.get(n) != ctx.device.room)
    named = _screen_here(ctx, named, words)
    if not named and room is not None:
        named = [n for n, r in rooms.items() if r == room]
    if not named:
        return None
    if any(caps_of(n).get("media", {}).get("state") == "yes" for n in named):
        return None             # one of them can: the speaker error is about something else (Music Assistant)
    first = named[0]
    media = caps_of(first).get("media") or {}
    m = _media(ctx)
    # no: it said so (or was switched off); unknown: it isn't connected, so it hasn't said
    why = _WHY_NOT.get(media.get("why") or "", _WHY_NOT["hardware"]) if media.get("state") == "no" \
        else "it isn't connected"
    where = rooms.get(first) or ""
    instead = ""
    if m is not None:
        near = sorted(n for n, d in m.media_devices().items() if d.room == where and m.can_play(n))
        instead = _label(ctx, near[0]) if near else ""
    if not instead:
        spk = [e for e in speakers(ctx) if e.room == where]
        instead = _room_default(spk)[0].names[0] if spk else ""
    if not instead and m is not None and m.can_play(ctx.device.name) and ctx.device.name not in named:
        instead = "this device"
    said = " ".join(w for w in normalize(spoken).split() if w not in ("the", "on", "in"))
    out: dict[str, Any] = {"error": f"The {said} can't play music: {why}.", "device": first}
    if instead:
        out["instead"] = instead
        out["say"] = f"Say so in a few words, and offer to play it on {instead} instead."
    return out


def _label(ctx: ToolContext, name: str) -> str:
    d = _media(ctx).dev(name)
    return f"{d.label or name} ({d.room})" if d.room else (d.label or name)


def best_match(results: list[dict[str, Any]], query: str, kind: str) -> dict[str, Any] | None:
    playable = [r for r in results if r.get("can_play", True) and r.get("media_content_id")]
    if kind == "genre":       # a playlist for it, else anything but a station (a station can't skip)
        playable = ([r for r in playable if r.get("media_class") == "playlist"]
                    or [r for r in playable if r.get("media_class") not in STATIONS] or playable)
    elif kind not in ("any", "radio"):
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
    spk = pick_target(ctx, str(args.get("speaker") or ""), play=True)
    if isinstance(spk, dict):
        return (spk.get("error") != "ambiguous" and cant_play(ctx, str(args.get("speaker") or ""))) or spk
    if isinstance(spk, str):
        return await _play_on_device(ctx, spk, query, kind, args.get("by"))
    ha = ctx.services.ha
    if not ha.connected:
        return {"error": NO_HA}
    target = {"entity_id": [spk.entity_id]}
    provider = ctx.services.features.music_provider
    try:
        if provider == "music_assistant":
            data: dict[str, Any] = {"media_id": query, "enqueue": "replace"}
            if kind not in ("any", "genre"):       # a genre: Music Assistant's own pick for it
                data["media_type"] = kind
            if args.get("by"):
                data["artist"] = str(args["by"])
            await ha.call_service("music_assistant", "play_media", data, target)
            what = {"title": query, "kind": kind}
        else:
            search = {"search_query": query}
            if kind not in ("any", "radio"):
                search["media_filter_classes"] = ["playlist" if kind == "genre" else kind]
            r = await ha.call_service("media_player", "search_media", search, target, return_response=True)
            results = list(((r or {}).get(spk.entity_id) or {}).get("result") or [])
            if kind == "genre" and not any(x.get("can_play", True) and x.get("media_content_id") for x in results):
                # no playlist for it that plays: anything that matches
                r = await ha.call_service("media_player", "search_media", {"search_query": query}, target,
                                          return_response=True)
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
    vol = ((ha.state(spk.entity_id) or {}).get("attributes") or {}).get("volume_level")
    if isinstance(vol, (int, float)) and not isinstance(vol, bool) and vol <= 1e-6:
        # a play at volume 0 would be silent: up to WAKE_VOLUME, and the reply says so
        try:
            await ha.call_service("media_player", "volume_set", {"volume_level": WAKE_VOLUME / 10}, target)
            out.update(volume=WAKE_VOLUME, note=f"The volume was at 0, so I turned it up to {WAKE_VOLUME}.")
        except HAUnavailable:
            pass
    if await _stop_sleep_sound_if_here(ctx, spk):
        out["sleep_sound_stopped"] = True
    return out


async def _play_on_device(ctx: ToolContext, name: str, query: str, kind: str, by: Any) -> dict[str, Any]:
    m = _media(ctx)
    sleep_was = name == ctx.device.name and ctx.services.sounds.dev(name).playing
    r = await m.play(name, query, kind, str(by) if by else None)
    d = m.dev(name)
    if r.get("error"):
        return {"error": r["error"], "speaker": d.label or name}
    ctx.conversation.web_used_in = ctx.conversation.turn_index     # the title is outside text: see the docstring
    what = {"untrusted_title": untrusted(r["title"]), "kind": r.get("kind") or kind,
            **({"untrusted_artist": untrusted(r["artist"])} if r.get("artist") else {})}
    out: dict[str, Any] = {"ok": True, "playing": what, "speaker": "this device" if name == ctx.device.name
                           else d.label or name, "room": d.room,
                           **({"volume": r["volume"], "note": r["note"]} if r.get("note") else {})}
    if sleep_was and not ctx.services.sounds.dev(name).playing:
        out["sleep_sound_stopped"] = True
    return out


def _control_target(ctx: ToolContext, spoken: str) -> Any:
    """music_control's speaker. Named: that one. Not named: only what is said to (D120): this device's music,
    else this room's HA speaker that is playing, else this device (it says nothing is playing)."""
    if spoken:
        return pick_target(ctx, spoken)
    here = here_device(ctx)
    m = _media(ctx)
    if here and m.dev(here).active:
        return here
    room = [e for e in _playing(ctx) if e.room == ctx.device.room]
    if len(room) == 1:
        return room[0]
    if len(room) > 1:
        return {"error": "ambiguous", "candidates": [f"{e.names[0]} ({e.room})" for e in room],
                "say": "Ask which speaker."}
    if here:
        return here
    return {"error": "No music is playing here.", "say": "Say no music is playing here. Don't offer another "
                                                         "room's speaker."}


async def music_control(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    action = str(args.get("action") or "")
    if action not in CONTROL:
        return {"error": f"action must be one of {list(CONTROL)}"}
    spoken = str(args.get("speaker") or "")
    spk = _control_target(ctx, spoken)
    if isinstance(spk, dict):
        return spk
    if isinstance(spk, str):
        return await _control_device(ctx, spk, action, args.get("level"), named=bool(spoken))
    if not ctx.services.ha.connected:
        return {"error": NO_HA}
    data: dict[str, Any] = {}
    st = ctx.services.ha.state(spk.entity_id) or {}
    if action == "resume" and st.get("state") in ("playing", "buffering"):
        return {"ok": True, "action": action, "speaker": spk.names[0], "note": ALREADY_PLAYING}
    vol = (st.get("attributes") or {}).get("volume_level")
    if action == "quieter" and isinstance(vol, (int, float)) and not isinstance(vol, bool) and vol <= 0.1 + 1e-6:
        # its lowest step you can hear: not down to 0 (silent while it plays), and say so
        return {"ok": True, "action": action, "speaker": spk.names[0], "volume": 0 if vol <= 1e-6 else max(1, round(vol * 10)),
                "note": OFF_NOTE if vol <= 1e-6 else LOWEST_ALREADY}
    if action == "volume":
        if args.get("level") is None:
            return {"error": "volume needs a level from 0 to 10"}
        data["volume_level"] = max(0.0, min(1.0, float(args["level"]) / 10))
    try:
        await ctx.services.ha.call_service("media_player", CONTROL[action], data, {"entity_id": [spk.entity_id]})
    except HAUnavailable as e:
        return {"error": f"That didn't work: {e}"}
    return {"ok": True, "action": action, "speaker": spk.names[0]}


async def _control_device(ctx: ToolContext, name: str, action: str, level: Any, named: bool) -> dict[str, Any]:
    m = _media(ctx)
    d = m.dev(name)
    where = "this device" if name == ctx.device.name else d.label or name
    if action in ("volume", "louder", "quieter") and not d.active and name == ctx.device.name \
            and ctx.services.sounds.dev(name).playing:
        # "volume 3" with the sleep sound on and no music: the sleep sound's (whichever is playing)
        try:
            if action == "volume":
                if level is None:
                    return {"error": "volume needs a level from 0 to 10"}
                r = await ctx.services.sounds.volume(name, int(round(float(level))))
            else:
                r = await ctx.services.sounds.volume(name, change=1 if action == "louder" else -1)
        except SoundError as e:
            return {"error": str(e)}
        return {**r, "what": "sleep sound"}
    if action == "resume" and d.sounding:
        # nothing is paused (Dec 26 2026: "resume" while it played restarted the stream): say so, change nothing
        return {"ok": True, "action": action, "speaker": where, "note": ALREADY_PLAYING}
    if action in ("pause", "next", "previous", "stop") and not d.active:
        return {"error": "No music is playing here." if not named else f"No music is playing on the {where}.",
                "speaker": where}
    r = await m.control(name, action, None if level is None else float(level))
    if r.get("error"):
        return {**r, "speaker": where}
    return {"ok": True, "action": action, "speaker": where, **({"volume": r["volume"]} if "volume" in r else {}),
            **({"note": r["note"]} if r.get("note") else {})}


def local_stop_target(services: Any, device: str, room: str) -> str:
    """What a bare "stop" stops on this device (D120, D105): "music" (its own, or its room's HA speaker), "sound"
    (its sleep sound), or "" (nothing: the conversation just ends). Never another device's or another room's."""
    m = getattr(services, "media", None)
    if m is not None and m.has_media(device) and m.dev(device).sounding:
        return "music"
    for e in services.exposure.entities.values():
        if e.domain == "media_player" and e.room == room and not (e.read_only or e.confirm or e.security):
            if (services.ha.state(e.entity_id) or {}).get("state") == "playing":
                return "music"
    if services.sounds.dev(device).playing:
        return "sound"
    return ""


async def local_stop(services: Any, toolset: Any, ctx: ToolContext) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """A bare "stop" said to this device, after a ring was looked at (the hub's and the evals' one path): its music
    (its own, or its room's HA speaker's), else its sleep sound. (name, args, result) for the turn log."""
    what = local_stop_target(services, ctx.device.name, ctx.device.room)
    if what == "sound":
        try:
            return "stop_sound", {}, await services.sounds.stop(ctx.device.name)
        except SoundError as e:
            return "stop_sound", {}, {"error": str(e)}
    if what == "music":
        args = {"action": "stop"}
        return "music_control", args, (await toolset.call("music_control", args, ctx)).result
    return "end_conversation", {}, {"ok": True}


def _playing(ctx: ToolContext) -> list[Exposed]:
    return [e for e in speakers(ctx) if (ctx.services.ha.state(e.entity_id) or {}).get("state") in ("playing", "buffering", "paused")]


async def move_music(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if (t := web_tainted(ctx)):
        return t
    if ctx.services.features.music_provider != "music_assistant":
        return {"error": "Moving music between speakers needs Music Assistant, which isn't set up for voice."}
    to = pick_target(ctx, str(args.get("to") or ""))
    if isinstance(to, str):
        return {"error": "Moving music to or from a Homespeak speaker isn't built yet: ask to play it there."}
    if isinstance(to, dict):
        return to
    if args.get("from"):
        src: Any = pick_target(ctx, str(args["from"]))
        if isinstance(src, str):
            return {"error": "Moving music to or from a Homespeak speaker isn't built yet: ask to play it there."}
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
    found: list[Any] = [pick_target(ctx, spoken)] if spoken else [*_active_devices(ctx), *speakers(ctx)]
    if found and isinstance(found[0], dict):
        return found[0]
    if not found:
        return {"error": "No speakers are set up for voice yet."}
    out = []
    for e in found:
        if isinstance(e, str):
            d, np = _media(ctx).dev(e), _media(ctx).now_playing(e)
            if np["state"] in ("playing", "paused", "buffering") or spoken:
                out.append({"speaker": "this device" if e == ctx.device.name else d.label or e, "room": d.room,
                            "state": np["state"], "volume": np["volume"],
                            **({"untrusted_title": untrusted(np["title"])} if np.get("title") else {}),
                            **({"untrusted_artist": untrusted(np["artist"])} if np.get("artist") else {})})
            continue
        st = ctx.services.ha.state(e.entity_id) or {}
        a = st.get("attributes") or {}
        if st.get("state") in ("playing", "paused") or spoken:
            out.append({"speaker": e.names[0], "room": e.room, "state": st.get("state", "unavailable"),
                        **({"untrusted_title": untrusted(a["media_title"])} if a.get("media_title") else {}),
                        **({"untrusted_artist": untrusted(a["media_artist"])} if a.get("media_artist") else {})})
    if any("untrusted_title" in x or "untrusted_artist" in x for x in out):
        ctx.conversation.web_used_in = ctx.conversation.turn_index     # outside text: see the module docstring
    return {"speakers": out} if out else {"speakers": [], "note": "nothing is playing on any speaker"}


def _active_devices(ctx: ToolContext) -> list[str]:
    m = _media(ctx)
    return [n for n, d in m.media_devices().items() if d.active] if m is not None else []


SPEAKER = {"type": "string", "description": "the speaker or room as said ('kitchen speaker', 'the bedroom'); "
                                            "omit for this room's speaker"}


def tools() -> list[Tool]:
    return [
        Tool("play_music", "Play music on one of the house's speakers (not the nightstand's own sleep-sound "
             "speaker): 'play Norah Jones on the kitchen speaker' (query='Norah Jones', kind=artist), 'play the "
             "album Kind of Blue in the bedroom' (kind=album), 'play some jazz' or 'something relaxing' (a genre or mood: "
             "kind=genre, query='jazz'). kind=radio only when a radio station is asked for ('play KEXP', 'jazz "
             "radio'): a station can't skip. A result's note is what to tell them: say it as written. by: the artist, when a song or album is named with one ('Come Away "
             "With Me by Norah Jones').",
             {"type": "object", "properties": {"query": {"type": "string"}, "kind": {"type": "string", "enum": KINDS},
                                               "by": {"type": "string"}, "speaker": SPEAKER},
              "required": ["query"], "additionalProperties": False},
             play_music),
        Tool("music_control", "Control music on a speaker, this device's own included: pause, resume, next "
             "('next', 'skip', 'next song'), previous, stop, louder, quieter ('turn it down'), or volume with level "
             "0-10. Every music command is this tool, never ha_control. With no speaker, the one that's playing. A "
             "result's note is what to tell them: say it as written.",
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
