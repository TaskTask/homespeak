# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Make the clips the Satellite1 firmware carries (esphome/components/homespeak/assets/*.nsnd), all 16 kHz mono
IMA ADPCM in .nsnd files:

- wake_soft, wake_bell, wake_low: the wake chimes, rendered from voice/sounds/wake.py's recipes (the same chimes the
  laptop and the Mac app play; tests/test_satellite1.py checks the files match the recipes).
- pairing_code, digit_0 .. digit_9: the spoken pairing code ("Homespeak pairing code:", then the digits). Made from
  WAV files spoken by Piper (https://github.com/OHF-Voice/piper1-gpl) with the en_US-libritts_r-medium voice
  (dataset: LibriTTS-R, CC BY 4.0; NOTICE). Only the audio is kept; nothing of Piper is in the firmware.

    python tools/satellite1/make_assets.py                      # the wake chimes only
    python tools/satellite1/make_assets.py --speech DIR         # and the speech, from DIR/code.wav, DIR/zero.wav ...

To speak the WAVs again (outside the repo, needs piper-tts and the voice files):
    for w in zero one two three four five six seven eight nine; do
      echo "$w." | piper -m en_US-libritts_r-medium.onnx -s 0 -f DIR/$w.wav; done
    echo "Homespeak pairing code:" | piper -m en_US-libritts_r-medium.onnx -s 0 -f DIR/code.wav
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

from homespeak.voice.sounds import nsnd, wake

RATE = 16000
ASSETS = Path(__file__).resolve().parents[2] / "esphome" / "components" / "homespeak" / "assets"
DIGITS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]


def wake_pcm(sound: str) -> np.ndarray:
    return np.round(wake.render(sound, RATE) * 32767).astype(np.int16)


def speech_pcm(path: Path, peak: float = 0.7) -> np.ndarray:
    """A spoken clip at 16 kHz, silence trimmed (with 20 ms kept each side), normalised to `peak`, faded at the ends."""
    x, rate = sf.read(path, dtype="float64", always_2d=True)
    x = x.mean(axis=1)
    if rate != RATE:
        g = np.gcd(rate, RATE)
        x = resample_poly(x, RATE // g, rate // g)
    loud = np.flatnonzero(np.abs(x) > 0.02 * np.abs(x).max())
    keep = int(0.02 * RATE)
    x = x[max(0, loud[0] - keep): loud[-1] + keep]
    x *= peak / np.abs(x).max()
    fade = min(len(x) // 4, int(0.01 * RATE))
    ramp = np.linspace(0.0, 1.0, fade)
    x[:fade] *= ramp
    x[-fade:] *= ramp[::-1]
    return np.round(x * 32767).astype(np.int16)


def write(name: str, pcm: np.ndarray) -> Path:
    ASSETS.mkdir(parents=True, exist_ok=True)
    p = ASSETS / f"{name}.nsnd"
    nsnd.write(p, name, pcm, RATE, loop=False)
    return p


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--speech", type=Path, help="a directory with code.wav and zero.wav ... nine.wav")
    a = ap.parse_args()
    for sound in wake.SOUNDS:
        print(write(f"wake_{sound}", wake_pcm(sound)))
    if a.speech:
        print(write("pairing_code", speech_pcm(a.speech / "code.wav")))
        for i, w in enumerate(DIGITS):
            print(write(f"digit_{i}", speech_pcm(a.speech / f"{w}.wav")))


if __name__ == "__main__":
    main()
