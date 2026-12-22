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
STOP_VERBS = {"stop", "silence", "quiet", "shush", "hush", "off"}


def stops_a_ring_elsewhere(text: str) -> bool:
    """A stop phrase that names the ring ("stop the timer", "turn off the alarm") or says stop ("stop", "silence",
    "turn it off"): with nothing ringing on this device it stops every ring on the other devices in the house
    (D104). Rings elsewhere are never shown or heard here, so this is the only way to reach them from here; when
    nothing rings anywhere the words end the conversation as before. "OK", "thanks" or "done" alone don't."""
    w = re.sub(r"[^a-z' ]+", " ", text.lower()).split()
    return is_stop_phrase(text) and any(x in RING_NOUNS or x in STOP_VERBS for x in w)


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


def extend_phrase_s(text: str) -> float | None:
    """Seconds to add to the ringing timer for an "add a minute" phrase, or None if it isn't one."""
    if re.search(r"\d\s*[.,/]\s*\d|\bhalf\b|\bquarter\b", text.lower()):
        return None                    # "1.5 minutes", "half a minute": the model, not a wrong whole number
    w = re.sub(r"[^a-z0-9' ]+", " ", text.lower().replace("+", " plus ")).split()
    if not w or len(w) > 9 or not any(x in EXTEND_WORDS for x in w) or not any(x.startswith("min") for x in w):
        return None
    n, numbers = 0, 0
    for x in w:
        if x.isdigit():
            n, numbers = int(x), numbers + 1
        elif x in EXTEND_NUMBERS and x not in ("a", "an", "one"):
            n, numbers = EXTEND_NUMBERS[x], numbers + 1
        elif x not in EXTEND_WORDS and x not in EXTEND_FILLER:
            return None
    if numbers > 1 or sum(x.startswith("min") for x in w) > 1:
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
