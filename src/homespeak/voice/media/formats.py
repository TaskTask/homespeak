# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A device's `caps.media` (hello, protocol 1.9) and the stream format the server picks for it.

caps.media = {formats: [flac|mp3|aac|wav, ...], rates: [Hz, ...], channels: 1|2, buffer_s, max_kbps?}. A device that
can't play music sends no `media` at all. The device lists formats in its own order of preference; the server takes
FLAC (16-bit, 48 kHz when the device takes 48 kHz, so the Satellite1's mixer needn't resample) when the link and the
board can carry it, and MP3 320 kbit/s otherwise: on a weak link (`max_kbps` below what FLAC needs, a weak signal or
Wi-Fi drops in the hello's `diag`) or a board short of memory (internal heap low in `diag`, or a small buffer).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

FORMATS = ("flac", "mp3", "aac", "wav")
RATES = (8000, 11025, 16000, 22050, 24000, 32000, 44100, 48000, 88200, 96000)
MP3_KBPS = 320
FLAC_KBPS = 1100            # 16-bit 48 kHz stereo FLAC of music, at the top of its usual range (mono: about half)
MIN_FLAC_BUFFER_S = 4.0     # seconds of buffer FLAC needs to ride out a 2.4 GHz Wi-Fi gap
WEAK_RSSI = -75             # dBm: a weaker signal than this is a weak link
MAX_DROPS = 3               # Wi-Fi drops since boot (diag) that make a link weak
LOW_HEAP = 24 * 1024        # internal heap (diag heap_free, bytes) below which a board gets the lighter stream


@dataclass(frozen=True)
class MediaCaps:
    formats: tuple[str, ...]
    rates: tuple[int, ...]
    channels: int = 2
    buffer_s: float = 0.0
    max_kbps: int | None = None


@dataclass(frozen=True)
class Format:
    codec: str              # flac | mp3 | aac | wav
    rate: int               # Hz
    channels: int
    bits: int = 16
    kbps: int | None = None   # for lossy codecs
    why: str = ""             # why this one, for the log and the Devices page

    def as_msg(self) -> dict[str, Any]:
        return {"format": self.codec, "rate": self.rate, "channels": self.channels,
                **({"kbps": self.kbps} if self.kbps else {})}

    @property
    def content_type(self) -> str:
        return {"flac": "audio/flac", "mp3": "audio/mpeg", "aac": "audio/aac", "wav": "audio/wav"}[self.codec]


def parse_media_caps(value: Any) -> MediaCaps | None:
    """caps.media from a hello, checked; None for a device that can't play music (no `media`, or nothing usable)."""
    if not isinstance(value, dict):
        return None
    fmts = value.get("formats")
    formats = tuple(dict.fromkeys(f for f in fmts if isinstance(f, str) and f in FORMATS)) if isinstance(fmts, list) \
        else ()
    if not formats:
        return None
    rs = value.get("rates")
    rates = tuple(sorted({int(r) for r in rs if isinstance(r, int) and not isinstance(r, bool) and r in RATES})) \
        if isinstance(rs, list) else ()
    ch = value.get("channels")
    channels = ch if ch in (1, 2) and not isinstance(ch, bool) else 2
    b = value.get("buffer_s")
    buffer_s = float(b) if isinstance(b, (int, float)) and not isinstance(b, bool) and 0 <= b <= 600 else 0.0
    k = value.get("max_kbps")
    max_kbps = int(k) if isinstance(k, (int, float)) and not isinstance(k, bool) and 16 <= k <= 100000 else None
    return MediaCaps(formats, rates or (44100, 48000), channels, buffer_s, max_kbps)


def weak(caps: MediaCaps, diag: dict[str, Any] | None) -> str:
    """Why the link or board can't carry FLAC ('' if it can)."""
    d = diag or {}
    flac_kbps = FLAC_KBPS if caps.channels == 2 else FLAC_KBPS // 2
    if caps.max_kbps is not None and caps.max_kbps < flac_kbps:
        return f"max_kbps {caps.max_kbps}"
    if caps.buffer_s < MIN_FLAC_BUFFER_S:
        return f"buffer {caps.buffer_s:g} s"
    if isinstance(d.get("rssi"), int) and d["rssi"] < WEAK_RSSI:
        return f"Wi-Fi {d['rssi']} dBm"
    if isinstance(d.get("wifi_drops"), int) and d["wifi_drops"] >= MAX_DROPS:
        return f"{d['wifi_drops']} Wi-Fi drops"
    if isinstance(d.get("heap_free"), int) and d["heap_free"] < LOW_HEAP:
        return f"heap {d['heap_free'] // 1024} kB"
    return ""


def _rate(caps: MediaCaps) -> int:
    return 48000 if 48000 in caps.rates else 44100 if 44100 in caps.rates else max(caps.rates)


def choose(caps: MediaCaps, diag: dict[str, Any] | None = None, codecs: tuple[str, ...] = FORMATS) -> Format | None:
    """The format for this device: FLAC 16-bit 48 kHz when it can carry it, MP3 320 on a weak link or a short board,
    else the first lossy or lossless one it lists. `codecs`: what the music source can make (Music Assistant's
    Sendspin makes FLAC and PCM, so no MP3: a weak link then gets FLAC too, the lightest it has). None if the device
    lists nothing the server can send."""
    caps = MediaCaps(tuple(f for f in caps.formats if f in codecs), caps.rates, caps.channels, caps.buffer_s,
                     caps.max_kbps)
    why = weak(caps, diag)
    rate = _rate(caps)
    if "flac" in caps.formats and not why:
        return Format("flac", rate, caps.channels, 16, None, "flac: the link and the board carry it")
    if "mp3" in caps.formats and (caps.max_kbps is None or caps.max_kbps >= MP3_KBPS):
        return Format("mp3", rate, caps.channels, 16, MP3_KBPS, f"mp3: {why}" if why else "mp3: no flac")
    if "aac" in caps.formats:
        kbps = min(256, caps.max_kbps or 256)
        return Format("aac", rate, caps.channels, 16, kbps, f"aac: {why or 'no flac or mp3'}")
    if "mp3" in caps.formats:
        return Format("mp3", rate, caps.channels, 16, max(64, min(MP3_KBPS, caps.max_kbps or MP3_KBPS)),
                      f"mp3 at the device's max_kbps: {why}")
    if "flac" in caps.formats:
        return Format("flac", rate, caps.channels, 16, None, f"flac, the only one it takes ({why})")
    if "wav" in caps.formats:
        return Format("wav", rate, caps.channels, 16, None, "wav, the only one it takes")
    return None
