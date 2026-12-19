"""openWakeWord's streaming wake-word pipeline on onnxruntime alone, for the laptop client.

The `openwakeword` package (0.6.0) requires `tflite-runtime` on Linux, which has no wheels for Python 3.12 or
later. pip then falls back to an old release or fails, so `pip install -e ".[laptop]"` gave a client with no wake
word. The pipeline is small: a mel-spectrogram model, a speech-embedding model and the wake word's own model, all
ONNX. It is ported here from openWakeWord 0.6.0 (utils.AudioFeatures streaming and Model.predict for 80 ms
chunks; Apache-2.0, see NOTICE), and gives the same scores.

The models are not in this repo. They are downloaded from openWakeWord's v0.5.1 release on first use into
~/.cache/homespeak/openwakeword (HOMESPEAK_WAKE_MODEL_DIR overrides it) and checked against pinned SHA-256
hashes. The built-in wake words are hey_jarvis, alexa and hey_mycroft. openWakeWord's pre-trained
models are CC BY-NC-SA 4.0, for non-commercial use; any other openWakeWord .onnx model works by path.
"""
from __future__ import annotations

import hashlib
import logging
import os
import urllib.request
from collections import deque
from pathlib import Path

import numpy as np

log = logging.getLogger("laptop")

RELEASE = "https://github.com/dscripka/openWakeWord/releases/download/v0.5.1/"
FEATURE_MODELS = {
    "melspectrogram.onnx": "ba2b0e0f8b7b875369a2c89cb13360ff53bac436f2895cced9f479fa65eb176f",
    "embedding_model.onnx": "70d164290c1d095d1d4ee149bc5e00543250a7316b59f31d056cff7bd3075c1f",
}
# built-in wake words by the name --wake-model takes (any other value is a path to your own .onnx model), all
# from the same v0.5.1 release and CC BY-NC-SA 4.0. These three are the ones microWakeWord also has, so the voice
# board will offer the same names; openWakeWord's other models (hey_rhasspy, ...) still work by path.
WAKE_MODELS = {
    "hey_jarvis": ("hey_jarvis_v0.1.onnx", "94a13cfe60075b132f6a472e7e462e8123ee70861bc3fb58434a73712ee0d2cb"),
    "alexa": ("alexa_v0.1.onnx", "6ff566a01d12670e8d9e3c59da32651db1575d17272a601b7f8a39283dfbae3e"),
    "hey_mycroft": ("hey_mycroft_v0.1.onnx", "c2a311e8fa1338de89c31b3b46dc4dffd4af2f9a8d6ddead48893c2d301b1f18"),
}
CHUNK = 1280                    # 80 ms at 16 kHz: one prediction per chunk
MEL_WINDOW = 76                 # mel frames per embedding
MEL_STEP = 8                    # mel frames per 80 ms
MEL_MAX = 10 * 97               # about 10 s of mel frames
FEATURE_MAX = 120               # about 10 s of embeddings
WARMUP = 5                      # the first predictions after start are 0, as in openWakeWord


def model_dir() -> Path:
    d = os.environ.get("HOMESPEAK_WAKE_MODEL_DIR")
    return Path(d) if d else Path.home() / ".cache" / "homespeak" / "openwakeword"


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def fetch(name: str, digest: str, directory: Path) -> Path:
    """The model file, downloaded once and checked against its pinned hash."""
    p = directory / name
    if p.exists() and sha256(p) == digest:
        return p
    directory.mkdir(parents=True, exist_ok=True)
    log.info("downloading wake-word model %s", name)
    tmp = p.with_suffix(p.suffix + ".part")
    with urllib.request.urlopen(RELEASE + name, timeout=60) as r:      # noqa: S310 (fixed https URL)
        tmp.write_bytes(r.read())
    got = sha256(tmp)
    if got != digest:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"{name}: downloaded file has sha256 {got}, expected {digest}")
    tmp.replace(p)
    return p


def ensure_models(model: str, directory: Path | None = None) -> tuple[Path, Path, Path, str]:
    """(melspectrogram, embedding, wake model, wake word name). `model` is a built-in name or an .onnx path."""
    d = directory or model_dir()
    mel = fetch("melspectrogram.onnx", FEATURE_MODELS["melspectrogram.onnx"], d)
    emb = fetch("embedding_model.onnx", FEATURE_MODELS["embedding_model.onnx"], d)
    if model in WAKE_MODELS:
        fname, digest = WAKE_MODELS[model]
        return mel, emb, fetch(fname, digest, d), model
    p = Path(model).expanduser()
    if p.suffix != ".onnx" or not p.exists():
        raise SystemExit(f"--wake-model {model!r}: not a built-in wake word ({', '.join(WAKE_MODELS)}) "
                         f"or an .onnx file")
    return mel, emb, p, p.stem


class OnnxWakeEngine:
    """Scores one wake word, 80 ms (1280 samples of 16 kHz int16) at a time: predict(chunk) -> {name: score}."""

    def __init__(self, model: str = "hey_jarvis", directory: Path | None = None):
        import onnxruntime as ort
        mel, emb, wake, self.name = ensure_models(model, directory)
        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1

        def session(p: Path):
            return ort.InferenceSession(str(p), sess_options=opts, providers=["CPUExecutionProvider"])

        self._mel = session(mel)
        self._emb = session(emb)
        self._wake = session(wake)
        self._wake_input = self._wake.get_inputs()[0].name
        self.frames = int(self._wake.get_inputs()[0].shape[1])        # embeddings the wake model looks at (16)
        self.reset()

    # -- openWakeWord's AudioFeatures, for whole 80 ms chunks
    def _melspec(self, pcm: np.ndarray) -> np.ndarray:
        out = self._mel.run(None, {"input": pcm.astype(np.float32)[None, :]})
        return np.squeeze(out[0]) / 10 + 2

    def _embed(self, windows: np.ndarray) -> np.ndarray:
        return self._emb.run(None, {"input_1": windows.astype(np.float32)})[0].squeeze()

    def reset(self) -> None:
        self.raw: deque[int] = deque(maxlen=16000 * 10)
        self.mel = np.ones((MEL_WINDOW, 32))
        noise = np.random.default_rng(0).integers(-1000, 1000, 16000 * 4).astype(np.int16)
        spec = self._melspec(noise)
        windows = [spec[i:i + MEL_WINDOW] for i in range(0, spec.shape[0], MEL_STEP)
                   if spec[i:i + MEL_WINDOW].shape[0] == MEL_WINDOW]
        self.features = self._embed(np.array(windows)[..., None])
        self.predictions = 0

    def predict(self, chunk: np.ndarray) -> dict[str, float]:
        if len(chunk) != CHUNK:
            raise ValueError(f"predict takes {CHUNK} samples (80 ms), got {len(chunk)}")
        self.raw.extend(chunk.tolist())
        recent = np.array(list(self.raw)[-(CHUNK + 160 * 3):], dtype=np.int16)
        self.mel = np.vstack((self.mel, self._melspec(recent)))[-MEL_MAX:]
        window = self.mel[-MEL_WINDOW:].astype(np.float32)[None, :, :, None]
        if window.shape[1] == MEL_WINDOW:
            self.features = np.vstack((self.features, self._embed(window)))[-FEATURE_MAX:]
        x = self.features[-self.frames:][None].astype(np.float32)
        score = float(self._wake.run(None, {self._wake_input: x})[0].squeeze())
        self.predictions += 1
        return {self.name: score if self.predictions > WARMUP else 0.0}
