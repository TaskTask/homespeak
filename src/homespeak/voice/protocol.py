# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Device <-> server wire format. See docs/protocol.md."""
from __future__ import annotations

import json
import struct
from dataclasses import dataclass
from typing import Any

KIND_MIC = 0x01
KIND_SPEAKER = 0x02

SAMPLE_RATE = 16000
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000      # 320
FRAME_BYTES = FRAME_SAMPLES * 2                     # 640
HEADER = struct.Struct("<BBH")

# Protocol version (docs/protocol.md, "Versions"). The major changes only when an old peer would misread the new one;
# adding a message or a field is a minor change (unknown `t` values and fields are ignored by both sides).
PROTO_MAJOR = 1
PROTO_MINOR = 14  # 1.1: the screen's mute.set; 1.2: the wake sound, min_wake_score and `config`; 1.3: hello's
                  # `board` and `variant` (firmware updates); 1.4: the wake pre-roll (`pre_ms`, turn-0 mic frames);
                  # 1.5: the screen's notice, notice.close and notice.ack (alerts); 1.6: show / hide a built-in
                  # view (the timers) and the screen's `view{name, on}`; 1.7: a voice device's caps.notices (alerts
                  # and `doorbell` for its LED ring); 1.8: sound.fetch's full `sha256`, and its URL must be on the
                  # link's own origin (#26); 1.9: music on the device (caps.media, media.play/pause/resume/stop/
                  # volume, media.state); 1.10: the device's `diag` message (its health while linked) and
                  # diag's heap_largest (#166); 1.11: hello's caps.screen{w, h, touch}, caps.ota and caps.timers (what
                  # the device can do, core/capabilities.py, D124); 1.12: the notice's show: banner and show_s
                  # (a banner alert, #185); 1.13: diag's drop (why the last link ended) and heap_min_during
                  # (what was going on at internal RAM's low point), and the diag message's music_started and
                  # music_stopped; 1.14: the device's turn_end says `by` (stop_word, button), what ended it
PROTO = {"major": PROTO_MAJOR, "minor": PROTO_MINOR}

# WebSocket close codes the server uses to refuse a link after the upgrade (4000-4999 are for applications).
CLOSE_PROTO = 4001          # the device speaks another protocol major
CLOSE_HELLO_FIRST = 4002    # something other than hello came first
CLOSE_BAD_FRAME = 4003      # a mic frame that isn't 640 bytes of PCM
CLOSE_TAKEN_OVER = 4005     # a newer link for the same device name took over (#24)


class ProtocolError(ValueError):
    pass


class Refused(Exception):
    """The peer broke the protocol in a way that ends the link: close it with `code` and `reason` (at most 123
    bytes, the WebSocket limit), so the device can show or log why."""

    def __init__(self, code: int, reason: str):
        super().__init__(reason)
        self.code = code
        self.reason = reason.encode()[:123].decode(errors="ignore")


def check_proto(m: dict[str, Any]) -> tuple[int, int] | None:
    """The peer's (major, minor) from a hello's `proto`, None when it has none (a client from before versions,
    taken as 1.0). Raises Refused on a major other than ours or a malformed field."""
    p = m.get("proto")
    if p is None:
        return None
    try:
        major, minor = int(p["major"]), int(p.get("minor", 0))
    except (TypeError, KeyError, ValueError):
        raise Refused(CLOSE_PROTO, f"bad proto {json.dumps(p)[:60]}; want {{\"major\":{PROTO_MAJOR},\"minor\":N}}")
    if major != PROTO_MAJOR:
        raise Refused(CLOSE_PROTO, f"protocol {major}.{minor} not supported; server speaks "
                                   f"{PROTO_MAJOR}.{PROTO_MINOR}")
    return major, minor


@dataclass(frozen=True)
class AudioFrame:
    kind: int
    turn: int          # low 8 bits of the turn number
    seq: int
    pcm: bytes


def pack_audio(kind: int, turn: int, seq: int, pcm: bytes) -> bytes:
    return HEADER.pack(kind & 0xFF, turn & 0xFF, seq & 0xFFFF) + pcm


def unpack_audio(data: bytes) -> AudioFrame:
    if len(data) < HEADER.size:
        raise ProtocolError("audio frame shorter than its header")
    kind, turn, seq = HEADER.unpack_from(data)
    if kind not in (KIND_MIC, KIND_SPEAKER):
        raise ProtocolError(f"unknown audio kind {kind:#x}")
    pcm = data[HEADER.size:]
    if len(pcm) % 2:
        raise ProtocolError("odd PCM length")
    return AudioFrame(kind, turn, seq, pcm)


def msg(t: str, **fields: Any) -> str:
    return json.dumps({"t": t, **fields}, separators=(",", ":"))


def parse(text: str) -> dict[str, Any]:
    try:
        m = json.loads(text)
    except json.JSONDecodeError as e:
        raise ProtocolError(f"bad JSON: {e}") from e
    if not isinstance(m, dict) or not isinstance(m.get("t"), str):
        raise ProtocolError("message needs a string 't'")
    return m


def frames(pcm: bytes, size: int = FRAME_BYTES):
    """Split PCM into fixed-size frames; the last one is zero-padded."""
    for i in range(0, len(pcm), size):
        chunk = pcm[i:i + size]
        if len(chunk) < size:
            chunk = chunk + b"\x00" * (size - len(chunk))
        yield chunk
