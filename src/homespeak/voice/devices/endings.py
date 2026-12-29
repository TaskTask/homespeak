# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Words that end the conversation: "stop listening", "never mind", "that's all", "goodbye", "be quiet", "stop".

The hub checks what was heard against these before the model is asked (devices/hub.py). A match ends the turn at
once: no reply, no follow-up window, the mic back to the wake word. The whole utterance must be made of these
phrases and a little filler ("okay", "no", "thanks"), so "stop the fan", "never mind the lamp, turn on the AC" or
"okay" on its own still go to the model.

ending() says which kind:
- "stop": "stop", "stop it", "be quiet", "shush", "shut up"... As well as ending the conversation these stop what
  is sounding: a ringing timer or alarm, the sleep sound, or music on a speaker.
- "end": everything else ("stop listening", "never mind", "that's all", "goodbye", "thanks", "cancel"). Ends the
  conversation and leaves sounds and music playing (a ringing timer still rings, and the alert turn reopens).

closes_screen() is for while the screen holds a long reply (instructions, a recipe; it says so with `reading`):
"close", "close that", "done", "I'm done" close it and end the conversation. A bare "stop" or "stop listening"
never does: they end the conversation and leave the instructions up. closes_timer_view() is the part of those
that names the timer view ("close the timer"): with a timer running and a screen, it closes the view even if the
screen didn't say it was up, and never reaches the model (which took it to mean cancel).
"""
from __future__ import annotations

import re

STOP = ["stop", "stop it", "stop that", "stop now", "be quiet", "quiet", "shush", "hush", "shut up", "silence",
        "enough", "that's enough", "that is enough"]
END = ["stop listening", "you can stop listening", "stop talking", "never mind", "nevermind", "forget it",
       "forget about it", "that's all", "that is all", "that's it", "that's everything", "that'll be all",
       "that will be all", "that'll do", "that's all i need", "that's all i needed", "nothing", "nothing else",
       "i'm done", "we're done", "all done", "done", "i'm good", "i'm all set", "all set", "goodbye", "good bye",
       "bye", "bye bye", "see you", "go away", "cancel", "cancel that", "thanks", "thank you", "thank you very much",
       "thanks a lot", "thanks so much", "thank you so much", "no thanks", "no thank you"]
# with a held reply on the screen (closes_screen): these close it. "close it" / "close that" are only taken this way
# then; otherwise they go to the model (they may mean the blinds just talked about).
CLOSE = ["close", "close it", "close that", "close this", "close the screen", "close the recipe",
         "close the instructions", "close the steps", "done", "i'm done", "all done", "we're done", "i'm finished",
         "finished", "i'm finished with it", "done with it", "i'm done with it", "dismiss", "dismiss it",
         "dismiss that", "hide it", "hide that", "clear the screen", "you can close it", "you can close that",
         "close the timer", "close the timers", "hide the timer", "hide the timers", "hide timers"]
# filler allowed around and between them; never enough on its own ("okay" alone, "no" alone go to the model)
FILLER = ["ok", "okay", "kay", "alright", "all right", "oh", "um", "umm", "uh", "hmm", "well", "actually", "no",
          "nah", "nope", "hey", "jarvis", "hey jarvis", "so", "and", "just", "please", "you can", "then", "for now",
          "now", "for tonight", "anyway", "great", "cool", "perfect", "good", "sorry"]

_PHRASES = sorted([(p.split(), "stop") for p in STOP] + [(p.split(), "end") for p in END]
                  + [(p.split(), "") for p in FILLER], key=lambda x: -len(x[0]))
MAX_WORDS = 12


def _words(text: str) -> list[str]:
    t = text.lower().replace("’", "'").replace("o.k.", "ok")
    t = re.sub(r"\bthats\b", "that's", t)
    t = re.sub(r"\b(im)\b", "i'm", t)
    return re.sub(r"[^a-z' ]+", " ", t).split()


_CLOSE_PHRASES = sorted([(p.split(), "close") for p in CLOSE] + [(p.split(), "end") for p in END]
                        + [(p.split(), "") for p in FILLER], key=lambda x: -len(x[0]))


def _kinds(w: list[str], phrases) -> set[str] | None:
    """The kinds of phrase the words are made of, or None if a word isn't part of one."""
    kinds: set[str] = set()
    i = 0
    while i < len(w):
        for words, kind in phrases:           # longest first: "stop listening" before "stop"
            if w[i:i + len(words)] == words:
                if kind:
                    kinds.add(kind)
                i += len(words)
                break
        else:
            return None                       # a word that isn't part of an ending: a request for the model
    return kinds


def closes_screen(text: str) -> bool:
    """Whether the words close a reply held on the screen: a close phrase, maybe with an ending and filler
    ("okay I'm done, thanks"). Never a bare "stop" or "stop listening"."""
    w = _words(text)
    if not w or len(w) > MAX_WORDS or re.search(r"\d", text):
        return False
    kinds = _kinds(w, _CLOSE_PHRASES)
    return bool(kinds) and "close" in kinds


def closes_timer_view(text: str) -> bool:
    """A close phrase that names the timer view: "close the timer", "hide the timers". With a timer running on a
    device with a screen it closes the view, even if the screen didn't say the view is up (#89, the bench run of
    Dec 28: a screen that told the server the idle timer view was down let the model hear "close the timer", and
    it cancelled the timer). Never "cancel the timer": that one goes to the model."""
    return closes_screen(text) and bool({"timer", "timers"} & set(_words(text)))


def ending(text: str) -> str | None:
    """'stop', 'end', or None if the words are anything else."""
    w = _words(text)
    if not w or len(w) > MAX_WORDS or re.search(r"\d", text):
        return None
    kinds = _kinds(w, _PHRASES)
    if not kinds:
        return None
    return "stop" if "stop" in kinds else "end"
