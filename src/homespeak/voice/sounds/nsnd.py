# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The .nsnd file: a 64-byte header, then IMA ADPCM blocks. The loop point is the end of the file.

  0  4  magic "NSND"
  4  2  format version (1)
  6  2  codec (1 = IMA ADPCM, blocks of 512 bytes / 1017 samples)
  8  4  sample rate
 12  4  sample count
 16  4  CRC32 of the data
 20  2  block bytes (512)
 22  1  channels (1)
 23  1  flags (bit 0: loop)
 24  8  reserved (0)
 32 32  id, UTF-8, zero padded
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import adpcm

MAGIC = b"NSND"
HEADER = struct.Struct("<4sHHIIIHBB8s32s")
assert HEADER.size == 64
CODEC_IMA = 1


class NsndError(ValueError):
    pass


@dataclass
class NsndHeader:
    version: int
    codec: int
    rate: int
    samples: int
    crc: int
    block_bytes: int
    channels: int
    flags: int
    id: str


def write(path: str | Path, sid: str, samples: np.ndarray, rate: int, loop: bool = True) -> bytes:
    data = adpcm.encode(samples)
    head = HEADER.pack(MAGIC, 1, CODEC_IMA, rate, len(samples), zlib.crc32(data), adpcm.BLOCK_BYTES, 1,
                       1 if loop else 0, b"\0" * 8, sid.encode()[:32].ljust(32, b"\0"))
    blob = head + data
    Path(path).write_bytes(blob)
    return blob


def read_header(blob: bytes) -> NsndHeader:
    if len(blob) < 64:
        raise NsndError("too short")
    magic, ver, codec, rate, n, crc, bb, ch, flags, _, sid = HEADER.unpack_from(blob)
    if magic != MAGIC:
        raise NsndError("not an .nsnd file")
    if ver != 1 or codec != CODEC_IMA or ch != 1:
        raise NsndError(f"unsupported version {ver} codec {codec} channels {ch}")
    return NsndHeader(ver, codec, rate, n, crc, bb, ch, flags, sid.rstrip(b"\0").decode())


def read(path: str | Path, verify: bool = True) -> tuple[NsndHeader, np.ndarray]:
    blob = Path(path).read_bytes()
    h = read_header(blob)
    data = blob[64:]
    if verify and zlib.crc32(data) != h.crc:
        raise NsndError("CRC mismatch")
    return h, adpcm.decode(data, h.samples)


def read_nsnd_pcm(path: str | Path) -> tuple[bytes, int]:
    h, s = read(path)
    return s.astype("<i2").tobytes(), h.rate
