# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The words that file a bug (#160): "report a bug", "file a bug", "that was wrong, report it", with or without
what went wrong ("report a bug: it played the wrong sound", "file a bug that the timer never rang").

The hub matches them before the model is asked (like "learn my voice", speakers/commands.py), so the model's tools
and prompt are unchanged and a bug can be filed even when the model is what's broken. The whole utterance must be
the command (after a little filler), so "what's the bug spray brand" or "report the weather" still go to the model.

Those words only draft the issue (D145): nothing goes to GitHub until the next thing said on that device answers
the draft, "yes" or "file it" (draft_answer() "file") or "no" or "never mind" ("drop"). Anything else drops it.
"""
from __future__ import annotations

import re

# Each filler word once per repeat and the repeats capped, so a long run of them can't backtrack (no "hey jarvis":
# "hey" then "jarvis" already says it).
_FILL = (r"(?:(?:hey|ok|okay|so|um+|uh|please|jarvis|now|can you|could you|would you|will you|"
         r"i want you to|i'd like to|i would like to|i want to|let's|go ahead and|ugh|no|nope|oh|well)[\s,.!-]+){0,6}")
_COMPLAINT = (r"(?:that's wrong|that was wrong|that is wrong|that's not right|that wasn't right|that's broken|"
              r"wrong|not right|you got that wrong|you got it wrong)[\s,.!-]+" + _FILL)
_VERB = r"(?:report|file|log|open|submit|raise|create|send)"
# the word "bug" itself: "create an issue for the dentist appointment" or "raise a problem with the landlord" are
# someone's own business, not a bug in Homespeak
_THING = r"(?:a |an |the |this |that |new |another ){0,2}(?:bug report|bug)"
_AS_BUG = r" as (?:a bug|an issue|a problem)"
# "report it" files a bug only after a complaint ("that was wrong, report it") or with "as a bug"; a description
# after it only past punctuation ("report it, it turned on the wrong light"). "log that I took my pills" is the model's.
_IT = r"report (?:it|that|this)"
_TAIL = r"(?:\s*(?:[:,.;-]+\s*|\s+)(?:about |that |saying |because |where |when )?(?P<desc>\S.*?))?"
_PTAIL = r"(?:\s*[:,.;-]+\s*(?P<pdesc>\S.*?))?"
_PLEASE = r"(?: please| for me)?"
_CMD = re.compile(r"^" + _FILL + r"(?:" + _COMPLAINT + r")?(?:" + _VERB + r" " + _THING + r"|bug report)"
                  + _PLEASE + _TAIL + r"(?:[\s,]+please)?$")
_CMD_IT = re.compile(r"^" + _FILL + r"(?:" + _COMPLAINT + _IT + r"(?:" + _AS_BUG + r")?|" + _IT + _AS_BUG + r")"
                     + _PLEASE + _PTAIL + r"(?:[\s,]+please)?$")
# a description that says where the "bug" goes or whom it is for is a request for someone else's tracker
_ELSEWHERE = re.compile(r"^(?:to|for|in|into|on|called|named)\b")

MAX_DESC = 300


def _clean(text: str) -> str:
    s = re.sub(r"[’`]", "'", (text or "").strip().lower())
    s = re.sub(r"[?!.]+$", "", s).strip()
    return re.sub(r"\s+", " ", s)


def bug_command(text: str) -> str | None:
    """What was said about the bug ("" if nothing) when the words file one, else None."""
    s = _clean(text)
    if not s or len(s) > 400:
        return None
    m = _CMD.match(s)
    if m is not None:
        desc = m.group("desc") or ""
    else:
        m = _CMD_IT.match(s)
        if m is None:
            return None
        desc = m.group("pdesc") or ""
    desc = desc.strip(" ,.;:-")
    if _ELSEWHERE.match(desc):
        return None             # "send a bug report to Sarah", "file a bug for the Henderson account": the model's
    if desc in ("please", "now", "for me", "thanks", "thank you"):
        desc = ""
    # keep the speaker's own casing where we can: find the description in the original text
    if desc:
        raw = re.sub(r"[’`]", "'", text or "")
        i = raw.lower().find(desc)
        if i >= 0:
            desc = raw[i:i + len(desc)]
    return desc[:MAX_DESC]


# The answer to "Should I file it on GitHub?" (D145): the whole utterance is made of these words, at most a few.
_YES = {"yes", "yeah", "yep", "yup", "sure", "confirm", "confirmed", "file", "send", "submit", "post", "ahead", "do"}
_NO = {"no", "nope", "nah", "don't", "dont", "not", "cancel", "never", "mind", "forget", "scrap", "drop",
       "discard", "delete", "skip", "leave"}     # never "stop": a ring's or an ending's, as ever
_ANSWER_FILL = {"it", "that", "this", "the", "a", "bug", "report", "issue", "please", "thanks", "thank", "you",
                "ok", "okay", "hey", "jarvis", "go", "now", "on", "github", "to", "for", "me", "i", "said", "just",
                "alright", "all", "right", "then", "about", "one", "and"}
MAX_ANSWER_WORDS = 8


def draft_answer(text: str) -> str | None:
    """"file" ("yes", "file it", "go ahead"), "drop" ("no", "don't file it", "never mind", "cancel"), or None when
    the words are anything else. Any "no" word wins: "no, file it" is a drop, never a post."""
    s = re.sub(r"[’`]", "'", (text or "").strip().lower())
    words = re.findall(r"[a-z']+", s)
    if not words or len(words) > MAX_ANSWER_WORDS or re.search(r"\d", s):
        return None
    if any(w not in _YES and w not in _NO and w not in _ANSWER_FILL for w in words):
        return None              # a word that isn't part of an answer: a new request
    if any(w in _NO for w in words):
        return "drop"
    if any(w in _YES for w in words) and words != ["do"]:
        return "file"
    return None
