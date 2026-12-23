# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""What the laptop satellite plays: reply speech, a looping sleep sound (fades, ducking, sleep timer), and a
timer ring. Pure numpy so it can be tested without a sound card; the output callback calls render()."""
from __future__ import annotations

import collections
import threading
import time
from typing import Callable

import numpy as np

from ..sounds.catalog import DEFAULT_VOLUME, MAX_VOLUME

FADE_IN_S = 2.0
FADE_OUT_S = 3.0
SLEEP_FADE_S = 30.0     # the sleep timer fades out over the last 30 s
DUCK_S = 0.15
RING_MAX_S = 300.0      # same as the server's: a timer nobody stops rings for 5 minutes
ALARM_RING_MAX_S = 600.0
# The alerts: a burst of notes, then quiet, every 4 s. The quiet part is when the mic can hear "stop" on a laptop
# with no echo cancellation; the client sends silence while a burst is sounding.
# Timer: three two-tone notes, high-low-high. Alarm: a rising four-note arpeggio, played twice, a little louder.
RING_PERIOD_S = 4.0
RING_SOUNDS = {
    "timer": {"notes": ((1319.0, 0.0), (988.0, 0.4), (1319.0, 0.8)), "note_s": 0.3, "gain": 0.35},
    "alarm": {"notes": ((784.0, 0.0), (988.0, 0.15), (1175.0, 0.3), (1568.0, 0.45),
                        (784.0, 0.7), (988.0, 0.85), (1175.0, 0.95), (1568.0, 1.05)), "note_s": 0.14, "gain": 0.45},
}
RING_BURST_S = 1.2      # the longest burst of any sound


def volume_gain(level: int) -> float:
    """0..MAX_VOLUME -> linear gain. 8 is full scale; each step below is 4 dB; 0 is silent."""
    level = max(0, min(MAX_VOLUME, int(level)))
    return 0.0 if level == 0 else 10 ** ((level - MAX_VOLUME) * 4 / 20)


def seamless(x: np.ndarray, rate: int, xfade_s: float = 1.0) -> np.ndarray:
    """Make a rendered noise loop seamless with an equal-power crossfade of its tail into its head."""
    n = int(xfade_s * rate)
    if len(x) <= 2 * n:
        return x
    t = np.linspace(0, np.pi / 2, n, dtype=np.float32)
    head = x[:n] * np.sin(t) + x[-n:] * np.cos(t)
    return np.concatenate([head, x[n:-n]]).astype(np.float32)


class Ramp:
    """A gain that moves linearly towards a target at a given rate (full scale per `seconds`)."""

    def __init__(self, value: float = 0.0):
        self.value = value
        self.target = value
        self.seconds = 0.1

    def go(self, target: float, seconds: float) -> None:
        self.target = target
        self.seconds = max(seconds, 1e-3)

    def block(self, n: int, rate: int) -> np.ndarray:
        if self.value == self.target:
            return np.full(n, self.value, dtype=np.float32)
        step = 1.0 / (self.seconds * rate)
        d = self.target - self.value
        k = min(n, int(np.ceil(abs(d) / step)))
        out = np.full(n, self.target, dtype=np.float32)
        out[:k] = self.value + np.sign(d) * step * np.arange(1, k + 1)
        if k:
            out[:k] = np.clip(out[:k], min(self.value, self.target), max(self.value, self.target))
        self.value = float(out[-1])
        return out


class Mixer:
    def __init__(self, rate: int, now: Callable[[], float] = time.time, duck_db: float = 18.0):
        self.rate = rate
        self.now = now
        self.duck_db = duck_db
        self.lock = threading.Lock()
        self.speech: collections.deque[np.ndarray] = collections.deque()
        self.speech_off = 0
        self.loop: np.ndarray | None = None
        self.loop_pos = 0
        self.sound_id: str | None = None
        self.volume = DEFAULT_VOLUME     # about as loud as speech (#144)
        self.ends_at: float | None = None
        self.fade = Ramp(0.0)        # 0..1 sound on/off fades
        self.duck = Ramp(1.0)
        self.duck_on = False
        self.ring_until = 0.0
        self.ring_phase = 0
        self.ring_held = False
        self.ring_sound = "timer"
        self.chime_buf: np.ndarray | None = None     # the wake sound, playing once
        self.chime_pos = 0

    # ---- speech ----
    def add_speech(self, x: np.ndarray) -> None:
        with self.lock:
            self.speech.append(x.astype(np.float32))

    def clear_speech(self) -> None:
        with self.lock:
            self.speech.clear()
            self.speech_off = 0

    def speech_pending(self) -> float:
        with self.lock:
            return (sum(len(a) for a in self.speech) - self.speech_off) / self.rate

    # ---- sleep sound ----
    @property
    def playing(self) -> bool:
        return self.sound_id is not None and (self.fade.target > 0)

    def play(self, sound_id: str, loop: np.ndarray, volume: int | None = None, minutes: float | None = None) -> None:
        with self.lock:
            if self.sound_id != sound_id or self.loop is None or self.fade.target == 0:
                self.loop = loop.astype(np.float32)
                self.loop_pos = 0
                self.fade = Ramp(0.0)
            self.sound_id = sound_id
            if volume is not None:
                self.volume = max(0, min(MAX_VOLUME, int(volume)))
            self.ends_at = self.now() + minutes * 60 if minutes else None
            self.fade.go(1.0, FADE_IN_S)

    def stop(self) -> None:
        with self.lock:
            self.fade.go(0.0, FADE_OUT_S)
            self.ends_at = None

    def set_volume(self, level: int) -> None:
        with self.lock:
            self.volume = max(0, min(MAX_VOLUME, int(level)))

    def set_duck(self, on: bool) -> None:
        """Duck the sleep sound for a turn. It is also ducked while a timer rings."""
        with self.lock:
            self.duck_on = on
            self.duck.go(self._duck_target(), DUCK_S)

    def _duck_target(self) -> float:
        return 10 ** (-self.duck_db / 20) if (self.duck_on or self.now() < self.ring_until) else 1.0

    # ---- wake sound ----
    def chime(self, x: np.ndarray, level: int) -> float:
        """Play the wake sound once at a volume (0..8), over anything else. Returns its length in seconds."""
        with self.lock:
            g = volume_gain(level)
            if g <= 0 or not len(x):
                return 0.0
            self.chime_buf = (x * g).astype(np.float32)
            self.chime_pos = 0
            return len(x) / self.rate

    def chime_audible(self) -> bool:
        with self.lock:
            return self.chime_buf is not None

    # ---- timer ring ----
    def ring(self, seconds: float = RING_MAX_S, sound: str = "timer") -> None:
        """Ring for `seconds`. An alarm's sound wins over a timer's while both ring."""
        with self.lock:
            if self.now() >= self.ring_until:
                self.ring_phase = 0
                self.ring_sound = sound
            elif sound == "alarm":
                self.ring_sound = "alarm"
            self.ring_until = max(self.ring_until, self.now() + seconds)

    def stop_ring(self) -> None:
        with self.lock:
            self.ring_until = 0.0

    def hold_ring(self, held: bool) -> None:
        """Keep the ring quiet (while someone talks or a reply plays) without stopping it."""
        with self.lock:
            self.ring_held = held

    @property
    def ringing(self) -> bool:
        return self.now() < self.ring_until

    def ring_audible(self) -> bool:
        """A ring burst is being rendered now or starts within the next ~100 ms."""
        with self.lock:
            if self.ring_held or self.now() >= self.ring_until:
                return False
            period = int(RING_PERIOD_S * self.rate)
            pos = self.ring_phase % period
            return pos < int(RING_BURST_S * self.rate) or pos > period - int(0.1 * self.rate)

    def _ring_block(self, n: int) -> np.ndarray:
        snd = RING_SOUNDS.get(self.ring_sound, RING_SOUNDS["timer"])
        note_s = snd["note_s"]
        t = self.ring_phase + np.arange(n)
        pos = (t % int(RING_PERIOD_S * self.rate)) / self.rate
        out = np.zeros(n, dtype=np.float32)
        for hz, start in snd["notes"]:
            k = (pos >= start) & (pos < start + note_s)
            if k.any():
                u = pos[k] - start
                env = np.minimum(1.0, np.minimum(u, note_s - u) / 0.01) * np.exp(-3.0 * u)
                out[k] += (snd["gain"] * env * np.sin(2 * np.pi * hz * t[k] / self.rate)).astype(np.float32)
        return out

    # ---- the output callback ----
    def render(self, n: int) -> np.ndarray:
        with self.lock:
            out = np.zeros(n, dtype=np.float32)
            # speech
            i = 0
            while i < n and self.speech:
                a = self.speech[0]
                k = min(n - i, len(a) - self.speech_off)
                out[i:i + k] += a[self.speech_off:self.speech_off + k]
                i += k
                self.speech_off += k
                if self.speech_off >= len(a):
                    self.speech.popleft()
                    self.speech_off = 0
            # sleep sound, ducked during a turn and while a timer rings
            ring_on = self.now() < self.ring_until
            want = self._duck_target()
            if want != self.duck.target:
                self.duck.go(want, DUCK_S)
            if self.ends_at is not None and self.now() >= self.ends_at - SLEEP_FADE_S and self.fade.target > 0:
                self.fade.go(0.0, max(self.ends_at - self.now(), 0.5))
                self.ends_at = None
            if self.loop is not None and (self.fade.value > 0 or self.fade.target > 0):
                idx = (self.loop_pos + np.arange(n)) % len(self.loop)
                self.loop_pos = int((self.loop_pos + n) % len(self.loop))
                g = self.fade.block(n, self.rate) * self.duck.block(n, self.rate) * volume_gain(self.volume)
                out += self.loop[idx] * g
                if self.fade.value == 0 and self.fade.target == 0:
                    self.loop = None
                    self.sound_id = None
            else:
                self.duck.block(n, self.rate)
            # the wake sound
            if self.chime_buf is not None:
                k = min(n, len(self.chime_buf) - self.chime_pos)
                out[:k] += self.chime_buf[self.chime_pos:self.chime_pos + k]
                self.chime_pos += k
                if self.chime_pos >= len(self.chime_buf):
                    self.chime_buf = None
            # timer ring (keeps its rhythm while held quiet)
            if ring_on:
                if not self.ring_held:
                    out += self._ring_block(n)
                self.ring_phase += n
            return np.clip(out, -1.0, 1.0)
