# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Turn a recording into a seamless, speaker-safe, loudness-matched loop and encode it as .nsnd."""
from __future__ import annotations

from dataclasses import dataclass
from math import gcd
from pathlib import Path

import numpy as np
from scipy import signal

from . import nsnd
from .catalog import Catalog, Sound

TARGET_LUFS = -18.0
HIGHPASS_HZ = 150.0
CROSSFADE_S = 2.0


def load_mono(path: str | Path, rate: int, loop: bool = False) -> np.ndarray:
    """Mono at `rate`. `loop`: the file is a seamless loop, so resample it as if it repeated (no edge transient at the
    seam) and keep exactly one period."""
    import soundfile as sf
    x, sr = sf.read(str(path), dtype="float64", always_2d=True)
    x = x.mean(axis=1)
    if sr != rate:
        g = gcd(sr, rate)
        up, down = rate // g, sr // g
        if loop:
            n = len(x)
            y = signal.resample_poly(np.concatenate([x, x, x]), up, down)
            m = int(round(n * rate / sr))
            start = int(round(n * rate / sr))
            x = y[start:start + m]
        else:
            x = signal.resample_poly(x, up, down)
    return x


def k_weight(x: np.ndarray, rate: int) -> np.ndarray:
    """ITU-R BS.1770 K-weighting: a high shelf (+4 dB above ~1.5 kHz) and the RLB high-pass."""
    sos_shelf = signal.butter(1, 1500, "high", fs=rate, output="sos")
    shelf = x + (10 ** (4 / 20) - 1) * signal.sosfilt(sos_shelf, x)
    return signal.sosfilt(signal.butter(2, 38, "high", fs=rate, output="sos"), shelf)


def loudness(x: np.ndarray, rate: int) -> float:
    """Integrated loudness, LUFS, with the absolute -70 gate and the relative -10 gate over 400 ms blocks."""
    y = k_weight(x, rate)
    blk, hop = int(0.4 * rate), int(0.1 * rate)
    ms = np.array([np.mean(y[i:i + blk] ** 2) for i in range(0, max(1, len(y) - blk), hop)])
    lk = -0.691 + 10 * np.log10(ms + 1e-12)
    ms = ms[lk > -70]
    if not len(ms):
        return -70.0
    rel = -0.691 + 10 * np.log10(np.mean(ms)) - 10
    ms = ms[(-0.691 + 10 * np.log10(ms + 1e-12)) > rel]
    return float(-0.691 + 10 * np.log10(np.mean(ms) + 1e-12))


def speaker_filter(x: np.ndarray, rate: int, hp_hz: float = HIGHPASS_HZ) -> np.ndarray:
    """High-pass for the small speaker (2nd order at 150 Hz) plus a gentle +3 dB shelf at 150-400 Hz so it doesn't
    sound thin."""
    y = signal.sosfilt(signal.butter(2, hp_hz, "high", fs=rate, output="sos"), x)
    band = signal.sosfilt(signal.butter(1, [hp_hz, 400], "band", fs=rate, output="sos"), y)
    return y + (10 ** (3 / 20) - 1) * band


def pick_start(x: np.ndarray, rate: int, seconds: float) -> float:
    """The window of `seconds` with the fewest sudden jumps (gulls, voices, clicks): lowest peak short-term rise."""
    n = int(seconds * rate)
    if len(x) <= n:
        return 0.0
    hop = int(0.05 * rate)
    env = np.sqrt(np.convolve(x ** 2, np.ones(hop) / hop, "same")[::hop] + 1e-12)
    jumps = np.abs(np.diff(20 * np.log10(env)))       # sudden rises and falls both mark a transient
    w = int(n / hop)
    best, best_i = None, 0
    for i in range(0, len(jumps) - w, 20):
        score = np.percentile(jumps[max(0, i - 2):i + w + 1], 99.9)
        if best is None or score < best:
            best, best_i = score, i
    return best_i * hop / rate


def make_loop(x: np.ndarray, rate: int, seconds: float, start: float | None = None,
              fade_s: float = CROSSFADE_S) -> np.ndarray:
    """Cut `seconds` (+ the fade) from `start`, and crossfade the tail into the head with an equal-power fade, so the
    end of the file runs straight into its beginning."""
    n, f = int(seconds * rate), int(fade_s * rate)
    if len(x) < n + f:
        raise ValueError(f"source is {len(x) / rate:.1f} s; need {seconds + fade_s:.1f} s")
    s = int((pick_start(x[: len(x) - f], rate, seconds) if start is None else start) * rate)
    s = min(s, len(x) - n - f)
    seg = x[s:s + n + f].copy()
    t = np.linspace(0, np.pi / 2, f)
    head, tail = seg[:f], seg[n:n + f]
    out = seg[:n].copy()
    out[:f] = head * np.sin(t) + tail * np.cos(t)
    return out


def compress(y: np.ndarray, rate: int, ratio: float = 3.0, above_db: float = 6.0) -> np.ndarray:
    """Tame wave crashes: an RMS compressor (about 10 Hz envelope) acting on what rises above the median level.
    Keeps a crash from waking anyone and leaves headroom to reach the target loudness."""
    sos = signal.butter(1, 10, "low", fs=rate, output="sos")
    env = np.sqrt(np.maximum(signal.sosfiltfilt(sos, y * y), 1e-12))
    thr = np.median(env) * 10 ** (above_db / 20)
    gain = np.where(env > thr, (thr / env) ** (1 - 1 / ratio), 1.0)
    return y * gain


def finish(y: np.ndarray, rate: int) -> np.ndarray:
    """Compress, then normalise to the target loudness (so switching sounds doesn't jump), with a peak limit."""
    return normalise(compress(y, rate), rate)


def normalise(y: np.ndarray, rate: int) -> np.ndarray:
    """To the target loudness, soft-limiting peaks if needed, peak <= 0.98."""
    for _ in range(4):
        y = y * 10 ** ((TARGET_LUFS - loudness(y, rate)) / 20)
        if np.max(np.abs(y)) <= 0.98:
            break
        y = soft_limit(y)
    return y * min(1.0, 0.98 / np.max(np.abs(y)))


def soft_limit(y: np.ndarray, knee: float = 0.5) -> np.ndarray:
    """Above the knee, bend peaks smoothly towards 1.0 (tanh). On broadband noise this is inaudible."""
    a = np.abs(y)
    over = a > knee
    out = y.copy()
    out[over] = np.sign(y[over]) * (knee + (1 - knee) * np.tanh((a[over] - knee) / (1 - knee)))
    return out


def to_int16(x: np.ndarray) -> np.ndarray:
    return (np.clip(x, -1, 1) * 32767).astype(np.int16)


@dataclass
class Built:
    id: str
    path: Path
    seconds: float
    bytes: int
    lufs: float


def circular(fn, x: np.ndarray) -> np.ndarray:
    """Apply a filter to a seamless loop as if it repeated forever: run it on three copies, keep the middle one."""
    n = len(x)
    return fn(np.concatenate([x, x, x]))[n:2 * n]


def build_sound(cat: Catalog, s: Sound) -> Built | None:
    if s.kind != "loop":
        return None
    rate = s.rate
    src = Path(s.source).expanduser()
    src = src if src.is_absolute() else cat.base / src
    x = load_mono(src, rate, loop=s.seamless)
    if s.seamless:
        # Already a hand-made loop (e.g. 26 s): use it whole; filter and compress circularly so the seam stays clean.
        loop = normalise(circular(lambda y: compress(speaker_filter(y, rate), rate), x), rate)
    else:
        x = speaker_filter(x, rate)   # filter before cutting: no seam transient
        loop = finish(make_loop(x, rate, float(s.loop_seconds or 60), s.start), rate)
    out = cat.nsnd_path(s.id)
    out.parent.mkdir(parents=True, exist_ok=True)
    blob = nsnd.write(out, s.id, to_int16(loop), rate)
    return Built(s.id, out, len(loop) / rate, len(blob), round(loudness(loop, rate), 1))
