# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The "didn't catch that" cue (#70): two soft falling notes, played on a voice device after a turn it was woken
for (the wake word or a tap) heard words but got no reply and no action. It is sent as turn-0 speech audio, like the
reminder chime, so it needs nothing new on the device. Follow-ups and turns that heard no words stay silent, so
background talk after a reply still gets nothing.

How loud: the device's wake sound volume for this time of day (wake_sound in devices.yaml: `volume` by day,
`night_volume` at night), on the same 0-8 scale. A device whose wake sound is off, or at 0 now, gets no cue."""
from __future__ import annotations

import numpy as np

from .wake import RATE, render_parts, volume_gain

# E5 then C5, slower and lower than any wake sound, so it reads as "try again", not "listening"
MISSED = ((0.0, 659.0, 0.8, 12.0, 0.2), (0.0, 1318.0, 0.1, 24.0, 0.2),
          (0.16, 523.0, 1.0, 9.0, 0.3), (0.16, 1046.0, 0.1, 20.0, 0.3))
TAIL_S = 0.1


def missed_pcm(volume: int, rate: int = RATE) -> bytes:
    """16-bit mono PCM of the cue at `volume` (0-8); b"" at 0."""
    g = volume_gain(volume)
    if g <= 0:
        return b""
    x = np.concatenate([render_parts(MISSED, rate) * g, np.zeros(int(TAIL_S * rate), dtype=np.float32)])
    return np.round(x * 32767).astype("<i2").tobytes()
