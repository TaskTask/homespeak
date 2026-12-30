# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Speech to text on our own machine (#34): NVIDIA's Parakeet TDT 0.6B v3 (int8, CC-BY-4.0) through sherpa-onnx.

Only a fallback: Scribe stays the speech to text, and a turn comes here when Scribe fails, times out or can't be
reached (speech/fallback.py). The audio never leaves the server.

Chosen on Dec 30 2026 against the other local models sherpa-onnx and whisper.cpp run, on synthetic clips with known
words (Piper voices, clean, over the ocean sound at 0 dB, and played across a room): 8.3 % word error rate in all
(13.1 % over the ocean sound, 5.5 % far-field), against Scribe's 5-6 %; its 1.58-bit "redux" build halves the RAM
but heard far-field speech three times worse (16.6 %).

The cost, measured on a 4-core Skylake with 2 threads: loading takes about 1.2 s and 620 MB resident; a decode of
3 s of audio takes 0.2 s, of 8 s 0.4 s, of 15 s 0.8 s, and while it runs the RAM goes up by 100-300 MB more (930 MB
in all at 15 s). So it is loaded on the first turn that needs it, not at start, and then stays: onnxruntime does
not reliably give the memory back on unload (a second load-and-unload kept 609 MB of it).

The model is not in the repo: the image downloads it at build time (`homespeak stt fetch-model`), the archive and
each file kept checked against their pinned SHA-256. Without it or sherpa-onnx there is no fallback.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import tarfile
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, AsyncIterator, Protocol

import numpy as np

from ..audio import EnergyVAD
from ...paths import APP_DIR
from .base import OnPartial, Transcript, Word

log = logging.getLogger(__name__)

ENGINE = "local/parakeet-tdt-0.6b-v3"
ARCHIVE = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8"
URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{ARCHIVE}.tar.bz2"
ARCHIVE_SHA256 = "45894326b0394a80b928be7f80dad937e94275acd0ebbd8de356c95f4d539f9d"
FILES = {
    "encoder.int8.onnx": "d3b34b1c10a55f1346d8d7d9ab20e162ecda65dc128c3eb46cc80580d5e126ec",
    "encoder.int8.weights": "20ae5418d9d0a91e0ebe711d1c308dc01b63995aa7e46da42ab2b4e53106e98f",   # 611 MB
    "decoder.int8.onnx": "0222a86147299d4dee90edf95b6d13827edb42ad8b7c9cf0b2582f030937c0b5",
    "joiner.int8.onnx": "cbd02f3696e9944970111fb439d9c3fd365a80374565f13f2b9c7007d253fc98",
    "tokens.txt": "d58544679ea4bc6ac563d1f545eb7d474bd6cfa467f0a6e2c1dc1c7d37e3c35d",
}
RATE = 16000
BYTES_PER_S = RATE * 2
THREADS = 2              # the container's CPU limit is 2; one thread takes twice as long (0.8 s for 8 s of audio)
PARTIAL_S = 1.0          # a partial transcript about this often while speech is heard (the hub's no-words cap)
QUIET_S = 0.6            # the end of speech: this long without speech once some was heard (Scribe: silence_s)
SAME_TEXT_S = 1.5        # or the words unchanged this long while the energy VAD still calls it speech (a noisy room)


def default_dir() -> Path:
    return APP_DIR / "models" / "stt"


def model_dir() -> Path:
    env = os.environ.get("HOMESPEAK_STT_FALLBACK_MODEL")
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
    """Download the archive once (488 MB), check it, and keep only the five files the recognizer needs (each
    checked): 671 MB."""
    d = directory or default_dir()
    if installed(d) and all(_sha256(d / n) == h for n, h in FILES.items()):
        return d
    d.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        arc = Path(tmp) / "stt.tar.bz2"
        log.info("downloading the fallback speech to text model %s", ARCHIVE)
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
                os.chmod(out, 0o644)        # the archive keeps the weights 0600; the app runs as its own user
                out.replace(d / name)
    return d


def available() -> tuple[bool, str]:
    if not installed():
        return False, "the fallback speech to text model isn't installed (`homespeak stt fetch-model`)"
    try:
        import sherpa_onnx  # noqa: F401
    except ImportError:
        return False, "sherpa-onnx isn't installed (pip install '.[speakers]')"
    return True, ""


class Engine(Protocol):
    """What LocalSTT runs: a blocking decode of the whole of some audio (it runs in a worker thread)."""
    name: str

    @property
    def loaded(self) -> bool: ...

    def load(self) -> None: ...

    def decode(self, pcm: bytes) -> Transcript: ...


class Parakeet:
    """The recognizer, loaded on first use and kept. One decode at a time (a lock): that bounds the RAM a decode
    takes on top of the model, and two at once would only share the same two cores."""

    name = ENGINE

    def __init__(self, directory: Path | None = None, threads: int = THREADS):
        self.dir = directory or model_dir()
        self.threads = threads
        self._r: Any = None
        self._load_lock = threading.Lock()
        self._lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        return self._r is not None

    def load(self) -> None:
        with self._load_lock:
            if self._r is not None:
                return
            import sherpa_onnx
            t0 = time.monotonic()
            d = self.dir
            self._r = sherpa_onnx.OfflineRecognizer.from_transducer(
                encoder=str(d / "encoder.int8.onnx"), decoder=str(d / "decoder.int8.onnx"),
                joiner=str(d / "joiner.int8.onnx"), tokens=str(d / "tokens.txt"), num_threads=self.threads,
                model_type="nemo_transducer", decoding_method="greedy_search")
            log.info("loaded the fallback speech to text model (%s) in %.1f s", ENGINE, time.monotonic() - t0)

    def decode(self, pcm: bytes) -> Transcript:
        self.load()
        x = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
        with self._lock:
            s = self._r.create_stream()
            s.accept_waveform(RATE, x)
            self._r.decode_stream(s)
            res = s.result
        return transcript_of(res.text, list(res.tokens), list(res.timestamps),
                             list(getattr(res, "durations", None) or []),
                             list(getattr(res, "ys_log_probs", None) or []))


def transcript_of(text: str, toks: list[str], stamps: list[float], durations: list[float],
                  logprobs: list[float]) -> Transcript:
    """The recognizer's result as a Transcript: its words (BPE pieces joined at each leading space, a word's
    logprob the sum of its pieces') and where the last one ended in the audio."""
    words: list[Word] = []
    for i, t in enumerate(toks):
        lp = logprobs[i] if i < len(logprobs) else None
        if t.startswith(" ") or not words:
            words.append(Word(t.strip(), lp))
        else:
            words[-1].text += t
            if lp is not None and words[-1].logprob is not None:
                words[-1].logprob += lp
    words = [w for w in words if w.text]
    end = None
    if stamps:
        end = float(stamps[-1]) + (float(durations[-1]) if len(durations) == len(stamps) else 0.2)
    return Transcript(text=(text or "").strip(), words_end_s=end if words else None, words=words)


async def _settle(task: asyncio.Future) -> Transcript | None:
    """A partial decode's result, None if it failed (the final decode says what is wrong)."""
    try:
        return await task
    except asyncio.CancelledError:
        me = asyncio.current_task()
        if me is not None and me.cancelling():
            raise                       # this turn is cancelled (awaiting the decode cancels it too: agy on #231)
        return None
    except Exception:  # noqa: BLE001
        log.debug("a partial decode failed", exc_info=True)
        return None


_shared: Parakeet | None = None
_shared_lock = threading.Lock()


def shared() -> Parakeet:
    """The one recognizer of the process: every agent's brain has its own STT, and the model is 620 MB."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = Parakeet()
        return _shared


class LocalSTT:
    """The local engine as an STT: it decodes the growing audio about every PARTIAL_S while speech is heard (the
    partials the hub's no-words cap and the screen wait for), and ends the utterance by its own energy VAD (QUIET_S
    without speech), by the words staying the same for SAME_TEXT_S (a room the VAD calls speech throughout), or
    when the audio ends; then it decodes all of it once more for the final words."""

    partials = True
    word_timings = True

    def __init__(self, engine: Engine | None = None, quiet_s: float = QUIET_S, partial_s: float = PARTIAL_S,
                 same_text_s: float = SAME_TEXT_S):
        self.engine = engine or shared()
        self.name = self.engine.name
        self.quiet_s = quiet_s
        self.partial_s = partial_s
        self.same_text_s = same_text_s

    async def warm(self) -> None:
        """Load the model in a worker thread (about 1.2 s), if it isn't yet."""
        if not self.engine.loaded:
            await asyncio.get_running_loop().run_in_executor(None, self.engine.load)

    async def _decode(self, pcm: bytes) -> Transcript:
        return await asyncio.get_running_loop().run_in_executor(None, self.engine.decode, pcm)

    async def transcribe(self, audio: AsyncIterator[bytes], on_partial: OnPartial, timings: bool = False,
                         **_: Any) -> Transcript:
        vad = EnergyVAD()
        pcm = bytearray()
        heard = False
        last_speech: float | None = None       # monotonic time of the last frame heard as speech
        quiet = 0.0                            # seconds of audio without speech since the last speech
        decoded_at = 0                         # bytes of audio the last partial decode had
        shown = ""                             # the last partial's text
        same_since = 0                         # bytes of audio when the partial text last changed
        pending: asyncio.Task | None = None    # a partial decode running in the worker thread
        quiet_b, part_b, same_b = (int(s * BYTES_PER_S) for s in (self.quiet_s, self.partial_s,
                                                                   self.same_text_s))
        final: Transcript | None = None      # the words, once a quiet spell after speech ended them
        try:
            async for frame in audio:
                pcm += frame
                if vad(frame):
                    heard, quiet, last_speech = True, 0.0, time.monotonic()
                elif heard:
                    quiet += len(frame) / BYTES_PER_S
                    if quiet * BYTES_PER_S >= quiet_b:
                        # quiet after speech: the end, if it was words. A click, a breath or the wake word's end
                        # with nothing in it is not: listen on for the request, as Scribe does past an empty
                        # commit (agy on #231); the hub's quiet and no-words caps still end the audio
                        if pending is not None:
                            await _settle(pending)
                            pending = None
                        tr = await self._decode(bytes(pcm))
                        if tr.text.strip():
                            final = tr
                            break
                        heard, quiet, decoded_at, last_speech = False, 0.0, len(pcm), None
                        continue
                if pending is not None and pending.done():
                    tr = await _settle(pending)
                    pending = None
                    if tr is not None and tr.text and tr.text != shown:
                        shown, same_since = tr.text, decoded_at
                        await on_partial(tr.text)
                    elif tr is not None and tr.text and decoded_at - same_since >= same_b:
                        break                  # the words haven't changed for a while: the VAD hears noise
                if heard and pending is None and len(pcm) - decoded_at >= part_b:
                    decoded_at = len(pcm)
                    pending = asyncio.ensure_future(self._decode(bytes(pcm)))
        finally:
            if pending is not None:
                await _settle(pending)         # its worker thread runs on: wait for it, not two decodes at once
        if final is not None:
            tr = final
        elif last_speech is None:
            return Transcript("", None)
        else:
            tr = await self._decode(bytes(pcm))
        tr.end_of_speech = last_speech
        return tr
