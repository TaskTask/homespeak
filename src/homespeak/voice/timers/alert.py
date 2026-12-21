# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""What a ringing timer says, and which spoken words stop it."""
from __future__ import annotations

import re

from .store import Timer

# Words that may appear in a "stop the alert" utterance. One of STOP_WORDS must be there, and nothing outside
# FILLER, so "stop" and "OK, thanks" stop the ring but "stop the rain" or "OK, add five minutes" go to the brain.
STOP_WORDS = {"stop", "ok", "okay", "kay", "dismiss", "enough", "thanks", "thank", "cancel", "quiet", "off", "silence",
              "shush", "hush", "done", "alright", "gotit"}
FILLER = {"you", "it", "the", "that", "this", "timer", "timers", "alarm", "alert", "please", "hey", "yes", "yeah",
          "all", "right", "got", "i", "i'm", "im", "up", "turn", "shut", "now", "be", "oh", "um", "uh", "and", "so",
          "very", "much", "a", "my", "its", "it's", "is", "are", "both", "them", "those", "sound", "ringing",
          "beeping", "noise", "thats", "that's", "fine", "good", "great", "awake", "coming", "cool"}
NUM = re.compile(r"\d")


def is_stop_phrase(text: str) -> bool:
    w = re.sub(r"[^a-z' ]+", " ", text.lower().replace("o.k.", "ok").replace("got it", "gotit")).split()
    if not w or len(w) > 8 or NUM.search(text):
        return False
    return any(x in STOP_WORDS for x in w) and all(x in STOP_WORDS or x in FILLER for x in w)


RING_NOUNS = {"timer", "timers", "alarm", "alert", "ringing", "beeping"}


def stops_a_ring_elsewhere(text: str) -> bool:
    """A stop phrase that names the ring ("stop the timer", "turn off the alarm"): with nothing ringing on this
    device it stops a ring on another device in the house (D104). A bare "stop" or "OK" doesn't: that ends the
    conversation here as before."""
    w = re.sub(r"[^a-z' ]+", " ", text.lower()).split()
    return is_stop_phrase(text) and any(x in RING_NOUNS for x in w)


SNOOZE = re.compile(r"\bsnooze\b|\b(five|5|nine|9|ten|10) more minutes\b")


def is_snooze_phrase(text: str) -> bool:
    w = re.sub(r"[^a-z0-9' ]+", " ", text.lower()).split()
    return bool(w) and len(w) <= 8 and bool(SNOOZE.search(" ".join(w))) and \
        all(x in STOP_WORDS or x in FILLER or x in SNOOZE_FILLER for x in w)


SNOOZE_FILLER = {"snooze", "five", "5", "nine", "9", "ten", "10", "more", "minutes", "for", "let", "me", "sleep"}


def announcement(new: list[Timer]) -> str:
    """'The pasta timer is done.' / 'The 5 minute timer and the tea timer are done.' / "It's 7 AM: your alarm."
    Alarms first, then the timers in one sentence."""
    parts = []
    for a in (t for t in new if t.kind == "alarm"):
        parts.append(f"It's {a.clock}, your {a.label} alarm." if a.label else f"It's {a.clock}, your alarm.")
    names = [f"the {t.name}" for t in new if t.kind != "alarm"]
    if names:
        joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        parts.append(f"{joined[0].upper()}{joined[1:]} {'is' if len(names) == 1 else 'are'} done.")
    return " ".join(parts)
