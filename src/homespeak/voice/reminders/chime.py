# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The reminder chime: three rising soft bell notes (about 0.9 s), sent as speech audio before the spoken
reminder, so it needs nothing new on the device. Distinct from the timer and alarm rings (two-tone beeps)."""
from __future__ import annotations

import math
import struct

RATE = 16000
NOTES = (784.0, 988.0, 1175.0)      # G5, B5, D6
NOTE_S = 0.3
LEVEL = 0.25


def chime_pcm(rate: int = RATE) -> bytes:
    """16-bit mono PCM: each note a sine with a fast attack and an exponential decay, plus a short tail of quiet."""
    out = []
    n = int(NOTE_S * rate)
    for f in NOTES:
        for i in range(n):
            t = i / rate
            env = min(1.0, t / 0.005) * math.exp(-t * 9.0)
            out.append(LEVEL * env * (math.sin(2 * math.pi * f * t) + 0.3 * math.sin(4 * math.pi * f * t)) / 1.3)
    out += [0.0] * int(0.25 * rate)
    return struct.pack(f"<{len(out)}h", *(int(max(-1.0, min(1.0, x)) * 32767) for x in out))


def reminder_text(texts: list[str]) -> str:
    """'Reminder: take out the bins.' / 'Reminders: take out the bins, and call the dentist.'"""
    texts = [t.strip().rstrip(".") for t in texts if t.strip()]
    if len(texts) == 1:
        return f"Reminder: {texts[0]}."
    return f"Reminders: {', '.join(texts[:-1])}, and {texts[-1]}."
