# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""IMA ADPCM, mono, in independent blocks (so playback can restart at the loop point and a bad block can't poison
the rest). Block = 4-byte header (int16 first sample, uint8 step index, 0) + nibbles, low nibble first.
The firmware's decoder (src/core/adpcm.* in homespeak-hardware) must match this file bit for bit."""
from __future__ import annotations

import struct

import numpy as np

STEPS = [7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97,
         107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
         876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871,
         5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623,
         27086, 29794, 32767]
INDEX = [-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8]
BLOCK_BYTES = 512
BLOCK_SAMPLES = 1 + (BLOCK_BYTES - 4) * 2       # 1017: the header sample plus two per data byte


def _step(code: int, pred: int, idx: int) -> tuple[int, int]:
    step = STEPS[idx]
    diff = step >> 3
    if code & 1:
        diff += step >> 2
    if code & 2:
        diff += step >> 1
    if code & 4:
        diff += step
    pred = pred - diff if code & 8 else pred + diff
    pred = -32768 if pred < -32768 else 32767 if pred > 32767 else pred
    idx = min(88, max(0, idx + INDEX[code]))
    return pred, idx


def encode(samples: np.ndarray) -> bytes:
    """int16 samples -> blocks. The last block is zero-padded to a whole number of samples (count kept elsewhere)."""
    s = np.asarray(samples, dtype=np.int16).tolist()
    out = bytearray()
    idx = 0
    for b in range(0, len(s), BLOCK_SAMPLES):
        blk = s[b:b + BLOCK_SAMPLES]
        blk += [blk[-1] if blk else 0] * (BLOCK_SAMPLES - len(blk))
        pred = blk[0]
        out += struct.pack("<hBB", pred, idx, 0)
        nib = []
        for x in blk[1:]:
            step = STEPS[idx]
            diff = x - pred
            code = 0
            if diff < 0:
                code = 8
                diff = -diff
            if diff >= step:
                code |= 4
                diff -= step
            if diff >= step >> 1:
                code |= 2
                diff -= step >> 1
            if diff >= step >> 2:
                code |= 1
            pred, idx = _step(code, pred, idx)
            nib.append(code)
        for i in range(0, len(nib), 2):
            out.append(nib[i] | (nib[i + 1] << 4))
    return bytes(out)


def decode(data: bytes, count: int | None = None) -> np.ndarray:
    out: list[int] = []
    for b in range(0, len(data), BLOCK_BYTES):
        blk = data[b:b + BLOCK_BYTES]
        if len(blk) < 4:
            break
        pred, idx, _ = struct.unpack_from("<hBB", blk)
        idx = min(88, idx)
        out.append(pred)
        for byte in blk[4:]:
            for code in (byte & 0x0F, byte >> 4):
                pred, idx = _step(code, pred, idx)
                out.append(pred)
    a = np.array(out, dtype=np.int16)
    return a[:count] if count is not None else a
