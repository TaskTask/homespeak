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
# Verbs that make a ring-naming phrase a request to stop it ("cancel the pasta timer" is a different request).
STOP_VERBS = {"stop", "silence", "quiet", "shush", "hush", "off", "dismiss"}
MAX_RING_WORDS = 2      # words naming which ring ("the kitchen timer", "the pasta timer"), just before the noun


def stops_a_ring_elsewhere(text: str) -> bool:
    """An explicit request to stop a ring, naming it ("stop the timer", "turn off the alarm", "turn off the kitchen
    timer"): said to a device with nothing ringing on it, it stops every ring on the other devices in the house
    (D104). A bare "stop" never does: it only does what makes sense on the device it was said to (its own ring,
    its sound, its reply), as do "OK", "thanks" or "done"."""
    w = re.sub(r"[^a-z' ]+", " ", text.lower().replace("o.k.", "ok")).split()
    # one request about one ring: "stop the timer and set another timer" goes to the model, which does both
    if not w or len(w) > 10 or NUM.search(text) or sum(x in RING_NOUNS for x in w) != 1 or "and" in w:
        return False
    if not any(x in STOP_VERBS for x in w):
        # "enough with the alarm" still names the ring; "cancel the timer" is about timers that run here
        return "cancel" not in w and is_stop_phrase(text)
    # words outside the stop vocabulary may only name the ring: at most two, right before a ring noun
    i, extra = 0, 0
    while i < len(w):
        if w[i] in STOP_WORDS or w[i] in FILLER or w[i] in RING_NOUNS:
            i += 1
            continue
        j = i
        while j < len(w) and not (w[j] in STOP_WORDS or w[j] in FILLER or w[j] in RING_NOUNS):
            j += 1
        if j - i > MAX_RING_WORDS or j >= len(w) or w[j] not in RING_NOUNS:
            return False
        extra += j - i
        i = j
    return extra <= MAX_RING_WORDS


SNOOZE = re.compile(r"\bsnooze\b|\b(five|5|nine|9|ten|10) more minutes\b")


def is_snooze_phrase(text: str) -> bool:
    w = re.sub(r"[^a-z0-9' ]+", " ", text.lower()).split()
    return bool(w) and len(w) <= 8 and bool(SNOOZE.search(" ".join(w))) and \
        all(x in STOP_WORDS or x in FILLER or x in SNOOZE_FILLER for x in w)


SNOOZE_FILLER = {"snooze", "five", "5", "nine", "9", "ten", "10", "more", "minutes", "for", "let", "me", "sleep"}


# "add a minute", "one more minute", "give me another two minutes", "plus 5 minutes" while a timer rings (#90): the
# server adds the time without asking the model. Up to 10 minutes; anything else goes to the model.
EXTEND_WORDS = {"add", "another", "more", "plus", "extra"}
EXTEND_FILLER = {"a", "an", "one", "minute", "minutes", "min", "mins", "to", "it", "give", "me", "us", "just",
                 "please", "the", "timer", "on", "for", "make", "that", "ok", "okay", "oh", "um", "uh", "hey", "can",
                 "you", "i", "need", "let's", "lets", "do", "and", "yeah", "yes"}
EXTEND_NUMBERS = {"one": 1, "a": 1, "an": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                  "eight": 8, "nine": 9, "ten": 10}
# "minute" as speech to text hears it over (or just after) a ring: on Dec 28 2026 "add a minute" to the ringing
# Satellite1 was heard as "Add a mint." and the model put mint on the shopping list. While a timer rings here
# these are the minute; "add mint to the shopping list" names the list and still goes to the model.
MINUTE_WORDS = {"minute", "minutes", "minute's", "min", "mins", "mint", "mints", "minit", "minits", "minnit",
                "minnits", "minet", "minets", "minuet", "minuets", "minnut", "minnuts"}
# ... and "add" as it is heard at the start of one: "at a minute", "ad a minute"
ADD_SOUNDALIKES = {"at", "ad", "adds"}


# What speech to text is biased toward in an alert turn while a timer rings (Scribe's keyterms), so "add a minute"
# over the ring isn't heard as "Add a mint." (Dec 28 2026). Only then: biasing every turn toward "minute" would
# mishear ordinary words, and the keyterm premium is billed on the audio while a list is set.
ALERT_KEYTERMS = ["add a minute", "add one minute", "add two minutes", "five more minutes", "minute", "minutes",
                  "snooze", "stop the timer"]


def extend_phrase_s(text: str) -> float | None:
    """Seconds to add to the ringing timer for an "add a minute" phrase, or None if it isn't one."""
    if re.search(r"\d\s*[.,/]\s*\d|\bhalf\b|\bquarter\b", text.lower()):
        return None                    # "1.5 minutes", "half a minute": the model, not a wrong whole number
    w = re.sub(r"[^a-z0-9' ]+", " ", text.lower().replace("+", " plus ")).split()
    w = [x.strip("'") for x in w]
    w = [x for x in w if x]
    if len(w) > 1 and w[0] in ADD_SOUNDALIKES and (w[1] in EXTEND_NUMBERS or w[1].isdigit()):
        w[0] = "add"                   # "at a minute", not "at the minute"
    if not w or len(w) > 9 or not any(x in EXTEND_WORDS for x in w) or not any(x in MINUTE_WORDS for x in w):
        return None
    n, numbers = 0, 0
    for x in w:
        if x.isdigit():
            n, numbers = int(x), numbers + 1
        elif x in EXTEND_NUMBERS and x not in ("a", "an", "one"):
            n, numbers = EXTEND_NUMBERS[x], numbers + 1
        elif x not in EXTEND_WORDS and x not in EXTEND_FILLER and x not in MINUTE_WORDS:
            return None
    if numbers > 1 or sum(x in MINUTE_WORDS for x in w) > 1:
        return None                    # "add 2 3 minutes", "add a minute to the 5 minute timer": the model
    n = n or 1
    return n * 60.0 if 1 <= n <= 10 else None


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
