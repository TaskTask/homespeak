# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Make the speaker-recognition eval's audio (evals/speakers/): synthetic voices only, never a real person's.

The voices are espeak-ng's formant synthesis (no recorded speech goes into it), each a voice variant at its own pitch,
saying the enrollment phrases and some everyday requests, at 16 kHz mono (FLAC) with a little room noise and a level change,
as a nightstand would hear them. Committed, so the eval needs no synthesiser; run this again only to change them:

    pip install espeakng-loader scipy soundfile
    python tools/make_speaker_fixtures.py evals/speakers

espeak-ng is GPL-3.0; its output (these files) is not a derived work of it.
"""
from __future__ import annotations

import ctypes
import json
import os
import sys
from pathlib import Path

import numpy as np

# name: (espeak-ng voice+variant, pitch 0-99, vocal-tract scale, words per minute). The scale resamples the speech
# as if it were recorded at rate x scale: formants and pitch move together, as between a smaller and a larger person,
# which makes the voices as far apart as different people are for the model (espeak-ng's own variants alone are much
# closer than real people). "cal" never enrolls: the stranger. "eve" never enrolls and is ann's near-twin (scored
# 0.86 against her): reported, not judged, because no voice model tells such voices apart; why it's not for security.
VOICES = {
    "ann": ("en-us+f2", 60, 1.12, 160),
    "dee": ("en+f4", 70, 1.22, 165),
    "finn": ("en+klatt2", 35, 0.82, 155),
    "hal": ("en+klatt4", 65, 1.15, 145),
    "cal": ("en+m7", 55, 1.0, 175),
    "eve": ("en-us+f3", 45, 1.05, 140),
}
STRANGER, TWIN = "cal", ("eve", "ann")
ENROLL = [
    "The quick brown fox jumps over the lazy dog.",
    "What's the weather going to be like tomorrow morning?",
    "Please send the shopping list to my phone.",
]
TEST = [
    "Send that to my phone, please.",
    "How long will it take to get to the school?",
    "Turn off the lights in the kitchen.",
    "Send the directions to my car.",
]


class Espeak:
    def __init__(self):
        import espeakng_loader as L
        self.lib = ctypes.CDLL(L.get_library_path())
        self.lib.espeak_Initialize.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        # espeak-ng keeps the data path in a short buffer and reads voices from it later: work from its directory
        os.chdir(os.path.dirname(L.get_data_path()))
        self.rate = self.lib.espeak_Initialize(1, 0, b"espeak-ng-data", 0)    # 1: AUDIO_OUTPUT_RETRIEVAL
        self.buf: list[np.ndarray] = []
        cb_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(ctypes.c_short), ctypes.c_int, ctypes.c_void_p)

        def cb(wav, n, _events):
            if n > 0:
                self.buf.append(np.ctypeslib.as_array(wav, shape=(n,)).copy())
            return 0
        self._cb = cb_type(cb)
        self.lib.espeak_SetSynthCallback(self._cb)

    def say(self, text: str, voice: str, pitch: int, wpm: int = 160) -> np.ndarray:
        self.buf = []
        if self.lib.espeak_SetVoiceByName(voice.encode()) != 0:
            raise SystemExit(f"espeak-ng has no voice {voice}")
        self.lib.espeak_SetParameter(1, wpm, 0)          # rate, words per minute
        self.lib.espeak_SetParameter(3, pitch, 0)        # pitch
        t = text.encode()
        self.lib.espeak_Synth(t, len(t) + 1, 0, 1, 0, 0, None, None)
        self.lib.espeak_Synchronize()
        return np.concatenate(self.buf).astype(np.float32) / 32768


def room(x: np.ndarray, rng: np.random.Generator, gain_db: float) -> np.ndarray:
    """A short decaying echo, some noise and a level, with 0.3 s of quiet on each side."""
    ir = np.zeros(1600, dtype=np.float32)
    ir[0] = 1.0
    taps = rng.integers(80, 1600, 6)
    ir[taps] = rng.uniform(0.05, 0.2, 6) * np.exp(-taps / 800)
    y = np.convolve(x, ir)[: len(x)]
    pad = np.zeros(4800, dtype=np.float32)
    y = np.concatenate([pad, y * 10 ** (gain_db / 20) * 0.5, pad])
    return (y + rng.normal(0, 0.003, len(y))).astype(np.float32)


def main(out: str) -> None:
    import soundfile as sf
    from scipy.signal import resample_poly
    d = Path(out).resolve()
    e = Espeak()
    rng = np.random.default_rng(14)
    d.mkdir(parents=True, exist_ok=True)
    manifest: dict = {"voices": {}, "enroll": ENROLL, "test": TEST, "made_by": "tools/make_speaker_fixtures.py"}
    for name, (voice, pitch, scale, wpm) in VOICES.items():
        files = {"enroll": [], "test": []}
        for kind, texts in (("enroll", ENROLL), ("test", TEST)):
            for i, text in enumerate(texts):
                x = e.say(text, voice, pitch, wpm)
                x = resample_poly(x, 16000, int(round(e.rate * scale))).astype(np.float32)
                y = room(x, rng, float(rng.uniform(-6, 3)))
                f = f"{name}-{kind}{i + 1}.flac"
                sf.write(d / f, np.clip(y, -1, 1), 16000, format="FLAC", subtype="PCM_16")
                files[kind].append(f)
        manifest["voices"][name] = {"espeak": voice, "pitch": pitch, "scale": scale, "wpm": wpm,
                                    "enrolled": name not in (STRANGER, TWIN[0]), **files}
        if name == TWIN[0]:
            manifest["voices"][name]["twin_of"] = TWIN[1]
    (d / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    print(f"wrote {sum(len(v['enroll']) + len(v['test']) for v in manifest['voices'].values())} files to {d}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "evals/speakers")
