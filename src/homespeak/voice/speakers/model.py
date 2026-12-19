# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The speaker-embedding model: 3D-Speaker's CAM++ (trained on VoxCeleb, English), run on the CPU by sherpa-onnx.

Why this one (Dec 16 2026, nightstand-voice #14): CAM++ has 7.2 M parameters and 0.65 % EER on VoxCeleb1-O (the
3D-Speaker README), about as accurate as ECAPA-TDNN or WeSpeaker's ResNet34 at a quarter of their compute; its ONNX
export is 29.6 MB, Apache-2.0 (the model and 3D-Speaker), and sherpa-onnx (Apache-2.0) runs it with no PyTorch.
On one CPU thread it embeds a second of audio in about 10 ms and adds about 95 MB to the process; it is loaded only
once someone has enrolled. WeSpeaker's VoxCeleb models are CC BY 4.0 and bigger for the same accuracy; NeMo's
TitaNet is CC BY 4.0 and 40 to 100 MB; SpeechBrain's ECAPA-TDNN needs PyTorch.

The model is not in the repo. The image downloads it at build time (`homespeak speakers fetch-model`), checked
against the pinned SHA-256; HOMESPEAK_SPEAKER_MODEL points at another copy. Without the model or sherpa-onnx,
speaker recognition is simply off (`load_embedder()` gives None) and everything else works as before.
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import urllib.request
from pathlib import Path
from typing import Protocol

import numpy as np

from ...paths import APP_DIR

log = logging.getLogger(__name__)

MODEL_NAME = "3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"
MODEL_SHA256 = "98daf9bcf1c8abf3db374fec4c27a5eda7c58705bb3f180d057b085a72a88bb5"
MODEL_URL = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/" + MODEL_NAME)
MODEL_ID = "campplus-voxceleb-v1"          # stored with each voiceprint: prints from another model don't compare
RATE = 16000


class Embedder(Protocol):
    model_id: str

    def embed(self, samples: np.ndarray) -> np.ndarray:
        """A unit-length embedding of 16 kHz mono float32 audio."""


def default_dir() -> Path:
    return APP_DIR / "models" / "speaker"


def model_path() -> Path:
    env = os.environ.get("HOMESPEAK_SPEAKER_MODEL")
    return Path(env) if env else default_dir() / MODEL_NAME


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def fetch_model(directory: Path | None = None) -> Path:
    """Download the model once into `directory` (default: the app's models/speaker), checked against its hash."""
    d = directory or default_dir()
    p = d / MODEL_NAME
    if p.exists() and sha256(p) == MODEL_SHA256:
        return p
    d.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".part")
    log.info("downloading the speaker model %s", MODEL_NAME)
    with urllib.request.urlopen(MODEL_URL, timeout=120) as r, open(tmp, "wb") as f:     # noqa: S310 (fixed URL)
        for b in iter(lambda: r.read(1 << 20), b""):
            f.write(b)
    got = sha256(tmp)
    if got != MODEL_SHA256:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"{MODEL_NAME}: downloaded file has sha256 {got}, expected {MODEL_SHA256}")
    tmp.replace(p)
    return p


class SherpaEmbedder:
    """CAM++ through sherpa-onnx. One thread, one embedding at a time (a lock: the hub calls it from a worker
    thread)."""
    model_id = MODEL_ID

    def __init__(self, path: Path, threads: int = 1):
        import sherpa_onnx
        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(path), num_threads=threads, provider="cpu")
        if not cfg.validate():
            raise RuntimeError(f"speaker model {path} is not usable")
        self._x = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
        self._lock = threading.Lock()

    def embed(self, samples: np.ndarray) -> np.ndarray:
        with self._lock:
            s = self._x.create_stream()
            s.accept_waveform(RATE, np.ascontiguousarray(samples, dtype=np.float32))
            s.input_finished()
            e = np.asarray(self._x.compute(s), dtype=np.float32)
        n = float(np.linalg.norm(e))
        return e / n if n > 0 else e


def available() -> tuple[bool, str]:
    """(can recognise voices here, why not)."""
    p = model_path()
    if not p.exists():
        return False, f"the speaker model isn't installed ({p.name}; `homespeak speakers fetch-model`)"
    try:
        import sherpa_onnx  # noqa: F401
    except ImportError:
        return False, "sherpa-onnx isn't installed (pip install '.[speakers]')"
    return True, ""


def load_embedder() -> Embedder | None:
    ok, why = available()
    if not ok:
        log.info("speakers: off: %s", why)
        return None
    try:
        return SherpaEmbedder(model_path())
    except Exception as e:  # noqa: BLE001 - recognition is optional; the rest of the server runs without it
        log.warning("speakers: the model didn't load: %s", e)
        return None
