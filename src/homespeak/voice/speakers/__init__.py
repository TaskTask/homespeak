# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Speaker recognition (nightstand-voice #14): who is talking, from the exchange's own audio, on the server's CPU.

model.py the embedding model (CAM++ through sherpa-onnx), store.py the voiceprints (data directory only),
recognizer.py matching and enrollment, commands.py "learn my voice" and "who am I?" on a device.

Never for anything security-sensitive: see recognizer.py.
"""
from .recognizer import Match, Settings, Speakers, speaker_of

__all__ = ["Match", "Settings", "Speakers", "speaker_of"]
