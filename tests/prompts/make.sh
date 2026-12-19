#!/bin/sh
# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
# Make a spoken test prompt (16 kHz mono WAV) with espeak-ng.
# usage: tests/prompts/make.sh NAME "Text to say"
# Needs espeak-ng, and numpy and scipy (the [laptop] extra).
set -eu
[ $# -eq 2 ] || { echo 'usage: make.sh NAME "Text to say"' >&2; exit 2; }
dir=$(dirname "$0")
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
espeak-ng -v en-us -s 150 -w "$tmp" "$2"
python3 - "$tmp" "$dir/$1.wav" <<'PY'
import sys, wave
import numpy as np
from scipy.signal import resample_poly
src = wave.open(sys.argv[1])
x = np.frombuffer(src.readframes(src.getnframes()), dtype=np.int16).astype(np.float64)
y = np.clip(resample_poly(x, 16000, src.getframerate()), -32768, 32767).astype(np.int16)
out = wave.open(sys.argv[2], "wb")
out.setnchannels(1)
out.setsampwidth(2)
out.setframerate(16000)
out.writeframes(y.tobytes())
PY
echo "wrote $dir/$1.wav"
