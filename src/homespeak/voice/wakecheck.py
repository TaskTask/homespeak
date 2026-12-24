# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A second opinion on the device's wake word (#81, D101): sherpa-onnx's keyword spotter on the wake's pre-roll.

The device decides a wake on its own (microWakeWord, openWakeWord) and sends the 1.5 s of audio that ended in it
(the pre-roll, protocol 1.4). This runs a bigger model on that clip and the half second after it, on the server's
CPU, while the turn already streams to speech to text: it only has to answer by the end of speech, so a pass costs
no time. The half second after (#186): the device can detect the word before it ends (or its processed channel lag
the wake word's), and the spotter finds no word whose end is cut off (0.2 s cut: 2 of 11 synthetic clips found;
with the 0.5 s after: 11 of 11 up to 0.4 s cut, and still none of 42 near misses).

The model: k2-fsa's zipformer keyword spotter trained on GigaSpeech (3.3 M parameters, int8, Apache-2.0), with the
wake phrase as its keyword (open vocabulary: a custom wake word, #16, needs only its tokens here). Measured on
Dec 20 2026 on 1 s clips: about 15-20 ms of one core per check, 38 MB loaded. On synthetic voices (Piper: 3
voices and 6 LibriTTS speakers) it found "hey jarvis" in 25 of 36 clips and fired on none of 99 near misses
("hey Travis", "jar of mints", "okay, nobody"...). That is too few found to reject on, so `turns.wake_verify` is
`log` by default: the verdict goes in the turn log only, and `enforce` waits for a week of real wakes.

The model is not in the repo: the image downloads it at build time (`homespeak wake fetch-model`), each file
checked against its pinned SHA-256. Without it or sherpa-onnx the check is simply off.
"""
from __future__ import annotations

import hashlib
import logging
import os
import tarfile
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np

from ..paths import APP_DIR

log = logging.getLogger(__name__)

ENGINE = "sherpa-kws-gigaspeech-3.3m"
ARCHIVE = "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/{ARCHIVE}.tar.bz2"
ARCHIVE_SHA256 = "f170013b4716e41b62b9bfd809687c207cef798ef9bc6534d524e17af9b6561a"
FILES = {
    "tokens.txt": "fd2ded4050a55d2b1578870ba8697d02371980217806b7558bd0a5cc60f3ba53",
    "encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx":
        "1e721676515bcd42a186979733981213c66c80db680e1cc582dfedf3be76e678",
    "decoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx":
        "e40ff43297abe815e8898494c17e71bba2152d9d40fa3eb803f75d0f7533329a",
    "joiner-epoch-12-avg-2-chunk-16-left-64.int8.onnx":
        "eae9da0c7e1e6c6a3f4cc42d167899c388f6c6701b94cb96320e4f55df79624c",
}
RATE = 16000
TAIL_S = 0.3            # silence after the clip, so the streaming model reaches the end of the word
BOOST = 2.5             # keywords_score: how much a keyword path is favoured (tuned on the synthetic set above)
THRESHOLD = 0.05        # keywords_threshold

# The wake words' tokens (the model's BPE pieces, from its bpe.model with sentencepiece), by wake word id. A few
# spellings each: the spotter matches any. A bare "Jarvis" is left out: it fired on "jar of mints".
KEYWORDS: dict[str, list[str]] = {
    "hey_jarvis": ["▁HE Y ▁JA R VI S", "▁HE Y ▁JA R V IS", "▁A ▁JA R VI S"],
    "okay_nabu": ["▁OKAY ▁NA B U", "▁O K ▁NA B U"],
}


def default_dir() -> Path:
    return APP_DIR / "models" / "wake"


def model_dir() -> Path:
    env = os.environ.get("HOMESPEAK_WAKE_CHECK_MODEL")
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
    """Download the archive once, check it, and keep only the four files the spotter needs (each checked)."""
    d = directory or default_dir()
    if installed(d) and all(_sha256(d / n) == h for n, h in FILES.items()):
        return d
    d.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        arc = Path(tmp) / "kws.tar.bz2"
        log.info("downloading the wake check model %s", ARCHIVE)
        with urllib.request.urlopen(URL, timeout=120) as r, open(arc, "wb") as f:     # noqa: S310 (fixed URL)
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
                    f.write(src.read())
                if _sha256(out) != want:
                    out.unlink(missing_ok=True)
                    raise RuntimeError(f"{ARCHIVE}: {name} doesn't match its pinned sha256")
                out.replace(d / name)
    return d


class WakeCheck:
    """The spotter, loaded on first use. One check at a time (a lock: the hub calls it from a worker thread)."""

    def __init__(self, directory: Path | None = None, threads: int = 1):
        self.dir = directory or model_dir()
        self.threads = threads
        self._kws: dict[str, Any] = {}
        self._lock = threading.Lock()

    @staticmethod
    def available() -> tuple[bool, str]:
        if not installed():
            return False, "the wake check model isn't installed (`homespeak wake fetch-model`)"
        try:
            import sherpa_onnx  # noqa: F401
        except ImportError:
            return False, "sherpa-onnx isn't installed (pip install '.[speakers]')"
        return True, ""

    def _spotter(self, word: str):
        k = self._kws.get(word)
        if k is None:
            import sherpa_onnx
            # the keywords file is read once, here; the app directory is read-only in the image, so it goes in /tmp
            fd, name = tempfile.mkstemp(prefix=f"kws-{word}-", suffix=".txt")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("".join(f"{t} :{BOOST} #{THRESHOLD} @{word}\n" for t in KEYWORDS[word]))
            kw = Path(name)
            d = self.dir
            k = sherpa_onnx.KeywordSpotter(
                tokens=str(d / "tokens.txt"), encoder=str(d / "encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
                decoder=str(d / "decoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
                joiner=str(d / "joiner-epoch-12-avg-2-chunk-16-left-64.int8.onnx"), keywords_file=str(kw),
                num_threads=self.threads, provider="cpu", max_active_paths=8, keywords_score=BOOST,
                keywords_threshold=THRESHOLD)
            kw.unlink(missing_ok=True)
            self._kws[word] = k
        return k

    def warm(self) -> None:
        """Load the spotters now (about 0.4 s), so the first wake's check is as quick as the rest."""
        for w in KEYWORDS:
            try:
                with self._lock:
                    self._spotter(w)
            except Exception as e:  # noqa: BLE001 - the check is optional
                log.warning("wake check: %s didn't load: %s", w, e)

    def check(self, pcm: bytes, word: str) -> dict[str, Any]:
        """The verdict on one wake's pre-roll and what followed it (16 kHz s16le): {engine, passed, ms} (passed
        None: no keyword for this wake word, or no audio)."""
        if word not in KEYWORDS or not pcm:
            return {"engine": ENGINE, "passed": None, "reason": "no keyword" if pcm else "no audio"}
        t0 = time.monotonic()
        x = np.frombuffer(pcm, "<i2").astype(np.float32) / 32768.0
        with self._lock:
            kws = self._spotter(word)
            s = kws.create_stream()
            s.accept_waveform(RATE, np.concatenate([x, np.zeros(int(TAIL_S * RATE), np.float32)]))
            s.input_finished()
            hit = ""
            while kws.is_ready(s):
                kws.decode_stream(s)
                r = kws.get_result(s)
                if r:
                    hit = r
                    break
        return {"engine": ENGINE, "passed": bool(hit), "ms": round((time.monotonic() - t0) * 1000, 1)}


def load() -> WakeCheck | None:
    ok, why = WakeCheck.available()
    if not ok:
        log.info("wake check: off: %s", why)
        return None
    return WakeCheck()
