# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Generated sounds (white, pink, brown, surf) for previews and for building synthetic beds. The firmware plays the
same recipes natively; this is the reference for how they should sound."""
from __future__ import annotations

import numpy as np
from scipy import signal


def white(n: int, rng: np.random.Generator) -> np.ndarray:
    return rng.standard_normal(n)


def pink(n: int, rng: np.random.Generator) -> np.ndarray:
    # Paul Kellet's refined filter
    b = [0.049922035, -0.095993537, 0.050612699, -0.004408786]
    a = [1, -2.494956002, 2.017265875, -0.522189400]
    return signal.lfilter(b, a, rng.standard_normal(n)) * 8


def brown(n: int, rng: np.random.Generator) -> np.ndarray:
    x = signal.lfilter([1.0], [1.0, -0.995], rng.standard_normal(n))
    return x / 10


def swell(n: int, rate: int, rng: np.random.Generator, period: tuple[float, float] = (7.0, 13.0)) -> np.ndarray:
    """A slow, irregular 0..1 envelope: one wave every 7-13 s, rising fast and falling slowly."""
    env = np.zeros(n)
    t = 0
    while t < n:
        length = int(rng.uniform(*period) * rate)
        k = np.arange(length) / length
        rise = 0.25 + rng.uniform(-0.05, 0.05)
        shape = np.where(k < rise, np.sin(np.pi / 2 * k / rise) ** 2, np.exp(-(k - rise) * 3.5))
        amp = rng.uniform(0.55, 1.0)
        end = min(n, t + length)
        env[t:end] = np.maximum(env[t:end], amp * shape[: end - t])
        t += int(length * rng.uniform(0.75, 1.0))
    return 0.25 + 0.75 * env


def recipe(r: dict, seconds: float, rate: int = 24000, seed: int = 1) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(seconds * rate)
    kind = r.get("noise", "pink")
    if kind == "surf":
        x = pink(n, rng) * swell(n, rate, rng)
    else:
        x = {"white": white, "pink": pink, "brown": brown}[kind](n, rng)
    if r.get("lowpass_hz"):
        sos = signal.butter(2, r["lowpass_hz"], "low", fs=rate, output="sos")
        x = signal.sosfilt(sos, x)
    return x / (np.max(np.abs(x)) + 1e-9) * 0.5
