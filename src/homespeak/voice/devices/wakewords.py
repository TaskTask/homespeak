# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The wake word in what speech to text heard (#82): strip a leading wake phrase before the model sees it.

The STT audio starts a little before where the device detected the wake word (the pre-roll cut keeps 150 ms so a
request said with no pause keeps its first word), so the end of "Jarvis" can come through; and someone may say the
wake word again in a follow-up ("Hey, Jarvis." was a whole follow-up three times in the house's turn log). Only a
phrase at the very start is taken off, and only the spellings Scribe writes for it.
"""
from __future__ import annotations

import re

_LEAD = r"^\W*"
_SEP = r"[\s,.!?;:\-]*"

# By wake word id (as devices send them). Each pattern matches the phrase at the start, with what follows it.
_PHRASES: dict[str, str] = {
    # the bare tails ("vis," "arvis,") are what the STT may hear of the wake word's end through the pre-roll margin
    "hey_jarvis": r"(?:(?:hey|hi|hay|a|okay|ok)" + _SEP + r")?(?:jarvis|jervis|javis|jarvas|jarvi|arvis|vis)\b",
    "okay_nabu": r"(?:(?:okay|ok|o\.k\.)" + _SEP + r")?(?:nabu|nabo|naboo|nabou)\b",
    "alexa": r"(?:hey" + _SEP + r")?alexa\b",
    "hey_mycroft": r"(?:hey|hi|a)" + _SEP + r"(?:mycroft|my croft|microsoft)\b",
}
_COMPILED = {k: re.compile(_LEAD + v + _SEP, re.IGNORECASE) for k, v in _PHRASES.items()}


def strip_wake(text: str, words: list[str] | tuple[str, ...] | None = None) -> str:
    """`text` without a leading wake phrase of any of `words` (all known wake words if none are given), repeated
    ("Hey Jarvis, hey Jarvis, what time is it?"). The rest keeps its own words; its first letter is capitalised."""
    pats = [_COMPILED[w] for w in (words or _COMPILED) if w in _COMPILED]
    out = text or ""
    for _ in range(3):
        for p in pats:
            m = p.match(out)
            if m and m.end() > 0:
                out = out[m.end():]
                break
        else:
            break
    out = out.strip()
    if out and out != (text or "").strip():
        out = out[0].upper() + out[1:]
    return out
