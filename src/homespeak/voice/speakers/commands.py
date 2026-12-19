# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Voice enrollment on a device, handled by the hub before the model (like the conversation endings): "learn my
voice" (with or without a name), the phrases to repeat, and "who am I?".

The words are matched here, so the model's tools and prompt are unchanged. While an enrollment is under way each
thing said is a phrase for it (the hub keeps the audio in memory until the voiceprint is made, then drops it);
"never mind" or "stop" ends it with nothing kept.
"""
from __future__ import annotations

import re
from typing import Any

from .recognizer import NEEDED, EnrollResult, Enrollment, Match
from .store import KEY_RE

PHRASES = [
    "The quick brown fox jumps over the lazy dog.",
    "What's the weather going to be like tomorrow morning?",
    "Please send the shopping list to my phone.",
    "Turn off the lights and wake me up at seven thirty.",
    "How long will it take to drive to the school today?",
]
MAX_MISSES = 2                     # phrases that were too short or unheard, before giving up
ENROLL_IDLE_S = 60.0

_FILL = r"(?:(?:hey|ok|okay|so|um+|uh|please|jarvis|hey jarvis|now|can you|could you|would you|will you|i want you to)[\s,]+)*"
_INTRO = r"(?:it'?s|i'?m|i am|this is|my name is|for|as)"
_TAIL = r"(?:[\s,.-]+" + _INTRO + r"\s+(?P<name>[a-z][a-z'-]{0,20}(?: [a-z][a-z'-]{0,20})?))?"
_LEARN = re.compile(
    r"^" + _FILL + r"(?:learn|remember|recogni[sz]e|enrol+|memori[sz]e|register)\s+"
    r"(?:my voice|my voiceprint|what my voice sounds like|how i sound|who i am|me|"
    r"the voice of (?P<of>[a-z][a-z'-]{0,20}(?: [a-z][a-z'-]{0,20})?))" + _TAIL + r"(?:[\s,]+please)?$")
_SETUP = re.compile(r"^" + _FILL + r"(?:set up|start) (?:voice recognition|voice id|speaker recognition)"
                    + _TAIL + r"(?:[\s,]+please)?$")
_WHO = re.compile(r"^" + _FILL + r"(?:who am i|who'?s talking|who is talking|who'?s speaking|who is speaking|"
                  r"do you (?:know|recogni[sz]e) (?:who i am|my voice|me)|do you know my voice)(?:[\s,]+please)?$")
_NAME = re.compile(r"^(?:(?:it'?s|i'?m|i am|this is|my name is|me,?|call me)\s+)?(?P<name>[a-z][a-z' -]{0,30}?)$")


def _clean(text: str) -> str:
    s = re.sub(r"[’`]", "'", (text or "").strip().lower())
    s = re.sub(r"[?!.]+$", "", s).strip()
    return re.sub(r"\s+", " ", s)


def voice_command(text: str) -> tuple[str, str] | None:
    """("learn", name or "") or ("who", "") or None."""
    s = _clean(text)
    m = _LEARN.match(s) or _SETUP.match(s)
    if m:
        name = (m.groupdict().get("of") or m.group("name") or "").strip(" ,'")
        return "learn", name
    if _WHO.match(s):
        return "who", ""
    return None


def said_name(text: str) -> str:
    m = _NAME.match(_clean(text).strip(" ,"))
    return m.group("name").strip(" ,'") if m else ""


def people(features: Any, enrolled: dict | None = None) -> dict[str, dict[str, Any]]:
    """Everyone a voice can be: `phones: people:` (with how to say them and their aliases), the drivers in `cars:`,
    and anyone already enrolled."""
    out: dict[str, dict[str, Any]] = {}
    for key, p in ((getattr(features, "phones", None) or {}).get("people") or {}).items():
        say = str(p.get("say") or key)
        out[key] = {"say": say.title() if say == say.lower() else say, "aliases": list(p.get("aliases") or [])}
    for car in ((getattr(features, "cars", None) or {}).get("vehicles") or {}).values():
        for d in getattr(car, "drivers", ()) or ():
            out.setdefault(d, {"say": d.title(), "aliases": []})
    for key in enrolled or {}:
        out.setdefault(key, {"say": key.title(), "aliases": []})
    return out


def find_person(known: dict[str, dict[str, Any]], name: str) -> tuple[str | None, str]:
    """(key, how to say them) for a name said, or (None, "") when it isn't one of them. With nobody set up at all,
    a plain name becomes its own key."""
    n = _clean(name).strip(" ,'")
    for cand in dict.fromkeys([n, n.split(" ")[0] if n else ""]):      # "Sam Lee": Sam, if not known whole
        for key, p in known.items():
            if cand and (cand == key or cand == p["say"].lower() or cand in [a.lower() for a in p["aliases"]]):
                return key, p["say"]
    if not known:
        key = re.sub(r"[^a-z0-9_-]+", "-", n).strip("-")
        if KEY_RE.match(key):
            return key, n.title()
    return None, ""


def speaker_say(person: str, features: Any, enrolled: dict | None = None) -> str:
    """How to address a matched speaker key: `phones: people: <key>: say`, else the capitalized key."""
    known = people(features, enrolled)
    entry = known.get(person)
    if entry and entry.get("say"):
        return str(entry["say"])
    return person.replace("_", " ").replace("-", " ").strip().title()


def names(known: dict[str, dict[str, Any]]) -> str:
    says = [p["say"] for p in known.values()]
    return says[0] if len(says) == 1 else ", ".join(says[:-1]) + " or " + says[-1] if says else ""


# ------------------------------------------------------------------ what is said

def ask_name() -> str:
    return "Sure. Who's speaking? Say your name."


def first_phrase(say: str) -> str:
    return (f"OK {say}, I'll learn your voice. Repeat each sentence after me. First: {PHRASES[0]}")


def next_phrase(e: Enrollment) -> str:
    return f"Now: {PHRASES[e.phrase]}"


def again(e: Enrollment) -> str:
    return f"I didn't catch enough of that. Again: {PHRASES[e.phrase]}"


def unknown_name(name: str, known: dict[str, dict[str, Any]]) -> str:
    who = names(known)
    return (f"I don't know {name.title()} here. The people set up are {who}." if who else
            f"I can't use {name!r} as a name. Try just your first name.")


def done(e: Enrollment, r: EnrollResult, known: dict[str, dict[str, Any]]) -> str:
    if r.ok:
        return f"Got it, {e.say}. I'll know your voice now."
    if r.reason == "sounds_like":
        other = known.get(r.other, {}).get("say") or r.other.title()
        return f"That sounds like {other}, who's already set up, so I didn't save it."
    if r.reason == "not_the_same":
        return (f"That doesn't sound like the voice I have for {e.say}, so I kept the old one. You can replace it "
                "on the Homespeak web page.")
    if r.reason == "inconsistent":
        return "Those didn't all sound like the same voice, so I didn't save it. Say learn my voice to try again."
    if r.reason == "off":
        return "Voice recognition isn't installed on the server, so I can't learn voices."
    return "I didn't get enough clear speech, so I didn't save it. Say learn my voice to try again."


def gave_up() -> str:
    return "I couldn't hear those clearly, so I stopped. Say learn my voice to try again."


def not_available() -> str:
    return "Voice recognition isn't installed on the server, so I can't learn voices."


def voice_enrollment_off() -> str:
    return "Learning voices is turned off here. It can be done on the Homespeak web page."


def who(match: Match | None, known: dict[str, dict[str, Any]], active: bool) -> str:
    if not active:
        return "I don't know anyone's voice yet. Say learn my voice to teach me yours."
    if match is None or match.reason == "too_short":
        return "I didn't hear enough to tell. Ask me again in a full sentence."
    if match.person:
        return f"You sound like {known.get(match.person, {}).get('say') or match.person.title()}."
    return "I'm not sure who you are."


def who_signed_in(key: str, say: str, match: Match | None, known: dict[str, dict[str, Any]], spoken: bool) -> str:
    """"who am I?" on the web page, signed in as person `key` (identity.py): the sign-in, and what the voice says."""
    base = f"You're signed in as {say}"
    if not spoken:
        return base + "."
    if match is None or match.reason == "too_short":
        return base + ". That was too short to tell from your voice."
    if match.person == key:
        return base + ", and your voice matches."
    if match.person:
        other = known.get(match.person, {}).get("say") or match.person.title()
        return base + f", but you sound like {other}, so I won't use {say}'s personal things for this."
    return base + ". I'm not sure from your voice this time."


__all__ = ["NEEDED", "PHRASES", "voice_command", "said_name", "people", "find_person", "speaker_say"]
