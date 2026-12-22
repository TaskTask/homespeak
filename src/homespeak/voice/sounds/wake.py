# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The wake sound: a short chime a voice device plays itself the moment it accepts its wake word, so the person
knows it is listening without waiting for the server.

Each chime is a recipe (sine partials with a fast attack and an exponential decay), rendered here, so the sounds
are original and need no stored audio. `src/homespeak/core/ui/wake/<id>.wav` (served at `/ui/wake/<id>.wav` for the
Devices page's preview, and the files a firmware build embeds) are these recipes rendered at 16 kHz mono 16-bit at
full volume; `voice-sounds wake` writes them again and tests/test_wake_sound.py keeps them in step. Like the rest
of the repo they are MIT (sounds/LICENSES.md).

Every chime is under a quarter of a second, starts and ends at zero (no click), and sits above most speech energy
(about 1-2.4 kHz), so it is short to gate out of the mic and nothing like a spoken wake word.

The settings (devices.yaml, per device, all optional):

    wake_sound: { sound: soft, volume: 5, night_volume: 2 }

`sound` is one of SOUNDS or `off`; `volume` (day) and `night_volume` are 0-8 on the sleep sounds' scale (8 is full,
4 dB a step, 0 silent). Night is `night:` in voice.yaml (start and end, the house's time zone)."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from .catalog import MAX_VOLUME

RATE = 16000
PEAK = 0.6          # the loudest sample at volume 8

# id -> (label for the page, partials). A partial is (start s, frequency Hz, level, decay per s, length s).
SOUNDS: dict[str, tuple[str, tuple[tuple[float, float, float, float, float], ...]]] = {
    # two soft rising notes, G5 then D6, the second over the tail of the first
    "soft": ("Soft (two rising notes)", ((0.0, 784.0, 1.0, 22.0, 0.14), (0.0, 1568.0, 0.18, 30.0, 0.14),
                                         (0.07, 1175.0, 0.9, 20.0, 0.16), (0.07, 2350.0, 0.15, 30.0, 0.16))),
    # one small bell, E6 with a slightly inharmonic overtone
    "bell": ("Bell (one note)", ((0.0, 1319.0, 1.0, 16.0, 0.22), (0.0, 3560.0, 0.22, 34.0, 0.22),
                                 (0.0, 2638.0, 0.12, 26.0, 0.22))),
    # a quick falling pair, B5 to E5: lower and rounder
    "low": ("Low (two falling notes)", ((0.0, 988.0, 0.9, 24.0, 0.12), (0.06, 659.0, 1.0, 18.0, 0.16),
                                        (0.06, 1318.0, 0.12, 30.0, 0.16))),
}
OFF = "off"
DEFAULT_SOUND = "soft"
DEFAULT_VOLUME = 5
DEFAULT_NIGHT_VOLUME = 2
ATTACK_S = 0.004


class WakeSoundError(ValueError):
    pass


def volume_gain(level: int) -> float:
    """0..8 -> linear gain, as the sleep sounds: 8 is full scale, each step below is 4 dB, 0 is silent."""
    level = max(0, min(MAX_VOLUME, int(level)))
    return 0.0 if level == 0 else 10 ** ((level - MAX_VOLUME) * 4 / 20)


def render(sound: str, rate: int = RATE) -> np.ndarray:
    """The chime as float32 in -1..1 at full volume (PEAK at its loudest), starting and ending at zero."""
    if sound not in SOUNDS:
        raise WakeSoundError(f"no wake sound {sound!r} (have {', '.join(SOUNDS)})")
    return render_parts(SOUNDS[sound][1], rate)


def render_parts(parts: tuple[tuple[float, float, float, float, float], ...], rate: int = RATE) -> np.ndarray:
    """Partials (start s, frequency Hz, level, decay per s, length s) as float32 with PEAK at the loudest sample."""
    n = int(round(max(s + length for s, _, _, _, length in parts) * rate))
    out = np.zeros(n, dtype=np.float64)
    for start, hz, level, decay, length in parts:
        i0 = int(round(start * rate))
        k = min(int(round(length * rate)), n - i0)
        t = np.arange(k) / rate
        env = np.minimum(1.0, t / ATTACK_S) * np.exp(-decay * t)
        env *= np.minimum(1.0, (length - t) / 0.02)          # a 20 ms fade at the end: no click
        out[i0:i0 + k] += level * env * np.sin(2 * np.pi * hz * t)
    out *= PEAK / np.abs(out).max()
    return out.astype(np.float32)


def pcm16(sound: str, rate: int = RATE) -> bytes:
    x = render(sound, rate)
    return (np.round(x * 32767).astype("<i2")).tobytes()


def write_wavs(directory: str | Path, rate: int = RATE) -> list[Path]:
    """sounds/wake/<id>.wav (and the page's copies): every chime at full volume, 16 kHz mono 16-bit."""
    from ..audio import wav_bytes
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    out = []
    for sid in SOUNDS:
        p = d / f"{sid}.wav"
        p.write_bytes(wav_bytes(pcm16(sid, rate), rate))
        out.append(p)
    return out


# ---------------------------------------------------------------------------------------------- settings
@dataclass(frozen=True)
class WakeSound:
    sound: str = DEFAULT_SOUND       # one of SOUNDS, or "off"
    volume: int = DEFAULT_VOLUME
    night_volume: int = DEFAULT_NIGHT_VOLUME

    def public(self) -> dict[str, Any]:
        return {"sound": self.sound, "volume": self.volume, "night_volume": self.night_volume}

    def at(self, night: bool) -> dict[str, Any]:
        """What the device is told now: the sound and the volume for this time of day; `off` when it is silent."""
        vol = self.night_volume if night else self.volume
        if self.sound == OFF or vol <= 0:
            return {"sound": OFF, "volume": 0}
        return {"sound": self.sound, "volume": vol}


def _level(v: Any, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise WakeSoundError(f"{what} must be a whole number from 0 to {MAX_VOLUME}")
    try:
        f = float(v)
    except ValueError:
        raise WakeSoundError(f"{what} must be a whole number from 0 to {MAX_VOLUME}") from None
    if f != int(f) or not 0 <= f <= MAX_VOLUME:
        raise WakeSoundError(f"{what} must be a whole number from 0 to {MAX_VOLUME} (got {v!r})")
    return int(f)


def parse(d: Any, where: str = "wake_sound") -> WakeSound:
    """A device's `wake_sound:`; missing means the defaults (on, soft). `false` or `off` turns it off."""
    if d is None:
        return WakeSound()
    if d is False or (isinstance(d, str) and d.strip().lower() == OFF):
        return WakeSound(sound=OFF)
    if not isinstance(d, dict):
        raise WakeSoundError(f"{where}: must be a mapping of sound, volume and night_volume, or off")
    unknown = set(d) - {"sound", "volume", "night_volume"}
    if unknown:
        raise WakeSoundError(f"{where}: unknown keys {sorted(unknown)} (sound, volume, night_volume)")
    sound = d.get("sound", DEFAULT_SOUND)
    sound = OFF if sound is False else str(sound or DEFAULT_SOUND).strip().lower()
    if sound != OFF and sound not in SOUNDS:
        raise WakeSoundError(f"{where}.sound must be off or one of {', '.join(SOUNDS)} (got {sound!r})")
    return WakeSound(sound=sound,
                     volume=_level(d.get("volume", DEFAULT_VOLUME), f"{where}.volume"),
                     night_volume=_level(d.get("night_volume", DEFAULT_NIGHT_VOLUME), f"{where}.night_volume"))


def to_yaml(ws: WakeSound) -> dict[str, Any] | None:
    """What devices.yaml keeps: only what differs from the defaults (None: nothing to write)."""
    base = WakeSound()
    out = {k: v for k, v in ws.public().items() if v != getattr(base, k)}
    return out or None


# ---------------------------------------------------------------------------------------------- night
def clock_minutes(v: Any, what: str) -> int:
    """'21:00' -> minutes after midnight. YAML 1.1 reads an unquoted 21:00 as 1260 (base 60), taken the same."""
    if isinstance(v, int) and not isinstance(v, bool):
        if 0 <= v < 24 * 60:
            return v
    elif isinstance(v, str):
        try:
            h, m = v.strip().split(":")
            h, m = int(h), int(m)
            if 0 <= h < 24 and 0 <= m < 60:
                return h * 60 + m
        except ValueError:
            pass
    raise WakeSoundError(f"{what} must be a time of day as HH:MM (got {v!r})")


def is_night(now: float, start: int, end: int, tz: str) -> bool:
    """Is `now` (epoch s) inside the night from `start` to `end` (minutes after midnight, house time)?"""
    t = dt.datetime.fromtimestamp(now, ZoneInfo(tz))
    m = t.hour * 60 + t.minute
    if start == end:
        return False
    return start <= m < end if start < end else (m >= start or m < end)


def next_change(now: float, start: int, end: int, tz: str) -> float:
    """The epoch time of the next start or end of the night after `now` (at most two days ahead)."""
    zone = ZoneInfo(tz)
    day = dt.datetime.fromtimestamp(now, zone).date()
    best = now + 2 * 86400
    for d in (day, day + dt.timedelta(days=1), day + dt.timedelta(days=2)):
        for mins in (start, end):
            at = dt.datetime(d.year, d.month, d.day, mins // 60, mins % 60, tzinfo=zone).timestamp()
            if at > now:
                best = min(best, at)
    return best
