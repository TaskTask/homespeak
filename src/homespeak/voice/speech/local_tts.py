# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Text to speech on our own machine (D154): Supertone's Supertonic 3 (int8, OpenRAIL-M) through sherpa-onnx.

Only a fallback: ElevenLabs stays the voice, and a line comes here when ElevenLabs fails before any audio, doesn't
start within its deadline, or is being skipped after a failure (speech/tts_fallback.py). The text and the audio
never leave the server.

Chosen on Jan 1 2027 (docs/plans/2027-01-01-local-tts-fallback.md) against the engines sherpa-onnx 2 and piper-tts
run, on eight typical replies heard back by Parakeet: voice 8 had 1.2 % word error rate, and Supertonic reads
numbers and times itself, where sherpa-onnx 2 no longer phonemizes text for Piper, Kitten or Kokoro (it dropped
espeak-ng, a GPL library) and Kokoro's lexicon alone drops every number.

The cost, measured on a Skylake VM with 2 threads: loading takes about 0.45 s and 190 MB resident (about 260 MB at
its peak while speaking), and a sentence takes 0.4-0.6 s (a tenth of the time it plays for). It is loaded when a
line first needs it, and then stays. It speaks at 44.1 kHz; the devices play 16 kHz, so its audio is resampled
here with a windowed-sinc low-pass (audio.resample's linear interpolation would fold everything above 8 kHz back
into the band).

The model is not in the repo: the image downloads it at build time (`homespeak tts fetch-model`), the archive and
each file kept checked against their pinned SHA-256, and ships its licence (licenses/Supertonic-3-OpenRAIL-M.txt,
NOTICE). Without it or sherpa-onnx there is no fallback.
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import math
import os
import re
import tarfile
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, AsyncIterator, Protocol

import numpy as np

from ...paths import APP_DIR

log = logging.getLogger(__name__)

ENGINE = "local/supertonic-3"
ARCHIVE = "sherpa-onnx-supertonic-3-tts-int8-2026-05-11"
URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/{ARCHIVE}.tar.bz2"
ARCHIVE_SHA256 = "82fa96f91c4ef8abaae3a14a3f4153facf88bed821d1f7331cec2700f432c427"
FILES = {
    "duration_predictor.int8.onnx": "c3eb91414d5ff8a7a239b7fe9e34e7e2bf8a8140d8375ffb14718b1c639325db",
    "text_encoder.int8.onnx": "c7befd5ea8c3119769e8a6c1486c4edc6a3bc8365c67621c881bbb774b9902ff",
    "vector_estimator.int8.onnx": "20cd86fa5c6effedfda0e7cffe5b0569ca401c440a0c3a1d72bf39286c0db3fd",    # 78 MB
    "vocoder.int8.onnx": "e923d60f53f95eb1ce235f1dc33ec56d9c057823c96fa6f8acf98f32b0da6152",
    "tts.json": "42078d3aef1cd43ab43021f3c54f47d2d75ceb4e75f627f118890128b06a0d09",
    "unicode_indexer.bin": "8402ca48e5189a8950138580b0fff64db6f072f24ac07cd54ba8b2fbb9883b30",
    "voice.bin": "67d5209b0ee8ce6c74105ffbe12fe6a7628aea3b4ba2fcb308a4a67938a93ce8",
}
VOICE = 8                # the owner's choice of its ten voices (Jan 1 2027, by ear; also the clearest to Parakeet)
THREADS = 2              # the container's CPU limit is 2
RATE = 16000             # what every voice gives the hub (speech/base.TTS)
CHUNK = 3200             # 100 ms of 16 kHz PCM16 per chunk yielded
LEVEL = 0.12             # the loudness it is held near (fish.Leveler): Supertonic speaks at about 0.08 RMS


def default_dir() -> Path:
    return APP_DIR / "models" / "tts"


def model_dir() -> Path:
    env = os.environ.get("HOMESPEAK_TTS_FALLBACK_MODEL")
    return Path(env) if env else default_dir()


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def installed(d: Path | None = None) -> bool:
    d = d or model_dir()
    return all((d / n).exists() for n in FILES)


def fetch_model(directory: Path | None = None) -> Path:
    """Download the archive once (129 MB), check it, and keep only the seven files the engine needs (each checked):
    141 MB."""
    d = directory or default_dir()
    if installed(d) and all(_sha256(d / n) == h for n, h in FILES.items()):
        return d
    d.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        arc = Path(tmp) / "tts.tar.bz2"
        log.info("downloading the fallback text to speech model %s", ARCHIVE)
        with urllib.request.urlopen(URL, timeout=600) as r, open(arc, "wb") as f:     # noqa: S310 (fixed URL)
            for b in iter(lambda: r.read(1 << 20), b""):
                f.write(b)
        got = _sha256(arc)
        if got != ARCHIVE_SHA256:
            raise RuntimeError(f"{ARCHIVE}: downloaded file has sha256 {got}, expected {ARCHIVE_SHA256}")
        with tarfile.open(arc, "r:bz2") as t:
            for name, want in FILES.items():
                member = t.getmember(f"{ARCHIVE}/{name}")      # only these names: nothing else is written
                if not member.isfile():
                    raise RuntimeError(f"{ARCHIVE}: {name} is not a file")
                src = t.extractfile(member)
                out = d / (name + ".part")
                with open(out, "wb") as f:
                    for b in iter(lambda: src.read(1 << 20), b""):
                        f.write(b)
                if _sha256(out) != want:
                    out.unlink(missing_ok=True)
                    raise RuntimeError(f"{ARCHIVE}: {name} doesn't match its pinned sha256")
                os.chmod(out, 0o644)
                out.replace(d / name)
    return d


def available() -> tuple[bool, str]:
    if not installed():
        return False, "the fallback text to speech model isn't installed (`homespeak tts fetch-model`)"
    try:
        import sherpa_onnx
    except ImportError:
        return False, "sherpa-onnx isn't installed (pip install '.[speakers]')"
    if not hasattr(sherpa_onnx, "OfflineTtsSupertonicModelConfig"):
        return False, f"sherpa-onnx {getattr(sherpa_onnx, '__version__', '?')} can't run Supertonic (2.0 or later can)"
    return True, ""


# -- resampling -----------------------------------------------------------------------------------------------------

@functools.lru_cache(maxsize=8)
def _kernels(src: int, dst: int, taps: int, cutoff: float, beta: float) -> tuple[np.ndarray, np.ndarray, int]:
    """The resampler's filter, one row per output phase: output n falls at input time n * src / dst, whose
    fractional part takes only dst / gcd values, so each row is computed once. (row index per phase, kernels,
    half width)."""
    g = math.gcd(src, dst)
    up, down = dst // g, src // g
    fc = cutoff * min(src, dst) / 2 / src             # the cutoff in cycles per input sample
    half = int(np.ceil(taps / 2 * max(1.0, src / dst)))   # downsampling: the kernel widens with the ratio
    k = np.arange(-half + 1, half + 1)
    frac = (np.arange(up) * down % up) / up           # the fractional input time of each phase
    d = frac[:, None] - k[None, :]                    # each tap's distance from the output's time
    w = np.i0(beta * np.sqrt(np.clip(1 - (d / (half + 1)) ** 2, 0, 1))) / np.i0(beta)
    return k, (2 * fc * np.sinc(2 * fc * d) * w).astype(np.float32), half


def resample(x: np.ndarray, src: int, dst: int, taps: int = 64, cutoff: float = 0.9, beta: float = 8.0) -> np.ndarray:
    """float32 mono audio from `src` Hz to `dst` Hz, band-limited: each output sample is a Kaiser-windowed sinc over
    the input samples around its time, with the low-pass at `cutoff` of the lower Nyquist (7.2 kHz for 16 kHz), so
    downsampling 44.1 kHz to 16 kHz keeps a 10 kHz tone more than 50 dB down (audio.resample's linear interpolation
    folds it back into the band). Numpy only: scipy isn't in the image."""
    x = np.asarray(x, dtype=np.float32)
    if src == dst or not len(x):
        return x
    k, h, half = _kernels(src, dst, taps, cutoff, beta)
    g = math.gcd(src, dst)
    up, down = dst // g, src // g
    n_out = int(round(len(x) * dst / src))
    pad = np.concatenate([np.zeros(half, np.float32), x, np.zeros(half + 1, np.float32)])
    out = np.empty(n_out, dtype=np.float32)
    block = 8192
    for s in range(0, n_out, block):
        n = np.arange(s, min(s + block, n_out))
        i0 = n * down // up                           # the input sample at or before each output's time
        idx = i0[:, None] + k[None, :] + half
        out[s:s + len(n)] = np.einsum("ij,ij->i", pad[idx], h[n % up])
    return out


# -- the engine -----------------------------------------------------------------------------------------------------

class Engine(Protocol):
    """What LocalTTS runs: a blocking synthesis (it runs in a worker thread) that hands over each piece of audio as
    it is made."""
    name: str

    @property
    def loaded(self) -> bool: ...

    def load(self) -> None: ...

    def speak(self, text: str, on_audio, stop: threading.Event | None = None) -> None: ...


class Supertonic:
    """The synthesizer, loaded on first use and kept. One synthesis at a time (a lock): two at once would only share
    the same two cores."""

    name = ENGINE

    def __init__(self, directory: Path | None = None, voice: int = VOICE, threads: int = THREADS,
                 speed: float = 1.0):
        self.dir = directory or model_dir()
        self.voice, self.threads, self.speed = voice, threads, speed
        self._tts: Any = None
        self._load_lock = threading.Lock()
        self._lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        return self._tts is not None

    def load(self) -> None:
        with self._load_lock:
            if self._tts is not None:
                return
            import sherpa_onnx as so
            t0 = time.monotonic()
            d = self.dir
            m = so.OfflineTtsModelConfig(num_threads=self.threads, provider="cpu")
            m.supertonic = so.OfflineTtsSupertonicModelConfig(
                duration_predictor=str(d / "duration_predictor.int8.onnx"),
                text_encoder=str(d / "text_encoder.int8.onnx"),
                vector_estimator=str(d / "vector_estimator.int8.onnx"), vocoder=str(d / "vocoder.int8.onnx"),
                tts_json=str(d / "tts.json"), unicode_indexer=str(d / "unicode_indexer.bin"),
                voice_style=str(d / "voice.bin"))
            self._tts = so.OfflineTts(so.OfflineTtsConfig(model=m))
            log.info("loaded the fallback text to speech model (%s, voice %d) in %.1f s", ENGINE, self.voice,
                     time.monotonic() - t0)

    def speak(self, text: str, on_audio, stop: threading.Event | None = None) -> None:
        """Synthesize `text` a sentence at a time (the model makes a whole line before it gives any of it), handing
        each sentence's audio to `on_audio(float32 samples, sample_rate)` as it is made, so the first plays while
        the next is made. `stop` set (the line was cancelled: a "stop", a barge-in): no more sentences are made, so
        the lock frees after the one under way, not after the whole line (agy on #239)."""
        self.load()
        with self._lock:
            for s in sentences(text):
                if stop is not None and stop.is_set():
                    return
                a = self._tts.generate(s, sid=self.voice, speed=self.speed)
                if len(a.samples):
                    on_audio(np.asarray(a.samples, dtype=np.float32), a.sample_rate)


_SENTENCE_END = re.compile(r'(?<=[.!?…])\s+|(?<=[.!?…]["\')\]])\s+')


def sentences(text: str) -> list[str]:
    """A line in its sentences: split after ". ", "! ", "? " (a closing quote or bracket kept with its sentence).
    "3.30" or "Dr.Smith" isn't split (no space after the stop); a very short piece ("Okay.") joins the next, so
    each request is worth its start-up (and a short last one joins the one before)."""
    out: list[str] = []
    for part in _SENTENCE_END.split(text.strip()):
        part = part.strip()
        if not part:
            continue
        if out and (len(out[-1]) < 12 or len(part) < 12):
            out[-1] = f"{out[-1]} {part}"
        else:
            out.append(part)
    return out


_shared: Supertonic | None = None
_shared_lock = threading.Lock()


def shared() -> Supertonic:
    """The one synthesizer of the process: every agent's voice falls back to it."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = Supertonic()
        return _shared


class LocalTTS:
    """The local engine as a TTS: 16 kHz PCM16 in CHUNK-sized pieces, each piece of the model's audio resampled and
    held near LEVEL as it comes, so a reply's first sentence plays while the next is made. Audio tags (D96) are
    taken out: only ElevenLabs performs them."""

    def __init__(self, engine: Engine | None = None, level: float = LEVEL):
        self.engine = engine or shared()
        self.name = self.engine.name
        self.level = level

    async def warm(self) -> None:
        if not self.engine.loaded:
            await asyncio.get_running_loop().run_in_executor(None, self.engine.load)

    async def synthesize(self, text: str, **_: Any) -> AsyncIterator[bytes]:
        from ..brains.base import strip_tags
        from .fish import Leveler
        text = strip_tags(text).strip()
        if not text:
            return
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue()
        done = object()

        stop = threading.Event()

        def post(item: Any) -> None:
            if stop.is_set():
                return                          # no one reads any more
            try:
                loop.call_soon_threadsafe(q.put_nowait, item)
            except RuntimeError:                # the event loop has closed under a cancelled line
                stop.set()

        def on_audio(samples: np.ndarray, sr: int) -> None:
            # resampled here, in the worker thread, not on the event loop that paces every device's audio
            post((samples, resample(samples, sr, RATE)))

        def run() -> None:
            try:
                self.engine.speak(text, on_audio, stop)
            except BaseException as e:  # noqa: BLE001 - handed to the reader below
                post(e)
            else:
                post(done)

        job = loop.run_in_executor(None, run)
        lev = Leveler(self.level) if self.level else None
        carry = b""
        try:
            while True:
                item = await q.get()
                if item is done:
                    break
                if isinstance(item, BaseException):
                    raise item
                _, y = item
                pcm = carry + (np.clip(y, -1.0, 1.0) * 32767).astype("<i2").tobytes()
                cut = len(pcm) - len(pcm) % CHUNK
                carry = pcm[cut:]
                for i in range(0, cut, CHUNK):
                    c = pcm[i:i + CHUNK]
                    yield lev.process(c) if lev else c
            if carry:
                yield lev.process(carry) if lev else carry
        finally:
            stop.set()                          # cancelled mid-line: the thread stops after the sentence under way
            if not job.done():
                job.add_done_callback(lambda f: f.cancelled() or f.exception())
