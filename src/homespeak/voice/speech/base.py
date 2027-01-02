# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""STT and TTS adapters for the chain brain."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import AsyncIterator, Awaitable, Callable, Protocol

from . import mode

OnPartial = Callable[[str], Awaitable[None]]

# Where a heard word, or a transcript's words on average, count as unsure (item 264): Scribe's per-word logprob,
# the log of the probability it gives the word (0 is sure; -1.0 is about 37 %). A first guess until the logged
# scores show where misheard turns fall; a chain brain's stt block can set its own (unsure_word_logprob,
# unsure_mean_logprob).
UNSURE_WORD_LOGPROB = -1.0
UNSURE_MEAN_LOGPROB = -0.7


def tokens(text: str) -> list[str]:
    """The words of a transcript for matching: no audio-event tags ("(noise)"), punctuation, spacing or case."""
    return re.findall(r"[^\W_]+(?:'[^\W_]+)*", re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", text.lower()))


@dataclass
class Word:
    text: str
    logprob: float | None = None            # the STT's log probability for it, if it gives one


@dataclass
class Transcript:
    text: str
    end_of_speech: float | None = None      # monotonic time the speech ended (VAD), if known
    words_end_s: float | None = None        # where the last word ended in the audio sent (s), from the STT's own
                                            # word timings, if it gives them (Scribe realtime does)
    words: list[Word] = field(default_factory=list)     # the words of `text` with their scores, where known
    engine: str = ""                        # the STT that heard it, when a fallback could have (speech/fallback.py)
    fallback: str = ""                      # why it wasn't the primary one (Scribe's error, or skipped after one)


def mean_logprob(words: list[Word]) -> float | None:
    s = [w.logprob for w in words if w.logprob is not None]
    return sum(s) / len(s) if s else None


def _letters(text: str) -> int:
    """How many letters and digits: what a word and the text it is part of have in common, however each splits
    words ("Don" "'t" against "Don't") or writes an apostrophe."""
    return sum(len(t) for t in re.findall(r"[^\W_]+", re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", text)))


def words_of(words: list[Word], text: str) -> list[Word]:
    """The scored words that make up `text`, the end of what they transcribe (a wake word taken off its start)."""
    want = _letters(text)
    out: list[Word] = []
    n = 0
    for w in reversed(words):
        if n >= want:
            break
        k = _letters(w.text)
        if not k:
            continue
        out.append(w)
        n += k
    return out[::-1]


@dataclass
class Unsure:
    """How sure the STT was of a message: its mean logprob and the words under the word floor."""
    mean: float | None
    words: list[str]
    weak: bool                              # under either floor: the brain is told it may be misheard


def unsure(words: list[Word], word_floor: float = UNSURE_WORD_LOGPROB,
           mean_floor: float = UNSURE_MEAN_LOGPROB) -> Unsure:
    """No scores at all is not unsure: nothing is known either way."""
    m = mean_logprob(words)
    low = [w.text for w in words if w.logprob is not None and w.logprob < word_floor]
    return Unsure(mean=m, words=low, weak=bool(low) or (m is not None and m < mean_floor))


# ElevenLabs' realtime limits on a keyterms list (changelog, Nov 23 2026): 50 terms and 1,000 characters in all.
MAX_KEYTERMS = 50
MAX_KEYTERM_CHARS = 1000


def merge_keyterms(configured: list[str] | None, extra: list[str] | None) -> list[str]:
    """The first list's terms first, then the second's (voice.yaml's keyterms, then the sleep sounds' names; a
    turn's own, then the session's), each once (case-insensitive), cut to what the realtime API accepts so the
    session never fails over a long list."""
    out: list[str] = []
    seen: set[str] = set()
    chars = 0
    for k in [*(configured or []), *(extra or [])]:
        k = str(k).strip()
        if not k or k.lower() in seen:
            continue
        if len(out) >= MAX_KEYTERMS:
            break
        if chars + len(k) > MAX_KEYTERM_CHARS:
            continue
        seen.add(k.lower())
        chars += len(k)
        out.append(k)
    return out


class STT(Protocol):
    name: str

    async def transcribe(self, audio: AsyncIterator[bytes], on_partial: OnPartial) -> Transcript:
        """Consume 16 kHz PCM frames until the speaker is done; return the final text."""


class TTS(Protocol):
    name: str

    def synthesize(self, text: str) -> AsyncIterator[bytes]:
        """16 kHz mono PCM chunks for one piece of text."""


def billed_name(tts: object, language: str | None = None) -> str:
    """The model a request to `tts` goes to, as the cost's price list names it (turnlog/cost.py)."""
    billed = getattr(tts, "billed_model", None)
    return str((billed(language) if callable(billed) else getattr(tts, "name", "")) or "")


def tts_usage(tts: object, text: str, language: str | None = None, used: str | None = None,
              fallback: str | None = None) -> dict:
    """What one request to `tts` is billed on, for the turn's cost (turnlog/cost.py): the model it goes to (a line
    in another language may go to another one; `used`: the one it went to, when the voice said, e.g. a Fish voice
    that fell back, or the local voice, D154) and its characters (previous_text and next_text aren't billed).
    `fallback`: why the local voice said it (speech/tts_fallback.py), in the turn log as usage.tts[].fallback."""
    u = {"model": used or billed_name(tts, language), "chars": len(text or "")}
    local = mode.local_only()
    if local and not u["model"].startswith("local/"):
        # local speech only (D155): a paid voice refused the line (LocalOnly) or was never asked; nothing was billed
        u["model"], fallback = "local/none", fallback or f"local speech only ({local}): not said"
    if fallback:
        u["fallback"] = fallback
    return u
