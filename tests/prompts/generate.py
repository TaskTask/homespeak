#!/usr/bin/env python3
# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Make the prompt WAVs (16 kHz mono) listed in prompts.yaml. Free local TTS only.

espeak voices need `espeak-ng`. Piper voices need piper-tts (PIPER_PYTHON, default ~/.cache/piper-venv/bin/python)
and the .onnx voice files (PIPER_VOICES, default ~/.cache/piper-voices; from huggingface.co/rhasspy/piper-voices).

    .venv/bin/python tests/prompts/generate.py            # the missing ones
    .venv/bin/python tests/prompts/generate.py --force ID ...
"""
from __future__ import annotations

import argparse
import os
import subprocess
import tempfile
import wave
from pathlib import Path

import numpy as np
import yaml
from scipy.signal import resample_poly

HERE = Path(__file__).parent


def synth(text: str, voice: dict, out: str) -> None:
    if voice["engine"] == "espeak":
        subprocess.run(["espeak-ng", "-v", voice["name"], "-s", str(voice.get("speed", 150)),
                        "-p", str(voice.get("pitch", 50)), "-w", out, text], check=True)
        return
    python = os.environ.get("PIPER_PYTHON", str(Path.home() / ".cache/piper-venv/bin/python"))
    voices = Path(os.environ.get("PIPER_VOICES", Path.home() / ".cache/piper-voices"))
    subprocess.run([python, "-m", "piper", "-m", str(voices / f"{voice['name']}.onnx"),
                    "--length-scale", str(voice.get("speed", 1.0)), "-f", out, "--", text], check=True)


def to_16k(src: str, dst: Path) -> None:
    with wave.open(src) as w:
        rate = w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float64)
    y = resample_poly(x, 16000, rate)
    peak = np.abs(y).max() or 1.0
    y = (y * (0.7 * 32767 / peak)).astype(np.int16)       # same peak for every voice
    with wave.open(str(dst), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(y.tobytes())


def make(text: str, voice: dict, dst: Path) -> None:
    with tempfile.NamedTemporaryFile(suffix=".wav") as tmp:
        synth(text, voice, tmp.name)
        to_16k(tmp.name, dst)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("ids", nargs="*")
    p.add_argument("--force", action="store_true")
    a = p.parse_args()
    for pr in yaml.safe_load((HERE / "prompts.yaml").read_text())["prompts"]:
        dst = HERE / f"{pr['id']}.wav"
        if (a.ids and pr["id"] not in a.ids) or (dst.exists() and not a.force) or "at_offset" in pr:
            continue          # at_offset prompts name a clock time: run.py makes their WAV when it runs
        make(pr.get("say") or pr["heard"][0], pr["voice"], dst)
        print("wrote", dst.name)


if __name__ == "__main__":
    main()
