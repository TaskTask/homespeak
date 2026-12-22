# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The laptop satellite: speaks the device protocol (docs/protocol.md) so a laptop with a USB mic (the ReSpeaker
Lite) stands in for the nightstand's voice board.

Push-to-talk is Enter in the terminal (or a local openWakeWord model if installed). The mic is read at 16 kHz;
replies, sleep sounds and timer rings play through a separately chosen output device. The protocol logic lives
in Satellite, which takes plain callables for audio so it can be tested without a sound card."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiohttp
import numpy as np

from .. import protocol
from ..protocol import FRAME_BYTES, KIND_MIC, KIND_SPEAKER, SAMPLE_RATE
from ..sounds import nsnd
from ..sounds.catalog import DEFAULT_VOLUME, Catalog
from . import pair
from .mixer import ALARM_RING_MAX_S, RING_MAX_S, Mixer, seamless

log = logging.getLogger("laptop")
FW = "laptop-0.3"
GENERATED_SECONDS = 40.0
MAX_SOUND_BYTES = 4 << 20
SOUND_ID = re.compile(r"^[a-z0-9_-]{1,32}$")


def resample_f32(x: np.ndarray, src: int, dst: int) -> np.ndarray:
    if src == dst or not len(x):
        return x.astype(np.float32)
    try:
        from math import gcd

        from scipy.signal import resample_poly
        g = gcd(src, dst)
        return resample_poly(x, dst // g, src // g).astype(np.float32)
    except ImportError:
        n = int(round(len(x) * dst / src))
        return np.interp(np.arange(n) * src / dst, np.arange(len(x)), x).astype(np.float32)


def check_header(h: nsnd.NsndHeader, size: int) -> None:
    if not 8000 <= h.rate <= 48000 or h.samples <= 0 or h.samples > (size - 64) * 2:
        raise ValueError(f"implausible .nsnd header: rate {h.rate}, {h.samples} samples, {size} bytes")


async def read_capped(content: Any, limit: int) -> bytes:
    """Read a whole response body. One read() only returns what has arrived so far."""
    blob = bytearray()
    while chunk := await content.read(1 << 16):
        blob += chunk
        if len(blob) > limit:
            raise ValueError("sound file too big")
    return bytes(blob)


ECHO_TAIL_S = 0.5      # output latency plus room echo after the last reply sample
# The wake sound plays on the laptop's own speakers with no echo cancellation. The wake word is not listened for from
# the chime's start until this long after its end (output latency plus room echo). The mic is NOT silenced for it by
# default: silencing it (--wake-sound-gate) cost the first word when someone says the request in one breath (Dec 17,
# "hey jarvis, what time is it" was heard as "Bye, visit."), while the chime is short, tonal and above most speech.
CHIME_TAIL_S = 0.2
PRE_ROLL_S = 1.5       # the mic audio kept while idle, sent with a wake (#82, protocol 1.4)
WAKING_S = 3.0         # a wake's audio stops if no turn_start or turn_reject comes by then
CHIME_REPEAT_S = 1.5   # one chime per wake: a second wake sent before the turn opens doesn't chime again


class SoundStore:
    """Sleep sounds held locally: downloaded .nsnd files in a cache dir, and generated recipes from sounds.yaml."""

    def __init__(self, cache: Path, catalog: Catalog | None, rate: int):
        self.cache = Path(cache)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.catalog = catalog
        self.rate = rate
        self._loops: dict[str, np.ndarray] = {}

    def held(self) -> list[dict[str, str]]:
        out = []
        for p in sorted(self.cache.glob("*.nsnd")):
            out.append({"id": p.stem, "hash": hashlib.sha256(p.read_bytes()).hexdigest()[:16]})
        return out

    def generated(self) -> list[str]:
        if not self.catalog:
            return []
        try:
            import scipy  # noqa: F401
        except ImportError:
            return []
        return [s.id for s in self.catalog.sounds.values() if s.kind == "generated"]

    def save(self, sid: str, blob: bytes, want_hash: str | None, want_sha256: str | None = None) -> None:
        """Keep a downloaded .nsnd only if it is the file the server named: the full SHA-256 (`sha256`, 1.8) when
        sent, else the 16-hex `hash` of an older server. A sound.fetch with neither is refused."""
        if not SOUND_ID.match(sid or ""):
            raise ValueError(f"bad sound id {sid!r}")
        if len(blob) > MAX_SOUND_BYTES:
            raise ValueError(f"{sid}: {len(blob)} bytes is too big")
        h = hashlib.sha256(blob).hexdigest()
        if want_sha256:
            if h != want_sha256.lower():
                raise ValueError(f"sha256 mismatch for {sid}: {h} != {want_sha256}")
        elif want_hash:
            if h[:16] != want_hash.lower():
                raise ValueError(f"hash mismatch for {sid}: {h[:16]} != {want_hash}")
        else:
            raise ValueError(f"{sid}: sound.fetch without a hash")
        check_header(nsnd.read_header(blob), len(blob))
        tmp = self.cache / f".{sid}.part"
        tmp.write_bytes(blob)
        tmp.replace(self.cache / f"{sid}.nsnd")
        self._loops.pop(sid, None)

    def loop(self, sid: str) -> np.ndarray | None:
        if not SOUND_ID.match(sid or ""):
            return None
        if sid in self._loops:
            return self._loops[sid]
        p = self.cache / f"{sid}.nsnd"
        x: np.ndarray | None = None
        if p.exists():
            h, s = nsnd.read(p)
            check_header(h, p.stat().st_size)
            x = resample_f32(s.astype(np.float32) / 32768.0, h.rate, self.rate)
        elif self.catalog and sid in self.catalog.sounds and self.catalog.sounds[sid].kind == "generated" \
                and sid in self.generated():
            from ..sounds.generate import recipe
            x = seamless(recipe(self.catalog.sounds[sid].recipe, GENERATED_SECONDS, rate=self.rate).astype(np.float32),
                         self.rate)
        if x is not None:
            self._loops[sid] = x
        return x


class Satellite:
    """Protocol state machine. `send_text`/`send_bytes` go to the server; `fetch(url)` returns bytes."""

    def __init__(self, mixer: Mixer, sounds: SoundStore, send_text: Callable[[str], Awaitable[None]],
                 send_bytes: Callable[[bytes], Awaitable[None]], fetch: Callable[[str], Awaitable[bytes]],
                 wake_words: list[str] | None = None, now: Callable[[], float] = time.time):
        self.mixer = mixer
        self.sounds = sounds
        self.send_text = send_text
        self.send_bytes = send_bytes
        self.fetch = fetch
        self.wake_words = wake_words or []
        self.now = now
        self.turn: int | None = None
        self.phase = "idle"
        self._audio_logged = ""
        self._deaf_until = 0.0
        self._chime_until = 0.0             # the wake word isn't listened for until then
        self.gate_chime = False              # also send silence while the chime plays (--wake-sound-gate)
        self.mic_seq = 0
        self._pre: deque[bytes] = deque(maxlen=int(PRE_ROLL_S * SAMPLE_RATE * 2 / FRAME_BYTES))  # 20 ms frames
        self._pre_tail = b""                 # less than a frame, waiting for the rest
        self._streaming_until = 0.0          # a wake's audio goes out as turn 0 until then (or turn_start)
        # one ordered outbox for the wake message and mic frames: the pre-roll can't be overtaken by live audio
        # while the socket is slow. A frame's turn number is fixed when it is queued (0 for the wake's audio, as the
        # ESP32 does per flush): a turn_start that comes during a slow flush doesn't relabel the rest of the
        # pre-roll, which the hub must still see as turn 0 to cut the wake word from it and check it
        self._outbox: deque[tuple[int, bytes] | tuple[str, dict[str, Any]]] = deque()
        self._out_lock = asyncio.Lock()
        self.follow_up_s = 5.0
        self.clock_offset = 0.0          # server_time - local time
        self.timers: dict[str, dict[str, Any]] = {}
        self.rung: set[str] = set()          # timers this client has rung
        self.silenced: set[str] = set()      # ... and stopped with the talk button
        self.mute = False
        self.min_wake_score = 0.0            # the server's floor (config.min_wake_score)
        self.wake_sound: dict[str, Any] = {"sound": "off", "volume": 0}   # from config; off until the server says
        self._chimes: dict[str, np.ndarray] = {}
        self._chimed_at = -1e9
        self._last_state: tuple | None = None
        self.on_phase: Callable[[str], None] | None = None

    async def send(self, t: str, **fields: Any) -> None:
        await self.send_text(protocol.msg(t, **fields))

    def sound_state(self) -> dict[str, Any]:
        m = self.mixer
        return {"playing": m.playing, "sound": m.sound_id, "volume": m.volume,
                "ends_at": (m.ends_at + self.clock_offset) if m.ends_at else None}

    async def hello(self) -> None:
        await self.send("hello", proto=protocol.PROTO, fw=FW, mute=self.mute, caps={
            "wake_words": self.wake_words, "sounds": self.sounds.held(), "generated": self.sounds.generated(),
            "speaker": True, "aec": False, "preroll": True}, sound=self.sound_state())

    async def report_sound(self, force: bool = False) -> None:
        st = self.sound_state()
        key = (st["playing"], st["sound"], st["volume"], st["ends_at"])
        if force or key != self._last_state:
            self._last_state = key
            await self.send("sound.state", **st)

    def _set_phase(self, phase: str) -> None:
        self.phase = phase
        self._audio_logged = ""
        self.mixer.set_duck(phase != "idle")
        # the ring sounds while idle or while an alert turn waits for "stop"; it holds while someone talks
        self.mixer.hold_ring(phase not in ("idle", "alert"))
        if self.on_phase:
            self.on_phase(phase)

    # ---- local events ----
    def ringing_ids(self) -> list[str]:
        return [tid for tid in self.timers if tid in self.rung and tid not in self.silenced]

    async def stop_alert(self) -> None:
        """The talk button while a timer rings: silence it here and tell the server."""
        ids = self.ringing_ids()
        self.mixer.stop_ring()
        self.silenced |= set(ids)
        log.info("ring stopped (button)")
        await self.send("timer.stop", ids=ids)

    async def wake(self, word: str = "push_to_talk", score: float = 1.0) -> None:
        if self.mixer.ringing or self.ringing_ids():
            await self.stop_alert()
            return
        if self.turn is None and not self.mute:
            self.chime(score)
            # the pre-roll (1.4): the last 1.5 s of mic audio (the wake word and what was said straight after it)
            # follows as turn 0, then the live mic, until the server opens the turn or gives it to another device.
            # Push-to-talk sends nothing from before the press; a second wake while streaming no second pre-roll.
            flush = self.now() >= self._streaming_until
            pre = list(self._pre) if flush and word != "push_to_talk" else []
            extra = {"pre_ms": len(pre) * 20} if flush else {}
            self._outbox.append(("wake", {"word": word, "score": score, "at": int(self.now() * 1000), **extra}))
            if flush:
                self._pre.clear()
                self._pre_tail = b""
                self.mic_seq = 0
                self._streaming_until = self.now() + WAKING_S
                self._outbox.extend((0, f) for f in pre)
            await self._flush()

    def chime(self, score: float) -> bool:
        """Play the wake sound now, before the server answers: only for a wake this device accepted (its threshold
        and patience) that also meets the server's floor, so a wake the server would ignore stays silent. Nothing
        else is played if the server then gives the turn to another device. Returns whether it played."""
        ws = self.wake_sound
        sid, vol = ws.get("sound") or "off", int(ws.get("volume") or 0)
        if sid == "off" or vol <= 0 or score < self.min_wake_score:
            return False
        if self.now() - self._chimed_at < CHIME_REPEAT_S:
            return False
        from ..sounds import wake as wake_sounds
        if sid not in self._chimes:
            if sid not in wake_sounds.SOUNDS:
                log.warning("unknown wake sound %r; not played", sid)
                return False
            self._chimes[sid] = resample_f32(wake_sounds.render(sid), wake_sounds.RATE, self.mixer.rate)
        length = self.mixer.chime(self._chimes[sid], vol)
        self._chimed_at = self.now()
        self._chime_until = self.now() + length + CHIME_TAIL_S
        if self.gate_chime:
            self._deaf_until = max(self._deaf_until, self._chime_until)
        return True

    def chime_guard(self) -> bool:
        """The chime (or its echo) may be in the mic now: don't listen for the wake word."""
        return self.mixer.chime_audible() or self.now() < self._chime_until

    async def cancel(self) -> None:
        if self.turn is not None:
            await self.send("turn_end", turn=self.turn, reason="cancelled")
            self.mixer.clear_speech()
            self._end()

    def _end(self) -> None:
        self.turn = None
        self._streaming_until = 0.0
        self._pre.clear()                    # nothing of the turn is sent with the next wake
        self._pre_tail = b""
        self._outbox = deque(m for m in self._outbox if isinstance(m[0], str))   # nor still queued of it
        self._set_phase("idle")

    async def _flush(self) -> None:
        """Send the outbox in order. A frame still queued when its turn ended (turn_reject, mute) is dropped."""
        async with self._out_lock:
            while self._outbox:
                item = self._outbox.popleft()
                if isinstance(item[0], str):
                    await self.send(item[0], **item[1])
                    continue
                turn, frame = item
                # a frame of a turn that has ended (turn_reject, timeout, mute) is dropped
                live = self.turn is not None or self.now() < self._streaming_until if turn == 0 else turn == self.turn
                if live:
                    self.mic_seq = (self.mic_seq + 1) & 0xFFFF
                    await self.send_bytes(protocol.pack_audio(KIND_MIC, turn, self.mic_seq, frame))

    async def mic(self, pcm: bytes) -> None:
        """16 kHz mono s16le, any length; sent in 20 ms frames while a turn is open or a wake's audio streams
        (as turn 0), kept in the pre-roll ring otherwise."""
        if self.mute:
            self._pre.clear()
            return
        # No echo cancellation here (the reply plays on the laptop's own speakers), so send silence while a
        # reply is playing and just after, or the server hears itself and answers.
        # The same while a timer-ring burst sounds: the alert has quiet gaps, and "stop" is heard in those.
        if self.mixer.speech_pending() > 0 or self.mixer.ring_audible():
            self._deaf_until = max(self._deaf_until, self.now() + ECHO_TAIL_S)
        if self.gate_chime and self.mixer.chime_audible():
            self._deaf_until = max(self._deaf_until, self.now() + CHIME_TAIL_S)
        if self.now() < self._deaf_until:
            pcm = bytes(len(pcm))
        if self.turn is None and self.now() >= self._streaming_until:
            buf = self._pre_tail + pcm
            n = len(buf) - len(buf) % FRAME_BYTES
            for i in range(0, n, FRAME_BYTES):
                self._pre.append(buf[i:i + FRAME_BYTES])
            self._pre_tail = buf[n:]
            return
        turn = 0 if self.turn is None else self.turn
        self._outbox.extend((turn, f) for f in protocol.frames(pcm, FRAME_BYTES))
        await self._flush()

    async def tick(self) -> None:
        """Once a second: ring due timers, report sound changes (fades, sleep timer)."""
        now = self.now() + self.clock_offset
        for tid, t in list(self.timers.items()):
            due = t.get("ringing") or t["ends_at"] <= now
            alarm = t.get("kind") == "alarm"
            cap = ALARM_RING_MAX_S if alarm else RING_MAX_S
            if tid not in self.rung and due and now - t["ends_at"] < cap:
                self.rung.add(tid)
                log.info("%s %s rang", "alarm" if alarm else "timer", t.get("name") or t.get("label") or tid)
                self.mixer.ring(max(5.0, cap - (now - t["ends_at"])), "alarm" if alarm else "timer")
                await self.send("timer.rang", id=tid)
        await self.report_sound()

    # ---- from the server ----
    async def on_text(self, m: dict[str, Any]) -> None:
        try:
            await self._on_text(m)
        except Exception as e:  # noqa: BLE001
            log.warning("error handling %s: %s", m.get("t"), e)

    async def _on_text(self, m: dict[str, Any]) -> None:
        t = m["t"]
        if t == "welcome":
            sp = m.get("proto") or {}
            if sp and sp.get("major") != protocol.PROTO_MAJOR:
                log.error("the server speaks protocol %s.%s, this client %d.%d", sp.get("major"), sp.get("minor"),
                          protocol.PROTO_MAJOR, protocol.PROTO_MINOR)
            self.clock_offset = float(m.get("server_time", self.now())) - self.now()
            self._config(m.get("config") or {})
            self._timers(m.get("timers") or [])
            if self.silenced:           # stopped here while the server couldn't hear about it
                await self.send("timer.stop", ids=sorted(self.silenced))
        elif t == "config":
            self._config(m.get("config") or {})
        elif t == "turn_start":
            self.turn = int(m["turn"])
            self.mic_seq = 0
            self._streaming_until = 0.0
            self._set_phase("alert" if m.get("alert") else "listening")
        elif t == "alert":
            self._set_phase("alert")
        elif t == "listening":
            self._set_phase("listening")
        elif t == "thinking":
            self._set_phase("thinking")
        elif t == "speaking":
            self._set_phase("speaking")
        elif t == "reply_end":
            self._set_phase("follow_up")
        elif t in ("turn_end", "turn_reject"):
            if t == "turn_reject" or self.turn is None or int(m.get("turn", self.turn)) & 0xFF == self.turn & 0xFF:
                self._end()
        elif t == "turn_error":
            log.warning("turn error: %s", m.get("reason"))
        elif t == "stop_playback":
            self.mixer.clear_speech()
        elif t == "timers":
            self._timers(m.get("list") or [])
        elif t == "sound.fetch":
            asyncio.ensure_future(self._fetch(m))
        elif t == "sound.play":
            await self._play(m)
        elif t == "sound.stop":
            self.mixer.stop()
            await self.report_sound(force=True)
        elif t == "sound.volume":
            self.mixer.set_volume(int(m.get("level", DEFAULT_VOLUME)))
            await self.report_sound(force=True)
        elif t == "ping":
            await self.send("pong")
        elif t == "pong":
            pass
        else:
            log.debug("ignored %s", t)

    def _config(self, cfg: dict[str, Any]) -> None:
        self.follow_up_s = float(cfg.get("follow_up_s", 5))
        self.mixer.duck_db = float(cfg.get("duck_db", 18))
        self.min_wake_score = float(cfg.get("min_wake_score") or 0.0)
        ws = cfg.get("wake_sound")
        new = ws if isinstance(ws, dict) else {"sound": "off", "volume": 0}
        if new != self.wake_sound:
            log.info("wake sound: %s", "off" if new.get("sound") == "off" or not new.get("volume")
                     else f"{new.get('sound')} at volume {new.get('volume')}")
        self.wake_sound = new

    def on_audio(self, data: bytes) -> None:
        fr = protocol.unpack_audio(data)
        if fr.kind != KIND_SPEAKER:
            return
        if fr.turn != 0 and (self.turn is None or fr.turn != self.turn & 0xFF):
            return
        if fr.turn != 0 and self.phase != self._audio_logged:
            log.info("  first reply audio")
            self._audio_logged = self.phase
        x = np.frombuffer(fr.pcm, "<i2").astype(np.float32) / 32768.0
        self.mixer.add_speech(resample_f32(x, SAMPLE_RATE, self.mixer.rate))

    def _timers(self, lst: list[dict[str, Any]]) -> None:
        self.timers = {t["id"]: t for t in lst}
        self.rung &= set(self.timers)
        self.silenced &= set(self.timers)
        if self.mixer.ringing and not self.ringing_ids():
            self.mixer.stop_ring()                  # stopped elsewhere (voice, screen, a tool) or cancelled
            log.info("ring stopped (server)")

    async def _play(self, m: dict[str, Any]) -> None:
        sid = m.get("sound")
        loop = self.sounds.loop(sid) if sid else None
        if loop is None:
            log.warning("can't play %s: not held", sid)
            await self.report_sound(force=True)
            return
        self.mixer.play(sid, loop, m.get("volume"), m.get("minutes"))
        await self.report_sound(force=True)

    async def _fetch(self, m: dict[str, Any]) -> None:
        sid = m.get("id")
        try:
            blob = await self.fetch(m["url"])
            self.sounds.save(sid, blob, m.get("hash"), m.get("sha256"))
            ok = True
        except Exception as e:  # noqa: BLE001
            log.warning("fetch %s failed: %s", sid, e)
            ok = False
        await self.send("sound.fetched", id=sid, ok=ok)
        if ok and m.get("then_play"):
            await self._play(m["then_play"])


def same_origin(url: str, base: str) -> bool:
    from urllib.parse import urlsplit
    a, b = urlsplit(url), urlsplit(base)
    return a.scheme in ("http", "https") and (a.scheme, a.hostname, a.port) == (b.scheme, b.hostname, b.port)


# ---------------------------------------------------------------------------------------------- audio devices
def find_device(name: str | None, kind: str) -> int | None:
    """Pick a sounddevice device whose name contains `name` (case-insensitive); None = system default."""
    import sounddevice as sd
    if not name:
        return None
    want = name.lower()
    for i, d in enumerate(sd.query_devices()):
        if want in d["name"].lower() and d[f"max_{kind}_channels"] > 0:
            return i
    raise SystemExit(f"no {kind} device matching {name!r}; run with --list-devices")


class MicReader:
    """Reads the chosen input at 16 kHz if it can (the ReSpeaker only does 16 kHz), else at its default rate and
    resamples. Takes one channel of a multi-channel device."""

    def __init__(self, device: int | None, channels: int, channel: int, loop: asyncio.AbstractEventLoop,
                 on_pcm: Callable[[bytes], None]):
        import sounddevice as sd
        self.channel = channel
        self.loop = loop
        self.on_pcm = on_pcm
        try:
            sd.check_input_settings(device=device, channels=channels, samplerate=SAMPLE_RATE, dtype="int16")
            self.rate = SAMPLE_RATE
        except Exception:  # noqa: BLE001
            self.rate = int(sd.query_devices(device, "input")["default_samplerate"])
        self.stream = sd.InputStream(device=device, channels=channels, samplerate=self.rate, dtype="int16",
                                     blocksize=int(self.rate * 0.02), callback=self._cb)

    def _cb(self, indata, frames, t, status) -> None:  # noqa: ANN001
        x = indata[:, self.channel].copy()
        if self.rate != SAMPLE_RATE:
            x = (resample_f32(x.astype(np.float32), self.rate, SAMPLE_RATE)).clip(-32768, 32767).astype("<i2")
        self.loop.call_soon_threadsafe(self.on_pcm, x.astype("<i2").tobytes())


def open_output(device: int | None, mixer: Mixer):
    import sounddevice as sd

    def cb(outdata, frames, t, status) -> None:  # noqa: ANN001
        outdata[:, 0] = mixer.render(frames)
        for c in range(1, outdata.shape[1]):
            outdata[:, c] = outdata[:, 0]

    ch = min(2, int(sd.query_devices(device, "output")["max_output_channels"]))
    return sd.OutputStream(device=device, channels=ch, samplerate=mixer.rate, dtype="float32",
                           blocksize=int(mixer.rate * 0.02), callback=cb)


# ---------------------------------------------------------------------------------------------- wake word
class WakeWord:
    """Optional local wake word: openWakeWord's models on onnxruntime (wakeword.py; the laptop extra installs it,
    and the models download on first use). Feeds 80 ms chunks; fires once a run of `patience`
    chunks in a row has scored at least `threshold`, and reports the run's best score.

    The patience is what stops a video or a meeting: replayed over real speech, near misses from openWakeWord's
    hey_jarvis are single-chunk spikes, while a real "hey jarvis" that crosses 0.5 stays above it for 6 to 8
    chunks (Dec 2026 traces). Three chunks (240 ms) leaves room on both sides.

    Feed it every mic frame, in a turn or not, and ignore what it hears during a turn (route_pcm): its feature
    buffers hold the last second or so of audio, and fed only between turns it would still hold the wake word
    that started the last one and fire again the moment that turn ended."""

    def __init__(self, model: str, threshold: float = 0.5, engine: Any = None, patience: int = 3):
        if engine is None:
            from .wakeword import OnnxWakeEngine
            engine = OnnxWakeEngine(model)
        self.model = engine
        self.threshold = threshold
        self.patience = max(1, int(patience))
        self.buf = b""
        self.cool_until = 0.0
        self.runs: dict[str, tuple[int, float]] = {}      # model name -> (chunks in a row at threshold, best)

    def feed(self, pcm: bytes) -> tuple[str, float] | None:
        self.buf += pcm
        hit = None
        while len(self.buf) >= 2560:
            chunk, self.buf = self.buf[:2560], self.buf[2560:]
            scores = self.model.predict(np.frombuffer(chunk, "<i2"))
            for name, s in scores.items():
                s = float(s)
                n, best = self.runs.get(name, (0, 0.0))
                if s < self.threshold:
                    if 0 < n < self.patience:
                        log.info("wake %s: %d chunk(s) at %.2f, fewer than %d in a row; ignored",
                                 name, n, best, self.patience)
                    self.runs.pop(name, None)
                    continue
                n, best = n + 1, max(best, s)
                self.runs[name] = (n, best)
                if n == self.patience and time.monotonic() > self.cool_until:
                    self.cool_until = time.monotonic() + 2.0
                    log.info("wake %s: %d chunks in a row, best %.2f", name, n, best)
                    hit = (name, best)
        return hit


def route_pcm(sat: Satellite, wake: WakeWord | None, pcm: bytes) -> tuple[str, float] | None:
    """Send a mic frame to the satellite and the wake word. The wake word always sees the audio, so it stays
    current; a hit counts only while no turn is open. Returns the hit to wake on, if any."""
    asyncio.ensure_future(sat.mic(pcm))
    if wake is None:
        return None
    hit = wake.feed(pcm)
    if hit and sat.chime_guard():
        log.info("wake %s at %.2f while the wake sound played; ignored", *hit)
        return None
    return hit if hit and sat.turn is None else None


# ---------------------------------------------------------------------------------------------- main
def record(device: int | None, channels: int, channel: int, seconds: float, out: Path) -> None:
    """Capture raw mic audio for VAD calibration and print level stats per second."""
    import sounddevice as sd

    from ..audio import level_db, wav_bytes
    rate = SAMPLE_RATE
    print(f"recording {seconds:.0f} s from device {device if device is not None else 'default'} ...")
    data = sd.rec(int(seconds * rate), samplerate=rate, channels=channels, dtype="int16", device=device)
    sd.wait()
    pcm = data[:, channel].astype("<i2").tobytes()
    out.write_bytes(wav_bytes(pcm, rate))
    frames = [level_db(pcm[i:i + FRAME_BYTES]) for i in range(0, len(pcm) - FRAME_BYTES + 1, FRAME_BYTES)]
    for s in range(0, len(frames), 50):
        sec = frames[s:s + 50]
        print(f"  {s // 50:3d}s  min {min(sec):6.1f}  median {float(np.median(sec)):6.1f}  max {max(sec):6.1f} dBFS")
    print(f"wrote {out}; overall p10 {np.percentile(frames, 10):.1f}  p50 {np.percentile(frames, 50):.1f}  "
          f"p90 {np.percentile(frames, 90):.1f} dBFS")


# No built-in server or pin: every house has its own. They come from the command line, the environment or the
# config file. This is only the shape of the address, for messages.
EXAMPLE_SERVER = "wss://homespeak.example.lan:8766"
CONFIG_PATH = Path.home() / ".config" / "nightstand-voice" / "laptop.toml"
CONFIG_KEYS = {"server": str, "tls_pin": str, "allow_plain": bool, "name": str, "token": str}   # token: --pair


def load_client_config(path: Path) -> dict[str, Any]:
    """The optional config file: `server`, `tls_pin`, `allow_plain` and `name`, under the command line and the environment
    (VOICE_SERVER, VOICE_TLS_PIN, VOICE_ALLOW_PLAIN), and the `token` --pair keeps there (under the token env var).
    There are no built-in defaults for the server or pin."""
    if not path.exists():
        return {}
    import tomllib
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise SystemExit(f"{path}: {e}") from None
    for k, v in data.items():
        if k not in CONFIG_KEYS or not isinstance(v, CONFIG_KEYS[k]):
            raise SystemExit(f"{path}: unknown key or wrong type: {k} (keys: {', '.join(CONFIG_KEYS)})")
    return data


def env_flag(name: str) -> bool | None:
    v = os.environ.get(name)
    return None if v is None else v.strip().lower() in ("1", "true", "yes", "on")


def check_link(server: str, tls_pin: str | None, allow_plain: bool) -> str | None:
    """Validate the server URL and pin; return the pin to check (None for an opted-in ws://). wss:// with a pin is
    the default; plain ws:// only with --allow-plain (it sends the token and the room's audio in clear)."""
    if not server:
        raise SystemExit(f"no server: pair with `voice-laptop --pair` (finds it on the network; add --server <host> "
                         f"if it isn't found), or set --server (or VOICE_SERVER, or `server` in {CONFIG_PATH}), e.g. "
                         f"{EXAMPLE_SERVER}, and its --tls-pin")
    if server.startswith("wss://"):
        if not tls_pin:
            raise SystemExit("wss:// needs --tls-pin (or VOICE_TLS_PIN): the server's certificate pin from its log. "
                             "Or pair: voice-laptop --pair (it finds the server and keeps its pin)")
        from ..tls import normalize_pin
        try:
            return normalize_pin(tls_pin)
        except ValueError as e:
            raise SystemExit(f"--tls-pin: {e}") from None
    if server.startswith("ws://"):
        if not allow_plain:
            raise SystemExit(f"{server} is plain ws://: the token and the room's audio would cross the LAN in clear. "
                             f"Use wss://<host>:8766 with --tls-pin, or add --allow-plain (VOICE_ALLOW_PLAIN=1) "
                             "while the server still has plain ws:// on")
        return None
    raise SystemExit(f"--server must be wss://host:port (or ws:// with --allow-plain), not {server!r}")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="voice-laptop", description=__doc__.split("\n\n")[0])
    p.add_argument("--config", default=os.environ.get("VOICE_CONFIG", str(CONFIG_PATH)),
                   help="TOML file with server, tls_pin, allow_plain and name (env VOICE_CONFIG; default %(default)s)")
    p.add_argument("--server", default=None,
                   help=f"server base URL, wss://host:port, e.g. {EXAMPLE_SERVER} (env VOICE_SERVER, or `server` in "
                        "the config file; required)")
    p.add_argument("--tls-pin", default=None,
                   help="for wss://: the SHA-256 of the server's certificate (64 hex digits, colons allowed), from "
                        "the server log or /healthz; the link is refused if the server shows another (env "
                        "VOICE_TLS_PIN, or `tls_pin` in the config file; required for wss://)")
    p.add_argument("--allow-plain", action="store_true", default=None,
                   help="allow a plain ws:// server URL (env VOICE_ALLOW_PLAIN=1); only while moving to TLS")
    p.add_argument("--name", default=None,
                   help="device name in voice.yaml (env VOICE_DEVICE, or `name` in the config file; default voice-laptop)")
    p.add_argument("--token-env", default="VOICE_DEVICE_TOKEN", help="env var holding the device token")
    p.add_argument("--input", default=os.environ.get("VOICE_INPUT"), help="input device name substring, e.g. ReSpeaker")
    p.add_argument("--output", default=os.environ.get("VOICE_OUTPUT"), help="output device name substring")
    p.add_argument("--channels", type=int, default=None, help="input channels to open (ReSpeaker: 2)")
    p.add_argument("--channel", type=int, default=0, help="which input channel to use")
    p.add_argument("--rate", type=int, default=48000, help="output sample rate")
    p.add_argument("--sounds", default="sounds.yaml", help="sounds.yaml, for generated sound recipes")
    p.add_argument("--cache", default=str(Path.home() / ".cache" / "nightstand-voice" / "sounds"))
    p.add_argument("--wake-model", default=None, help="built-in wake word (hey_jarvis, alexa, hey_mycroft) "
                        "or a path to an openWakeWord .onnx model")
    p.add_argument("--wake-threshold", type=float, default=0.5,
                   help="score a chunk needs to count toward a wake (the server ignores wakes below its "
                        "turns.min_wake_score, 0.5 by default, whatever this says)")
    p.add_argument("--wake-patience", type=int, default=3,
                   help="80 ms chunks in a row that must reach the threshold before it wakes (default 3)")
    p.add_argument("--wake-sound-gate", action="store_true",
                   help="also send silence to the server while the wake sound plays and 0.2 s after (off: the "
                        "first words of a request said in one breath come through; the wake word is ignored "
                        "during the chime either way)")
    p.add_argument("--fetch-wake-model", action="store_true",
                   help="download the --wake-model files (default hey_jarvis) into the model cache, check them and exit")
    p.add_argument("--pair", action="store_true",
                   help="find Homespeak on the network (mDNS) and pair this laptop with a code approved on its "
                        "Devices page; keeps the token, server and pin in --config, then connects. With --server "
                        "<host>[:port] (port 8766 by default) it pairs with that server instead of looking for one, "
                        "e.g. when the server's mDNS advert is off; --tls-pin, if given, must match its certificate")
    p.add_argument("--pair-name", default=None, help="the label the Devices page shows for --pair "
                                                     "(default \"Laptop (<hostname>)\")")
    p.add_argument("--find", action="store_true", help="list the Homespeak servers advertising on mDNS and exit")
    p.add_argument("--list-devices", action="store_true")
    p.add_argument("--record", type=float, metavar="SECONDS", help="record the mic for VAD calibration and exit")
    p.add_argument("--record-out", default="capture.wav")
    p.add_argument("--log-file", help="also append timestamped status lines to this file (for wrappers that hold "
                                      "back output until exit)")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    cfg = load_client_config(Path(args.config))
    args.server_given = bool(args.server or os.environ.get("VOICE_SERVER"))
    args.pin_given = bool(args.tls_pin or os.environ.get("VOICE_TLS_PIN"))
    args.server = (args.server or os.environ.get("VOICE_SERVER") or cfg.get("server") or "").strip()
    args.name = args.name or os.environ.get("VOICE_DEVICE") or cfg.get("name") or "voice-laptop"
    args.tls_pin = args.tls_pin or os.environ.get("VOICE_TLS_PIN") or cfg.get("tls_pin") or None
    args.saved_token = cfg.get("token") or ""
    if args.allow_plain is None:
        flag = env_flag("VOICE_ALLOW_PLAIN")
        args.allow_plain = flag if flag is not None else bool(cfg.get("allow_plain", False))
    return args


async def run(args: argparse.Namespace) -> None:
    from ..tls import client_ssl
    pin = check_link(args.server, args.tls_pin, args.allow_plain)   # before opening any audio device
    loop = asyncio.get_running_loop()
    in_dev = find_device(args.input, "input")
    out_dev = find_device(args.output, "output")
    token = os.environ.get(args.token_env, "") or getattr(args, "saved_token", "")
    if getattr(args, "paired_now", False):
        token = args.saved_token            # just paired: not an older token from the environment
    if not token:
        raise SystemExit(f"no device token: pair with `voice-laptop --pair`, or set {args.token_env} to this "
                         f"device's token (voice-server token {args.name})")
    if not os.environ.get(args.token_env) and pair.loose_mode(Path(args.config)):
        log.warning("%s holds the device token but others on this machine can read it: chmod 600 it", args.config)
    try:
        catalog = Catalog.load(args.sounds) if Path(args.sounds).exists() else None
    except Exception as e:  # noqa: BLE001
        log.warning("sounds.yaml not loaded (%s); generated sounds unavailable", e)
        catalog = None
    mixer = Mixer(args.rate)
    sounds = SoundStore(Path(args.cache), catalog, args.rate)
    wake = WakeWord(args.wake_model, args.wake_threshold, patience=args.wake_patience) if args.wake_model else None
    http_base = args.server.replace("ws://", "http://").replace("wss://", "https://").rstrip("/")
    headers = {"Authorization": f"Bearer {token}"}
    pinned = client_ssl(pin)
    if pin:
        log.info("TLS: %s, certificate pin sha256 %s", args.server, pin)
    else:
        log.warning("plain ws:// to %s (--allow-plain): the token and audio are not encrypted", args.server)

    # the pin covers the link and sound downloads alike (both go to the server's https origin)
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=pinned)) as http:
        async def fetch(url: str) -> bytes:
            if not same_origin(url, http_base):
                raise ValueError(f"refusing to fetch {url}: not the voice server")
            async with http.get(url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=30)) as r:
                r.raise_for_status()
                return await read_capped(r.content, MAX_SOUND_BYTES)

        ws_holder: dict[str, Any] = {}

        async def send_text(s: str) -> None:
            ws = ws_holder.get("ws")
            if ws is not None and not ws.closed:
                await ws.send_str(s)

        async def send_bytes(b: bytes) -> None:
            ws = ws_holder.get("ws")
            if ws is not None and not ws.closed:
                await ws.send_bytes(b)

        sat = Satellite(mixer, sounds, send_text, send_bytes, fetch,
                        wake_words=[args.wake_model] if args.wake_model else ["push_to_talk"])
        sat.on_phase = lambda ph: log.info("  [%s]", ph)
        sat.gate_chime = bool(args.wake_sound_gate)

        def on_pcm(pcm: bytes) -> None:
            hit = route_pcm(sat, wake, pcm)
            if hit:
                asyncio.ensure_future(sat.wake(*hit))

        channels = args.channels or (2 if args.input and "respeaker" in args.input.lower() else 1)
        mic = MicReader(in_dev, channels, args.channel, loop, on_pcm)
        out = open_output(out_dev, mixer)
        mic.stream.start()
        out.start()

        async def keyboard() -> None:
            print("Enter: talk (or stop a ringing timer) · 'c'+Enter: cancel · 'q'+Enter: quit")
            while True:
                line = await loop.run_in_executor(None, sys.stdin.readline)
                if not line or line.strip() == "q":
                    raise SystemExit(0)
                if line.strip() == "c":
                    await sat.cancel()
                else:
                    await sat.wake()

        async def ticker() -> None:
            while True:
                await asyncio.sleep(1.0)
                await sat.tick()

        tasks = [asyncio.create_task(keyboard()), asyncio.create_task(ticker())]
        backoff = 1.0
        try:
            while True:
                try:
                    async with http.ws_connect(f"{args.server.rstrip('/')}/v1/device?name={args.name}",
                                               headers=headers, heartbeat=None, max_msg_size=1 << 20) as ws:
                        ws_holder["ws"] = ws
                        backoff = 1.0
                        log.info("connected to %s as %s", args.server, args.name)
                        await sat.hello()
                        close_reason = ""
                        while True:
                            m = await ws.receive()
                            if m.type == aiohttp.WSMsgType.TEXT:
                                try:
                                    await sat.on_text(protocol.parse(m.data))
                                except protocol.ProtocolError as e:
                                    log.warning("bad message: %s", e)
                            elif m.type == aiohttp.WSMsgType.BINARY:
                                try:
                                    sat.on_audio(m.data)
                                except protocol.ProtocolError:
                                    pass
                            else:
                                if m.type == aiohttp.WSMsgType.CLOSE and isinstance(m.extra, str):
                                    close_reason = m.extra
                                break
                        if ws.close_code and ws.close_code >= 4000:
                            # the server refused the link (docs/protocol.md, "Versions"): say why
                            log.error("the server closed the link (%d): %s", ws.close_code, close_reason or "?")
                            if ws.close_code == protocol.CLOSE_PROTO:
                                raise SystemExit(f"protocol version mismatch ({close_reason}): update voice-laptop")
                except aiohttp.ServerFingerprintMismatch as e:
                    log.error("the server's certificate doesn't match --tls-pin (got sha256 %s); not connecting",
                              e.got.hex())
                except (aiohttp.ClientError, OSError) as e:
                    log.warning("server unreachable (%s); retrying in %.0f s", e, backoff)
                ws_holder.pop("ws", None)
                sat._end()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)
        finally:
            for t in tasks:
                t.cancel()
            mic.stream.stop()
            out.stop()


def run_pair(args: argparse.Namespace) -> None:
    """`--pair`: find the server (or take --server), pair with a code, keep the token, server and pin in --config
    and go on to connect with them."""
    # a server (and pin) only from the config file is what was paired before: look again rather than reuse it
    address = args.server if args.server_given else None
    try:
        got = asyncio.run(pair.find_and_pair(address, args.tls_pin if args.pin_given else None, FW,
                                             label=args.pair_name))
        pair.save(Path(args.config), got)
    except pair.PairError as e:
        raise SystemExit(f"pairing failed: {e}") from None
    except KeyboardInterrupt:
        raise SystemExit("pairing cancelled") from None
    print(f"Paired as {got.name} (device {got.device}). Kept in {args.config}.")
    args.server, args.tls_pin, args.name, args.saved_token, args.allow_plain = \
        got.server, got.pin, got.name, got.token, False
    args.paired_now = True


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(message)s")
    if args.log_file:
        handler = logging.FileHandler(args.log_file)
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        logging.getLogger().addHandler(handler)
    if args.fetch_wake_model:
        from .wakeword import OnnxWakeEngine, model_dir
        engine = OnnxWakeEngine(args.wake_model or "hey_jarvis")
        print(f"wake word {engine.name}: models ready in {model_dir()}")
        return
    if args.find:
        found = asyncio.run(pair.browse())
        for f in found:
            print(f"{f.name}  {f.server}  pin {pair.pretty_short(f.pin)}")
        if not found:
            print("no Homespeak server answered on mDNS (its advert may be off); pair with --pair --server <host>")
        return
    if args.pair:
        run_pair(args)
    if args.list_devices:
        import sounddevice as sd
        print(sd.query_devices())
        return
    if args.record:
        dev = find_device(args.input, "input")
        channels = args.channels or (2 if args.input and "respeaker" in args.input.lower() else 1)
        record(dev, channels, args.channel, args.record, Path(args.record_out))
        return
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
