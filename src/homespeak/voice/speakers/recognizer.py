# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Who is talking: the speech of an exchange against the enrolled voiceprints, and enrolling a voice.

A match is only used when it is clear: enough speech (min_seconds), a cosine score of at least `threshold` with the
person's closest print, and, with two or more people enrolled, at least `margin` above the next person. Anything
less is no match, and the tools ask, as they did before ("whose phone?").

NOT FOR SECURITY. A voice can be recorded, imitated or synthesised, and a close relative can score like the person.
Who is talking only picks whose phone, whose car, whose "my ..."; it never unlocks, opens, disarms or allows
anything. Safe mode (ha/safety.py) never reads it, and nothing that changes a lock, a garage door, an alarm or a
door may ever take it as a reason. That is a rule for every future use, not just today's tools.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np

from ..audio import pcm_to_np
from .model import Embedder, load_embedder
from .store import SpeakerStore, Voiceprint

log = logging.getLogger(__name__)

FRAME = 320                        # 20 ms at 16 kHz
NEEDED = 3                         # enrollment phrases that must be good
MIN_ENROLL_SECONDS = 1.0           # speech per enrollment phrase
CONSISTENT = 0.5                   # each enrollment phrase against the average of all of them


@dataclass
class Settings:
    """`speakers:` in voice.yaml. Recognition does nothing until someone enrolls, whatever these say."""
    enabled: bool = True
    threshold: float = 0.55        # cosine score with the closest print (CAM++: same person ~0.6-0.9, others < 0.45)
    margin: float = 0.1            # above the next person's score, with two or more enrolled
    min_seconds: float = 1.0       # speech needed to try
    voice_enrollment: bool = True  # "learn my voice" on a device


@dataclass
class Match:
    person: str | None             # who is talking, when it is clear; else None
    best: str | None = None        # the closest person, clear or not
    score: float = 0.0
    second: float = 0.0            # the next person's score
    seconds: float = 0.0           # speech used
    ms: float = 0.0
    reason: str = ""               # match, low_score, close_call, too_short

    def log(self) -> dict[str, Any]:
        """For the turn log: name and score, never audio."""
        d: dict[str, Any] = {"person": self.person, "score": round(self.score, 3), "reason": self.reason,
                             "seconds": round(self.seconds, 1), "ms": round(self.ms, 1)}
        if self.best and self.best != self.person:
            d["best"] = self.best
        if self.second:
            d["second"] = round(self.second, 3)
        return d


PAD_FRAMES = 10                    # kept around the speech: 200 ms, so word edges (soft consonants, breaths) stay in


def speech_frames(pcm: bytes) -> tuple[np.ndarray, float]:
    """The speech of a clip for its voiceprint, and how many seconds of speech it holds.

    Frames count as speech when their energy is above the quietest frames and within 35 dB of the loudest (all of
    them when the level hardly changes). The silence before and after the words only blurs a voiceprint, so it is
    cut, but PAD_FRAMES of padding stay around each stretch of speech: cut tighter (one frame, as until Dec 18
    2026) it clipped the edges of words, and the owner's own web turns scored 0.04 to 0.08 lower than the whole clip
    (0.51 to 0.61 against 0.56 to 0.64), under the 0.55 threshold. The seconds are the speech with one frame of
    padding, as they always were, so `min_seconds` means what it did."""
    x = pcm_to_np(pcm)
    n = len(x) // FRAME
    if n == 0:
        return np.zeros(0, dtype=np.float32), 0.0
    fr = x[: n * FRAME].reshape(n, FRAME)
    db = 10 * np.log10(np.mean(fr * fr, axis=1) + 1e-10)
    floor, top = float(np.percentile(db, 10)), float(db.max())
    speech = db > max(min(floor + 6.0, top - 6.0), top - 35.0, -55.0)
    near = _grow(speech, 1)
    keep = _grow(speech, PAD_FRAMES)
    return fr[keep].reshape(-1), float(near.sum()) * FRAME / 16000


def _grow(mask: np.ndarray, k: int) -> np.ndarray:
    """`mask` widened by k frames on each side (not wrapping around the ends)."""
    out = mask.copy()
    for i in range(1, k + 1):
        out[i:] |= mask[:-i]
        out[:-i] |= mask[i:]
    return out


def speech_only(pcm: bytes) -> np.ndarray:
    """The frames that hold speech, with padding (speech_frames)."""
    return speech_frames(pcm)[0]


def _unit(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


@dataclass
class EnrollResult:
    ok: bool
    reason: str = ""               # ok, too_few, inconsistent, sounds_like, not_the_same, off
    other: str = ""                # sounds_like: who it sounds like
    samples: int = 0
    seconds: float = 0.0


class Speakers:
    """Recognition and enrollment, shared by the hub, the web chat and the control API."""

    def __init__(self, store: SpeakerStore, settings: Callable[[], Settings] = Settings,
                 embedder: Callable[[], Embedder | None] = load_embedder):
        self.store = store
        self.settings = settings
        self._load = embedder
        self._embedder: Embedder | None = None
        self._tried = False
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ state
    @property
    def active(self) -> bool:
        """Someone is enrolled and recognition is on: only then does a turn try to say who is talking."""
        return bool(self.settings().enabled and self.store.people)

    def embedder(self) -> Embedder | None:
        with self._lock:
            if not self._tried:
                self._tried = True
                self._embedder = self._load()
            return self._embedder

    @property
    def available(self) -> bool:
        return self.embedder() is not None

    def warm(self) -> None:
        """Load the model in the background when someone is enrolled, so the first turn doesn't wait for it."""
        if self.active:
            threading.Thread(target=self.embedder, daemon=True).start()

    # ------------------------------------------------------------------ recognition
    def embed(self, pcm: bytes) -> tuple[np.ndarray | None, float]:
        speech, seconds = speech_frames(pcm)
        emb = self.embedder()
        if emb is None or seconds < 0.3:
            return None, seconds
        return emb.embed(speech), seconds

    def scores(self, v: np.ndarray, model: str) -> list[tuple[str, float]]:
        out = [(k, max(float(v @ p) for p in prints)) for k, prints in self.store.enrolled(model).items()]
        return sorted(out, key=lambda kv: -kv[1])

    def identify_sync(self, pcm: bytes) -> Match | None:
        if not self.active:
            return None
        t0 = time.perf_counter()
        st = self.settings()
        emb = self.embedder()
        if emb is None:
            return None
        v, seconds = self.embed(pcm)
        ms = (time.perf_counter() - t0) * 1000
        if v is None or seconds < st.min_seconds:
            return Match(None, seconds=seconds, ms=ms, reason="too_short")
        ranked = self.scores(v, emb.model_id)
        if not ranked:
            return None
        best, score = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else 0.0
        m = Match(None, best, score, second, seconds, ms)
        if score < st.threshold:
            m.reason = "low_score"
        elif len(ranked) > 1 and score - second < st.margin:
            m.reason = "close_call"
        else:
            m.person, m.reason = best, "match"
        return m

    async def identify(self, pcm: bytes) -> Match | None:
        if not self.active:
            return None
        try:
            return await asyncio.to_thread(self.identify_sync, pcm)
        except Exception as e:  # noqa: BLE001 - never fails a turn
            log.warning("speakers: identify failed: %s", e)
            return None

    # ------------------------------------------------------------------ enrollment
    def enroll_sync(self, person: str, clips: list[bytes], via: str, replace: bool) -> EnrollResult:
        """Make a voiceprint from the clips and keep it, after the checks: enough good phrases, all the same voice,
        not someone else who is enrolled, and (unless `replace`: the web page) the person's own voice if they are
        enrolled already, so "learn my voice" on a nightstand can't take over someone's voiceprint."""
        emb = self.embedder()
        if emb is None:
            return EnrollResult(False, "off")
        st = self.settings()
        vecs, secs = [], 0.0
        for c in clips:
            v, s = self.embed(c)
            if v is not None and s >= MIN_ENROLL_SECONDS:
                vecs.append(v)
                secs += s
        if len(vecs) < NEEDED:
            return EnrollResult(False, "too_few", samples=len(vecs), seconds=secs)
        centre = _unit(np.mean(vecs, axis=0))
        if min(float(v @ centre) for v in vecs) < CONSISTENT:
            return EnrollResult(False, "inconsistent", samples=len(vecs), seconds=secs)
        for other, score in self.scores(centre, emb.model_id):
            if other != person and score >= st.threshold:
                return EnrollResult(False, "sounds_like", other=other, samples=len(vecs), seconds=secs)
        own = self.store.enrolled(emb.model_id).get(person)
        if own and not replace and max(float(centre @ p) for p in own) < st.threshold:
            return EnrollResult(False, "not_the_same", samples=len(vecs), seconds=secs)
        self.store.add(person, Voiceprint([round(float(x), 6) for x in centre], via, time.time(), len(vecs),
                                          round(secs, 2), emb.model_id))
        log.info("speakers: enrolled %s (%s, %d phrases, %.1f s)", person, via, len(vecs), secs)
        return EnrollResult(True, "ok", samples=len(vecs), seconds=secs)

    async def enroll(self, person: str, clips: list[bytes], via: str, replace: bool) -> EnrollResult:
        return await asyncio.to_thread(self.enroll_sync, person, clips, via, replace)

    def delete(self, person: str) -> bool:
        ok = self.store.delete(person)
        if ok:
            log.info("speakers: deleted %s's voiceprints", person)
        return ok


async def speaker_of(device: Any, wait_s: float = 2.0) -> str | None:
    """Who is talking in this exchange (a person key), once recognition has finished, or None. The tools that
    mean "my ..." call this; it waits a moment for recognition still running, and never raises.

    It is also the person present for D44's gate (their own mail and calendars): on the web page that is the
    signed-in person, in that browser's turns only, unless the voice clearly matched someone else (identity.py)."""
    signed_in = getattr(device, "signed_in", None)
    if signed_in:
        from .identity import web_identity
        return web_identity(signed_in, await _match_of(device, wait_s))[0]
    if getattr(device, "speaker", None):
        return device.speaker
    m = await _match_of(device, wait_s)
    return m.person if m is not None else None


async def _match_of(device: Any, wait_s: float) -> Match | None:
    task = getattr(device, "speaker_task", None)
    if task is None:
        return None
    try:
        return await asyncio.wait_for(asyncio.shield(task), wait_s)
    except Exception:  # noqa: BLE001 - too slow or failed: nobody, so the tool asks
        return None


@dataclass
class Enrollment:
    """A voice enrollment under way on a device ("learn my voice"): the phrases said so far, kept in memory only."""
    person: str = ""               # empty while asking their name
    say: str = ""
    clips: list[bytes] = field(default_factory=list)
    phrase: int = 0
    misses: int = 0
    started: float = field(default_factory=time.monotonic)
