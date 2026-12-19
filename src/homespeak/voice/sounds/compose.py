# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Make the source recordings in sounds/ from licensed parts (see sounds/LICENSES.md).

ocean: eight CC0 recorded wave crashes (OpenGameArt / freesound 18363 and 11505) placed at irregular 6-11 s
       intervals, each with its own level and a slight speed change, over a synthesised surf bed, then a short
       diffuse tail so the crashes sit in one space.
rain:  synthesised: a band-limited noise bed plus thousands of small drops and a few heavy ones.
"""
from __future__ import annotations

from math import gcd
from pathlib import Path

import numpy as np
from scipy import signal

from .build import load_mono
from .generate import pink, swell

RATE = 24000


def _tail(x: np.ndarray, rng: np.random.Generator, seconds: float = 1.2, mix: float = 0.25) -> np.ndarray:
    n = int(seconds * RATE)
    ir = rng.standard_normal(n) * np.exp(-np.arange(n) / (0.3 * RATE))
    ir = signal.sosfilt(signal.butter(2, 3000, "low", fs=RATE, output="sos"), ir)
    ir /= np.sqrt(np.sum(ir ** 2))
    wet = signal.fftconvolve(x, ir)[: len(x)]
    return x + mix * wet


def ocean(src_dir: Path, seconds: float = 130.0, seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    clips = []
    for p in sorted(src_dir.glob("wave_0*_cc0-*.flac")):
        c = load_mono(p, RATE)
        fade = int(0.05 * RATE)
        c[:fade] *= np.linspace(0, 1, fade)
        c[-fade * 4:] *= np.linspace(1, 0, fade * 4)
        clips.append(c / (np.max(np.abs(c)) + 1e-9))
    if not clips:
        raise FileNotFoundError(f"no wave clips in {src_dir}")
    bed = pink(n, rng) * swell(n, RATE, rng, (8.0, 12.0))
    bed = signal.sosfilt(signal.butter(2, 2200, "low", fs=RATE, output="sos"), bed)
    bed = bed / np.max(np.abs(bed)) * 0.22
    out = bed.copy()
    t = int(rng.uniform(0.5, 2.0) * RATE)
    last = -1
    while t < n:
        i = int(rng.integers(len(clips)))
        if i == last:
            i = (i + 1) % len(clips)
        last = i
        c = clips[i]
        speed = rng.uniform(0.9, 1.08)
        up, down = 100, int(round(100 * speed))
        g = gcd(up, down)
        c = signal.resample_poly(c, up // g, down // g)
        gain = 10 ** (rng.uniform(-7, 0) / 20) * 0.6
        end = min(n, t + len(c))
        out[t:end] += c[: end - t] * gain
        t += int(rng.uniform(6.0, 11.0) * RATE)
    out = _tail(out, rng)
    return out / np.max(np.abs(out)) * 0.9


def rain(seconds: float = 95.0, seed: int = 11) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    bed = pink(n, rng)
    bed = signal.sosfilt(signal.butter(2, [400, 7000], "band", fs=RATE, output="sos"), bed)
    bed *= 1 + 0.15 * np.convolve(rng.standard_normal(n), np.ones(RATE) / RATE, "same") * 30
    drops = np.zeros(n)
    count = int(seconds * 220)
    pos = rng.integers(0, n - 2000, count)
    for p in pos:
        length = int(rng.uniform(0.003, 0.012) * RATE)
        d = rng.standard_normal(length) * np.exp(-np.arange(length) / (length / 4))
        drops[p:p + length] += d * rng.uniform(0.05, 0.4)
    for p in rng.integers(0, n - 4000, int(seconds * 3)):          # a few heavy drops off the eaves
        length = int(0.03 * RATE)
        d = rng.standard_normal(length) * np.exp(-np.arange(length) / (length / 5))
        drops[p:p + length] += d * rng.uniform(0.5, 1.0)
    drops = signal.sosfilt(signal.butter(2, [900, 9000], "band", fs=RATE, output="sos"), drops)
    out = bed / np.max(np.abs(bed)) * 0.5 + drops / np.max(np.abs(drops)) * 0.35
    return out / np.max(np.abs(out)) * 0.9


def write_sources(sounds_dir: Path) -> list[Path]:
    import soundfile as sf
    out = []
    for name, x in (("ocean_source.flac", ocean(sounds_dir / "src")), ("rain_source.flac", rain())):
        p = sounds_dir / name
        sf.write(str(p), x.astype(np.float32), RATE, subtype="PCM_16")
        out.append(p)
    return out
