# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Small audio helpers: levels, an energy VAD, resampling, WAV IO. 16-bit mono PCM throughout."""
from __future__ import annotations

import io
import math
import wave

import numpy as np


def pcm_to_np(pcm: bytes) -> np.ndarray:
    return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0


def np_to_pcm(x: np.ndarray) -> bytes:
    return (np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def level_db(pcm: bytes) -> float:
    if not pcm:
        return -120.0
    x = pcm_to_np(pcm)
    rms = float(np.sqrt(np.mean(x * x))) if len(x) else 0.0
    return 20 * math.log10(rms) if rms > 1e-6 else -120.0


def wake_snr_db(frames: list[bytes], wake_frames: int = 40) -> float | None:
    """How far a wake word stands above the room (#83): the loud end of the last `wake_frames` 20 ms frames (the
    wake word, which ends the pre-roll) against the quiet end of the frames before it (the room just before).
    None with too little audio to say. Comparable across devices once each one's mic gain is allowed for
    (`wake_bias_db`)."""
    if len(frames) < wake_frames + 10:
        return None
    db = np.array([level_db(f) for f in frames], dtype=np.float64)
    speech = float(np.percentile(db[-wake_frames:], 90))
    room = float(np.percentile(db[:-wake_frames], 20))
    return round(speech - room, 1)


def resample(pcm: bytes, src: int, dst: int) -> bytes:
    if src == dst or not pcm:
        return pcm
    x = pcm_to_np(pcm)
    n = int(round(len(x) * dst / src))
    t_src = np.arange(len(x)) / src
    t_dst = np.arange(n) / dst
    return np_to_pcm(np.interp(t_dst, t_src, x).astype(np.float32))


def read_wav(path_or_bytes) -> tuple[bytes, int]:
    f = io.BytesIO(path_or_bytes) if isinstance(path_or_bytes, (bytes, bytearray)) else open(path_or_bytes, "rb")
    with f, wave.open(f, "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError("only 16-bit WAV")
        pcm = w.readframes(w.getnframes())
        ch, rate = w.getnchannels(), w.getframerate()
    if ch > 1:
        pcm = np.frombuffer(pcm, dtype="<i2")[::ch].tobytes()
    return pcm, rate


def wav_bytes(pcm: bytes, rate: int = 16000) -> bytes:
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return b.getvalue()


def mix(a: bytes, b: bytes, gain_b_db: float = 0.0) -> bytes:
    """a + b (b looped or cut to a's length) at a gain."""
    x, y = pcm_to_np(a), pcm_to_np(b)
    if not len(y):
        return a
    reps = int(math.ceil(len(x) / len(y)))
    y = np.tile(y, reps)[: len(x)]
    return np_to_pcm(x + y * (10 ** (gain_b_db / 20)))


class EnergyVAD:
    """Speech/no-speech per 20 ms frame with an adaptive noise floor and hangover. Good enough for endpointing
    test audio and for barge-in; the realtime vendors and Scribe do the real endpointing live."""

    def __init__(self, threshold_db: float = 12.0, min_db: float = -50.0, hang_frames: int = 4):
        self.floor = -70.0
        self.threshold_db = threshold_db
        self.min_db = min_db
        self.hang = hang_frames
        self._hang = 0

    def __call__(self, pcm: bytes) -> bool:
        db = level_db(pcm)
        speech = db > max(self.min_db, self.floor + self.threshold_db)
        if not speech:
            self.floor = 0.95 * self.floor + 0.05 * db if db > self.floor else 0.7 * self.floor + 0.3 * db
            if self._hang > 0:
                self._hang -= 1
                return True
            return False
        self._hang = self.hang
        return True
