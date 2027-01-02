# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Device and screen sessions, wake arbitration, and the turn loop (listen -> brain -> speak -> follow-up)."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from ...core.capabilities import resolve as resolve_caps
from ..audio import EnergyVAD, level_db, wake_snr_db
from ..brains.base import Brain, Turn, TurnEvent
from ..config import Config, DeviceConfig
from .context import describe_now
from .endings import closes_screen, closes_timer_view, ending
from .wakewords import strip_wake
from ..tools.recipe import normalize_recipe
from .links import LinkWatch
from ..protocol import (CLOSE_BAD_FRAME, CLOSE_HELLO_FIRST, CLOSE_TAKEN_OVER, FRAME_BYTES, KIND_SPEAKER, PROTO, Refused, check_proto,
                        frames, msg, pack_audio)
from ..brief import is_morning_alarm, morning_brief
from ..reminders.chime import chime_pcm, reminder_text
from ..services import Services
from ..sounds.cue import missed_pcm, working_pcm
from ..sounds.wake import WakeSound, is_night, next_change
from ..wakecheck import settle as settle_wake_check
from ..bugreport.phrases import bug_command, draft_answer
from ..speakers import commands as voice_id
from ..speakers.identity import default_name, speaker_line
from ..speakers.recognizer import MIN_ENROLL_SECONDS, NEEDED, Enrollment, speech_frames
from ..timers.alert import (ALERT_KEYTERMS, announcement, extend_phrase_s, is_snooze_phrase, is_stop_phrase,
                           stops_a_ring_elsewhere)
from ...events import Event, EventStore, to_acknowledge
from ...events.ack import is_ack_phrase
from ..tools.music import local_stop
from ..tools.timer_tools import say_duration, snooze
from ..tools.base import READ_ONLY_TOOLS, Conversation, DeviceContext, ToolContext, ToolSet, keep_for_history
from ..tools.phone import carry_over, remember_reply
from ..speech import mode as speech_mode
from ..speech.base import tokens, tts_usage
from ..turnlog.store import Recorder, TurnLog, TurnRecord, metered_usage, new_session_id, new_turn_id

log = logging.getLogger(__name__)

HISTORY_KEEP_S = 90.0
PREROLL_FRAMES = 25          # 500 ms of audio before speech is confirmed, for follow-ups: 300 ms before it began
SPEECH_START_FRAMES = 10     # 200 ms of speech (VAD hangover included) before listening counts it: not a click
TAIL_GUARD_S = 0.5           # after a reply (or an alert's words) has played by the server's clock, the device's
                             # output buffers and the room still sound its last syllables: mic frames this long
                             # after are neither words nor a follow-up's pre-speech audio (#142, "All noise")
QUIET_END_S = 3.0            # stop sending audio after this long without speech, if the STT hasn't ended the turn
NO_WORDS_S = 4.0             # stop sending audio after this long without a word from an STT that streams partials
ALERT_MAX_EXCHANGES = 12     # an alert turn stops listening after this many utterances (noise, TV)
# ... and after this many in which speech to text heard no word. The ring's own notes, what the board's echo
# cancelling leaves of them, pass the VAD now and then (Dec 28 2026: one 5 s after the announcement, 8 s before
# "add a minute"); those cost a listen, not one of the utterances, or a five-minute ring would run out of them.
ALERT_MAX_QUIET_EXCHANGES = 60
ALERT_REOPEN_S = 0.5         # an alert turn the device cancelled while timers still ring opens again after this
PREROLL_MARGIN_FRAMES = 15   # the STT hears from 300 ms before the wake detection, which covers the detectors'
                             # delay (openWakeWord's 3-chunk patience is 240 ms): a request said with no pause
                             # after the wake word keeps its first word (#82); wakewords.py strips the wake
                             # word's tail that comes through
VERIFY_WAIT_S = 1.0          # the most a turn waits for the wake check's verdict (about five passes of ~20 ms)
VERIFY_AFTER_FRAMES = 25     # the wake check hears the pre-roll and the 500 ms after it (#186): the detection can
                             # come before the wake word ends, and the check finds no word whose end is cut off
PENDING_MAX_FRAMES = 250     # a wake's audio held until arbitration decides: its pre-roll and the 3.5 s after it
SPEAKER_PROMPT_WAIT_S = 0.5  # brief wait after STT so a matched voiceprint can override {human} on this turn
TEXT_TURN_MAX = 1000          # a typed command into a device's session (D134): at most this many characters
TYPED_UNCHECKED = "sent as text through the API, not spoken"   # its Speaker: line; nobody is identified
_IMAGE_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")


def _image_id(value: Any) -> str:
    """A hello's `board` or `variant` (1.3), e.g. `satellite1`, `std`: 1-32 of `a-z 0-9 . _ -`, else nothing."""
    v = value.strip().lower() if isinstance(value, str) else ""
    return v if _IMAGE_ID.fullmatch(v) else ""


# Reply audio is paced to stay this far ahead of real time on the device (docs/protocol.md, "Speaker frames"). A device
# that says how much it can hold (hello caps.playout_s, 1.3) gets up to half of it, at most MAX_LEAD_S, so a Wi-Fi
# stall shorter than that doesn't break up the reply.
# A reply starts with the lead's worth of frames sent back to back. The Satellite1 queues at most DEVICE_EVENT_QUEUE
# events between its WebSocket task and its main loop (kMaxEvents, esphome/components/homespeak/ws_link.cpp) and
# drops the oldest audio past that, so the first burst (MAX_LEAD_S / 20 ms + 1 frames) stays EVENT_MARGIN short of
# it, for the control messages that share the queue.
LEAD_S = 0.4
MAX_LEAD_S = 1.5
FRAME_S = 0.02
DEVICE_EVENT_QUEUE = 96
EVENT_MARGIN = 16


def lead_for(playout_s: Any) -> float:
    """How far ahead to send reply audio to a device that holds `playout_s` seconds of it (hello caps.playout_s)."""
    try:
        held = float(playout_s)
    except (TypeError, ValueError):
        return LEAD_S
    if held != held:  # NaN
        return LEAD_S
    return max(LEAD_S, min(MAX_LEAD_S, held / 2))


# Boards that aren't nightstands, as said in a reply (hello `board`, 1.3): the Now line names the device by them.
BOARD_WORDS = {"satellite1": "Satellite1", "voice-pe": "Voice PE", "voice-pe-8mb": "Voice PE"}
_BSSID = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
_RESET = re.compile(r"[a-z_]{1,32}")
_DIAG_COUNTS = ("uptime_s", "heap_free", "heap_min", "heap_largest", "psram_free", "wifi_drops", "links")
_DIAG_WHY = re.compile(r"[a-z_]{1,32}")
_DIAG_ACTIVITY = re.compile(r"[a-z]{1,12}(,[a-z]{1,12}){0,7}")
_DEVICE_WORD = re.compile(r"[a-z_]{1,24}")  # the device's turn_end: its reason, and by (1.14), what ended it there


def parse_diag(value: Any) -> dict[str, Any]:
    """A hello's or a `diag` message's `diag` (1.3, 1.10: the device's health), only the fields we know, checked;
    {} if none."""
    if not isinstance(value, dict):
        return {}
    out: dict[str, Any] = {}

    def num(v: Any, lo: int, hi: int) -> int | None:
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi else None

    if (r := num(value.get("rssi"), -127, 0)) is not None:
        out["rssi"] = r
    b = value.get("bssid")
    if isinstance(b, str) and _BSSID.fullmatch(b.lower()):
        out["bssid"] = b.lower()
    if (c := num(value.get("channel"), 1, 196)) is not None:
        out["channel"] = c
    reset = value.get("reset")
    if isinstance(reset, str) and _RESET.fullmatch(reset):
        out["reset"] = reset
    for k in _DIAG_COUNTS:
        if (n := num(value.get(k), 0, 2**32 - 1)) is not None:
            out[k] = n
    # 1.13: what was going on at internal RAM's low point, and why the last link ended
    if (w := _diag_words(value.get("heap_min_during"))):
        out["heap_min_during"] = w
        if (n := num(value.get("heap_min_at_s"), 0, 2**32 - 1)) is not None:
            out["heap_min_at_s"] = n
    drop = value.get("drop")
    if isinstance(drop, dict) and (why := _diag_text(drop.get("why"))):
        d: dict[str, Any] = {"why": why}
        if (w := _diag_words(drop.get("during"))):
            d["during"] = w
        for k in ("at_s", "heap_free", "heap_min", "heap_largest"):
            if (n := num(drop.get(k), 0, 2**32 - 1)) is not None:
                d[k] = n
        out["drop"] = d
    return out


def _diag_words(v: Any) -> str:
    """A diag activity list ("turn,reply,music"): lower-case words and commas, else ""."""
    return v if isinstance(v, str) and _DIAG_ACTIVITY.fullmatch(v) else ""


def _diag_text(v: Any) -> str:
    """A device's short reason (diag.drop.why): printable ASCII, one line, at most 96 characters, else ""."""
    if not isinstance(v, str):
        return ""
    t = "".join(c for c in v if " " <= c <= "~")[:96].strip()
    return t


def diag_line(d: dict[str, Any]) -> str:
    """The device's health in one log line: "Wi-Fi -61 dBm (02:..:01, ch 36), reset software, up 42 s, ..."."""
    parts = []
    if "rssi" in d:
        ap = ", ".join(x for x in (d.get("bssid", ""), f"ch {d['channel']}" if "channel" in d else "") if x)
        parts.append(f"Wi-Fi {d['rssi']} dBm" + (f" ({ap})" if ap else ""))
    if "reset" in d:
        parts.append(f"reset {d['reset']}")
    if "uptime_s" in d:
        parts.append(f"up {d['uptime_s']} s")
    if "heap_free" in d:
        extra = ", ".join(f"{k} {d['heap_' + k] // 1024} kB" for k in ("min", "largest") if "heap_" + k in d)
        parts.append(f"heap {d['heap_free'] // 1024} kB" + (f" ({extra})" if extra else ""))
    if "psram_free" in d:
        parts.append(f"PSRAM {d['psram_free'] // 1024} kB")
    if "wifi_drops" in d:
        parts.append(f"Wi-Fi drops {d['wifi_drops']}")
    if "links" in d:
        parts.append(f"link {d['links']}")
    if "heap_min_during" in d:
        at = f" at {d['heap_min_at_s']} s" if "heap_min_at_s" in d else ""
        parts.append(f"heap low during {d['heap_min_during']}{at}")
    if "drop" in d:
        x = d["drop"]
        mem = ", ".join(f"{k.removeprefix('heap_')} {x[k] // 1024} kB" for k in ("heap_free", "heap_min", "heap_largest")
                        if k in x)
        when = f" at {x['at_s']} s" if "at_s" in x else ""
        during = f" during {x['during']}" if "during" in x else ""
        parts.append(f"last link ended{when}{during}: {x['why']}" + (f" (heap {mem})" if mem else ""))
    return ", ".join(parts)


def sound_line(d: Any) -> str:
    """What a device's sleep sound is doing, for the log (#137): "ocean playing, volume 3, until 06:30:00" or
    "nothing playing". `d` is the server's DeviceSound for it (sounds/controller.py)."""
    if not d.playing:
        return "nothing playing"
    out = f"{d.sound or '?'} playing, volume {d.volume}"
    if isinstance(d.ends_at, (int, float)) and not isinstance(d.ends_at, bool) and d.ends_at > 0:
        try:
            out += ", until " + time.strftime("%H:%M:%S", time.localtime(d.ends_at))
        except (OverflowError, OSError, ValueError):
            pass
    return out


def _sound_key(d: Any) -> tuple:
    return (d.playing, d.sound if d.playing else None, d.volume if d.playing else None,
            d.ends_at if d.playing else None)


class Link:
    """What a session needs from its socket. aiohttp's WebSocketResponse fits; tests pass a fake."""

    async def send_str(self, data: str) -> None: ...
    async def send_bytes(self, data: bytes) -> None: ...
    async def close(self, *, code: int = 1000, message: bytes = b"") -> None: ...


@dataclass
class Satellite:
    name: str
    cfg: DeviceConfig
    link: Any
    fw: str = ""
    board: str = ""              # hello `board`/`variant` (1.3): what the firmware image is for
    variant: str = ""
    mute: bool = False           # the device's own mute (its switch), from hello / mute
    screen_mute: bool = False    # muted from its screen (mute.set); kept by the hub across reconnects
    turn_no: int = 0
    turn: "ActiveTurn | None" = None
    last_seen: float = field(default_factory=time.monotonic)
    wake_words: list[str] = field(default_factory=list)
    display: bool = False        # hello caps.display: it shows its own UI, so it gets the screen's messages too
    notices_cap: bool = False    # hello caps.notices (1.7): alerts and the doorbell, for its LED ring (#95)
    notice_stalled: bool = False  # it didn't take an alert message in time: skipped until it links again
    notices_shown: set[str] = field(default_factory=set)  # alert ids it took on this link (what "got it" can ack)
    notices_chip: set[str] = field(default_factory=set)   # of those, normal ones it took as a chip (quiet hours, D141)
    helloed: bool = False        # hello came; nothing else is accepted before it
    proto: tuple[int, int] | None = None   # the device's protocol version from hello (None: from before versions)
    secure: bool = False         # on wss:// (TLS), not plain ws://
    remote: str = ""             # the address the link came from (for the takeover log and the Devices page)
    sent_config: dict[str, Any] | None = None    # the config it was last sent (welcome or config)
    diag: dict[str, Any] = field(default_factory=dict)   # hello `diag` (1.3): its health when it connected, and `at`
    lead_s: float = LEAD_S       # how far ahead reply audio is sent (hello caps.playout_s)
    caps: dict[str, Any] = field(default_factory=dict)   # hello caps{}, without the sound list (core/capabilities.py)
    pending: list[bytes] | None = None   # a wake's audio (turn-0 frames, pre-roll first) until arbitration decides
    pending_pre: int = 0                 # how many of those frames came from before the detection (pre_ms / 20)

    @property
    def notices(self) -> bool:
        """It shows alerts on its ring: it said so, and the owner hasn't switched that off (`off: [notices]`)."""
        return self.notices_cap and "notices" not in self.cfg.off

    @property
    def muted(self) -> bool:
        """Muted by its switch or from its screen: no wake, no turn, no mic audio."""
        return self.mute or self.screen_mute

    async def send(self, m: str) -> bool:
        try:
            await self.link.send_str(m)
            return True
        except Exception:  # noqa: BLE001
            return False


NOTICE_SEND_S = 2.0   # an alert message to one screen: longer and it is skipped (Hub._send_notice)

# Screen messages a display device (caps.display) doesn't need: it gets `timers` and knows its own link and mute.
NOT_FOR_DISPLAY = {"timers", "satellite", "mute", "recipe", "show"}


@dataclass
class Screen:
    name: str
    satellite: str | None
    link: Any
    secure: bool = False
    reading: bool = False       # it holds a long reply (instructions) on screen: "close" / "done" close it
    views: set[str] = field(default_factory=set)   # built-in views up on it (`view{name, on}`): "close" closes them
    notice_stalled: bool = False  # it didn't take an alert message in time: skipped until it links again
    notices_shown: set[str] = field(default_factory=set)  # alert ids it took on this link (what "got it" can ack)
    notices_chip: set[str] = field(default_factory=set)   # of those, normal ones it took as a chip (quiet hours, D141)
    proto: tuple[int, int] | None = None   # its hello's protocol (screens from before versions send none)
    fw: str = ""                 # its hello's firmware version, `board` and caps: whether it draws banners (D135)
    board: str = ""
    caps: dict[str, Any] = field(default_factory=dict)

    async def send(self, m: str) -> bool:
        try:
            await self.link.send_str(m)
            return True
        except Exception:  # noqa: BLE001
            return False


@dataclass
class ActiveTurn:
    number: int
    sat: Satellite
    tap: bool
    wake: dict[str, Any]
    phase: str = "listening"
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    ring: deque = field(default_factory=lambda: deque(maxlen=PREROLL_FRAMES))
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    speech: asyncio.Event = field(default_factory=asyncio.Event)
    vad: EnergyVAD = field(default_factory=EnergyVAD)
    task: asyncio.Task | None = None
    exchange_cancel: asyncio.Event = field(default_factory=asyncio.Event)
    speech_frames: int = 0
    guard_until: float = 0.0     # monotonic: a listening window's frames before this are the reply's tail (#142)
    last_speech: float = 0.0     # monotonic time of the last frame the VAD called speech
    last_level: float = 0.0
    recorder: Recorder | None = None
    spk_seq: int = 0
    end_reason: str = "done"
    end_why: str = ""            # for the turn log: what ended it ("cancelled (screen)", disconnected, taken_over...)
    alert: bool = False          # opened by a ringing timer, to hear "stop"
    closing: bool = False        # this exchange ends the conversation ("stop listening", "never mind", "stop")
    preroll: bool = False        # opened from a wake with a pre-roll: turn-0 frames still belong to it ...
    numbered: bool = False       # ... until the first frame with its own number comes
    wake_pcm: bytearray = field(default_factory=bytearray)   # the pre-roll's wake word (not for the STT): who
    pre_seen: int = 0            # turn-0 frames of the wake so far (the pre-roll may still be arriving)
    pre_cut: int = 0             # the first pre_cut of them are the wake word: they go to wake_pcm
    pre_total: int = 0           # frames in the whole pre-roll (pre_ms / 20)
    verify_word: str = ""        # the wake word to check once the whole pre-roll is in ("" for no check)
    verify_pcm: bytearray = field(default_factory=bytearray)  # the pre-roll, for the check
    verify: asyncio.Future | None = None   # the wake check's verdict on the pre-roll (#81), while it runs
    # the same future, kept for _start_check: _false_wake takes `verify` when the exchange starts, which can be
    # before the last pre-roll frame comes (a paced upload, #137), and the check must still resolve it then
    verify_target: asyncio.Future | None = None
    false_wake: bool = False     # the wake check rejected it (turns.wake_verify: enforce): the turn ends quietly
    missed: bool = False         # its first exchange heard words but got no reply: the cue plays after it (#70)
    typed: bool = False          # a typed command (D134): the mic is never heard or kept, its conversation is its own
    heard: str = ""              # what the last exchange heard ("" for none: noise, or the ring's notes)
    played: bool = False         # the last exchange played something on the device (a reply, a cue)
    failed: bool = False         # the last exchange ended in an error (turn_error)
    audio_over: bool = False     # the last exchange's listen sent its last audio (not an STT that stopped reading)


@dataclass
class DeviceConversation:
    conv: Conversation = field(default_factory=Conversation)
    history: list[dict[str, Any]] = field(default_factory=list)
    last: float = 0.0
    session: str = field(default_factory=new_session_id)    # the turn log's session for its exchanges
    started: float = field(default_factory=time.time)


def resume_conversation(turnlog: TurnLog, key: str, dc: DeviceConversation, keep_s: float) -> bool:
    """A conversation the turn log kept for `key` (a restart came in the middle of it): its session and follow-up
    history, if its last exchange is within keep_s. Only the history: a pending confirmation is never resumed."""
    try:
        row = turnlog.load_conversation(key, keep_s)
    except Exception:  # noqa: BLE001 - a fresh conversation then
        log.exception("resume conversation")
        return False
    if row is None:
        return False
    dc.session, dc.started, dc.history = row["session"], row["started_at"] or time.time(), row["history"]
    dc.last = time.monotonic() - max(0.0, time.time() - (row["last_at"] or 0))
    return True


def keep_conversation(turnlog: TurnLog, key: str, device: str, dc: DeviceConversation) -> None:
    """After an exchange: the follow-up history as it stands, so a restart can resume it."""
    try:
        turnlog.save_conversation(key, dc.session, device, dc.started, dc.history)
    except Exception:  # noqa: BLE001 - only resuming after a restart needs it
        log.exception("keep conversation")


BrainFactory = Callable[[str], Brain]



def _meter(tts: Any) -> tuple[dict[str, str], dict[str, Any]]:
    """(meter, synthesize's kwargs): a voice that says which voice spoke (Fish may fall back) fills the meter."""
    meter: dict[str, str] = {}
    return meter, ({"meter": meter} if getattr(tts, "takes_meter", False) else {})

def _tool_ok(call: dict[str, Any]) -> bool:
    """A typed turn's answer (D134): the tool came back, and not with a refusal or an error."""
    if "result" not in call:
        return False                    # cut short before it answered
    r = call["result"]
    return not (isinstance(r, dict) and (r.get("ok") is False or r.get("error") or r.get("refused")))


class TextTurnRefused(Exception):
    """A typed command the device can't take now (Hub.text_turn, D134): `code` is offline, muted or busy."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def caps_for(cfg: Any, name: str, sat: Any = None, board: str = "", fw: str = "") -> dict[str, dict[str, Any]]:
    """What device `name` can do (core/capabilities.py, D124): `sat`, its linked satellite (hello heard), says what
    it declared; without one, its board (`board`, `fw` from its last link) or nothing. A screen that is no voice
    device resolves with no voice side (it can't play music). {} when the device's own words break the resolver."""
    dev = cfg.device(name)
    voice = {"connected": sat is not None,
             "proto": (f"{sat.proto[0]}.{sat.proto[1]}" if sat.proto else "1.0") if sat is not None else "",
             "caps": dict(sat.caps) if sat is not None else None, "board": sat.board if sat is not None else board,
             "fw": sat.fw if sat is not None else fw}
    caps = list(dev.capabilities) if dev else []
    screen = name in (getattr(cfg, "screens", None) or {})       # a screen the voice config knows by its own name
    try:
        return resolve_caps(voice_role="voice" in caps, display_role="display" in caps or screen, voice=voice,
                            off=list(dev.off) if dev else [])
    except Exception:  # noqa: BLE001 - the device's own words: a tool then treats it as unknown
        log.exception("%s: could not resolve what it can do", name)
        return {}


def rooms_of(cfg: Any) -> dict[str, str]:
    """Every device the voice engine knows and its room: voice devices, and screens by their paired device's room
    (or their area), for tools that name one ("the bedroom screen")."""
    out = {n: d.room for n, d in cfg.devices.items()}
    for scr, sat in cfg.screens.items():
        if scr not in out:
            dev = cfg.device(sat) if sat else None
            room = dev.room if dev else str((getattr(cfg, "screen_areas", None) or {}).get(scr) or "")
            if room:
                out[scr] = room
    return out


class Hub:
    def __init__(self, cfg: Config, services: Services, toolset: ToolSet, brain_factory: BrainFactory,
                 turnlog: TurnLog, barge_in: bool = False):
        self.cfg = cfg
        self.services = services
        self.toolset = toolset
        self.brain_factory = brain_factory
        self.turnlog = turnlog
        self.barge_in = barge_in
        self.satellites: dict[str, Satellite] = {}
        self.screens: dict[str, Screen] = {}
        self.quiet_root: Path | None = None   # where screens/<name>.yaml are (alert quiet hours); None: config_dir()
        self._rings_lock = asyncio.Lock()
        self._rings_sent: dict[str, list[dict[str, Any]]] = {}  # screen -> the last `rings` list it was sent
        self._screen_mute: dict[str, bool] = {}   # satellite -> muted from its screen (survives a reconnect)
        self.convs: dict[str, DeviceConversation] = {}
        self._wakes: dict[str, dict[str, Any]] = {}
        self._arbiter: asyncio.Task | None = None
        self.last_room: str | None = None
        self._last_win: tuple[str, float] | None = None    # the device whose wake last opened a turn, and when
        self._ring_stopped: dict[str, tuple[str, float]] = {}   # earshot group -> (device, when) a wake stopped a ring
        self.turn_done = asyncio.Event()     # tests: set whenever a turn ends
        self._ring_events: dict[str, asyncio.Event] = {}
        self._announced: dict[str, set[str]] = {}    # device -> ringing timer ids an alert turn has already named
        self._brief_tasks: set[asyncio.Task] = set()
        self.firmware: Any = None              # voice/firmware.py FirmwareRelay, set by the server
        self.links = LinkWatch(now=services.now)    # link takeovers and the reconnect limit (#24)
        self.turn_ended_at: dict[str, float] = {}   # satellite -> monotonic time its last turn ended
        self.test_mode: dict[str, float] = {}       # satellite -> when its test mode ends (time.time(); D155)
        self.bugs: Any = None                  # bugreport/report.py BugReporter ("report a bug", #160), set by the server
        services.timers.on_change = self._timers_changed
        if services.show_view is None:
            services.show_view = self.show_view
        services.timers.on_ring = self._timer_rang
        services.sounds.send = self._send_to_device
        if services.media is not None:
            services.media.send = self._send_to_device
        services.sounds.on_state = self._sound_state_changed
        services.reminders.on_due = self._reminders_due
        services.timers.on_stopped = self._alarm_stopped
        services.timers.on_history = turnlog.timer_event        # the timer history (turn log, timer_events)
        services.reminders.on_history = turnlog.timer_event
        if services.events is None:
            services.events = EventStore(None, services.now)
        self.events: EventStore = services.events
        self.events.on_shown = self._event_shown
        self.events.on_closed = self._events_closed
        services.screen_for_device = self.display_screen_for
        services.device_caps = self.device_caps
        services.device_rooms = self.device_rooms

    # ------------------------------------------------------------------ helpers
    def display_screen_for(self, device: str) -> str:
        """The screen paired with `device` (devices.yaml `screen:`, or the device itself if it has both
        voice and display capabilities), or '' when the device has no screen (e.g. voice-mac or web)."""
        dev = self.cfg.device(device)
        return (dev.screen or "") if dev else ""

    def screen_for(self, sat: str) -> Screen | None:
        name = self.display_screen_for(sat)
        return self.screens.get(name) if name else None

    # ------------------------------------------------------------------ alerts (events/, protocol 1.5 `notice`)
    def _screen_area(self, name: str) -> str:
        """A screen's area: its own device's room, else the room of the voice device it is paired with."""
        own = (getattr(self.cfg, "screen_areas", None) or {}).get(name)
        if own:
            return own.strip().lower()
        for d in (self.cfg.device(name), self.cfg.device(self.cfg.screens.get(name) or "")):
            if d is not None and d.room:
                return d.room.strip().lower()
        return ""

    def event_for_screen(self, ev: Event, name: str) -> bool:
        """`to` names device IDs (the screen's, or its voice device's) or areas; empty is every screen."""
        if not ev.to:
            return True
        want = {t.strip().lower() for t in ev.to}
        sat = (self.cfg.screens.get(name) or "").lower()
        return name.lower() in want or (sat and sat in want) or (self._screen_area(name) in want)

    @staticmethod
    def draws_banners(link: Any) -> bool:
        """Does this display draw a banner (`show: banner`, 1.12)? Its hello says protocol 1.12 or later or
        `caps.banner`, or its firmware is a release from homespeak-hardware build 38 on (the screen firmware draws
        banners but still says 1.1). Anything else would show an info chip instead."""
        from ...core.firmware import BANNER_BUILD, release_build
        proto = getattr(link, "proto", None)
        if proto and tuple(proto) >= (1, 12):
            return True
        if (getattr(link, "caps", None) or {}).get("banner") is True:
            return True
        build = release_build(str(getattr(link, "fw", "") or ""))
        return build is not None and build >= BANNER_BUILD

    def banner_quiet(self, name: str) -> bool:
        """Is this screen in its alert quiet hours now (`alert_quiet` in its screen file, the house's time zone,
        D136)? Then no banner is shown on it, whoever it was sent to, and a normal alert is only a chip (D141)."""
        from ...events.quiet import quiet_now, window_for
        from ...paths import config_dir
        return quiet_now(window_for(self.quiet_root or config_dir(), name), self.services.now(), self.cfg.timezone)

    def shows(self, ev: Event, name: str) -> bool:
        """Does this event go to this display now: its `to`, and for a banner not in the screen's quiet hours."""
        return self.event_for_screen(ev, name) and not (ev.show == "banner" and self.banner_quiet(name))

    def notice_for(self, ev: Event, name: str) -> dict[str, Any]:
        """The `notice` this display gets. In its alert quiet hours a normal text alert comes as info, a chip with no
        takeover, so nothing lights the room for it; urgent still breaks through (D105) and info is a chip anyway
        (D141). It stays a chip on that screen after the quiet hours end, until it goes."""
        fields = ev.notice()
        if ev.show != "banner" and ev.severity == "normal" and self.banner_quiet(name):
            fields["severity"] = "info"
        return fields

    def banner_now(self, names: list[str]) -> tuple[list[str], dict[str, list[str]]]:
        """Of these screens, the ones a banner for every screen goes to (D135): out of their alert quiet hours, linked
        now and drawing banners. Returns those and the rest by why (`quiet hours`, `offline`, `no banner`): they
        don't get it later either."""
        shown = self.displays()
        keep: list[str] = []
        skipped: dict[str, list[str]] = {"quiet hours": [], "offline": [], "no banner": []}
        for n in names:
            link = shown.get(n)
            if self.banner_quiet(n):
                skipped["quiet hours"].append(n)
            elif link is None:
                skipped["offline"].append(n)
            elif not self.draws_banners(link):
                skipped["no banner"].append(n)
            else:
                keep.append(n)
        return keep, skipped

    def alerts_for_device(self, device: str) -> list[Event]:
        """The alerts up on this voice device's paired screen, newest first: only those the screen took on its link
        now, so an alert queued for a screen that is offline is never acknowledged by an "OK" it couldn't show."""
        shown: set[str] = set()
        scr = self.display_screen_for(device)
        link = self.displays().get(scr) if scr else None
        if link is not None:
            # a normal alert its screen shows only as a chip (quiet hours, D141) is never taken by an "OK" there
            shown |= link.notices_shown - link.notices_chip
        sat = self.satellites.get(device)
        ring: set[str] = set()
        if sat is not None and sat.notices:      # its own LED ring shows urgent alerts (#95), and only those
            ring = sat.notices_shown
        return [e for e in reversed(self.events.active())
                if e.id in shown or (e.id in ring and e.severity == "urgent")]

    def displays(self) -> dict[str, Any]:
        """Where alerts go: every linked screen, and every linked voice device that shows its own UI
        (caps.display; its screen is itself) or shows alerts on its LED ring (caps.notices, 1.7)."""
        out: dict[str, Any] = dict(self.screens)
        for n, sat in self.satellites.items():
            if (sat.display or sat.notices) and n not in out:
                out[n] = sat
        return out

    @staticmethod
    async def _send_notice(link: Any, m: str) -> bool:
        """The store delivers under its lock (so a close never overtakes its notice): a screen that doesn't take a
        message within 2 s is skipped from then on until it links again (it gets what is up then), so a stalled
        link holds the lock at most 2 s once."""
        if link.notice_stalled:
            return False
        try:
            return await asyncio.wait_for(link.send(m), NOTICE_SEND_S)
        except asyncio.TimeoutError:
            link.notice_stalled = True
            log.warning("alert: %s didn't take a message in %.0f s; skipped until it links again", link.name,
                        NOTICE_SEND_S)
            return False

    async def _show_notice(self, link: Any, ev: Event, name: str) -> bool:
        fields = self.notice_for(ev, name)
        ok = await self._send_notice(link, msg("notice", **fields))
        if ok:
            link.notices_shown.add(ev.id)
            if fields["severity"] != ev.severity:
                link.notices_chip.add(ev.id)
            else:
                link.notices_chip.discard(ev.id)
        return ok

    async def _replay_notices(self, name: str, link: Any) -> None:
        """What is up for this display, as it links: under the store's lock, in order with the alerts' changes, so
        one closed meanwhile is never sent again."""
        async with self.events.lock:
            link.notices_shown.clear()
            link.notices_chip.clear()
            for ev in self.events.active():
                if self.shows(ev, name) and not await self._show_notice(link, ev, name):
                    return   # stalled: it gets them all when it links again

    def known_screens(self) -> list[str]:
        """Every screen devices.yaml knows (paired or display-only), and any linked now."""
        return sorted({d.screen for d in self.cfg.devices.values() if d.screen}
                      | {s for s in self.cfg.screens if s} | set(self.screens))

    async def _event_shown(self, ev: Event, replaced: Event | None) -> dict[str, list[str]]:
        """Called by the store under its lock. Returns which linked screens took it and which didn't."""
        if replaced is not None:
            await self._events_closed([replaced])
        # to every display at once, so stalled ones cost 2 s in all, not 2 s each (core gives the call 10 s)
        to = [(name, link) for name, link in self.displays().items() if self.shows(ev, name)]
        took = await asyncio.gather(*(self._show_notice(link, ev, name) for name, link in to))
        sent = [name for (name, _), ok in zip(to, took) if ok]
        failed = [name for (name, _), ok in zip(to, took) if not ok]
        log.info("alert %s (%s) shown on %s%s", ev.id, ev.severity, ", ".join(sent) or "no screen",
                 f"; not taken by {', '.join(failed)}" if failed else "")
        return {"delivered": sent, "failed": failed}

    async def _events_closed(self, gone: list[Event]) -> None:
        """Closes each on the screens that took it (not recomputed from `to`: a screen's area may have changed)."""
        async def close_on(link: Any) -> None:   # one display's closes in order; the displays at once
            for ev in gone:
                if ev.id in link.notices_shown:
                    link.notices_shown.discard(ev.id)
                    link.notices_chip.discard(ev.id)
                    await self._send_notice(link, msg("notice.close", id=ev.id))
        await asyncio.gather(*(close_on(link) for link in list(self.displays().values())))

    async def doorbell(self, skip: list[str] | None = None) -> list[str]:
        """The doorbell rang (the screen engine tells us, #95): `doorbell` to every voice device with caps.notices
        (a chime and one white sweep on its ring), but those `skip` names (a quiet device at night). Returns where
        it went."""
        quiet = {n.lower() for n in (skip or [])}
        to = [sat for n, sat in self.satellites.items() if sat.notices and n.lower() not in quiet]
        took = await asyncio.gather(*(self._send_notice(sat, msg("doorbell")) for sat in to))
        sent = [sat.name for sat, ok in zip(to, took) if ok]
        if to:
            log.info("doorbell: to %s", ", ".join(sent) or "no voice device")
        return sent

    async def events_watch(self) -> None:
        """Takes alerts down when they expire (the screens also drop them at `expires_at`)."""
        while True:
            nxt = self.events.next_expiry()
            wait = 30.0 if nxt is None else min(max(nxt - self.services.now(), 0.5), 30.0)
            await asyncio.sleep(wait)
            try:
                await self.events.expire()
            except Exception:  # noqa: BLE001 - keep watching
                log.exception("events: expiry failed")

    async def to_screen(self, sat: str, t: str, **fields: Any) -> None:
        """To the device's paired screen, and to the device itself if it shows its own UI (caps.display)."""
        scr = self.screen_for(sat)
        if scr:
            await scr.send(msg(t, **fields))
        dev = self.satellites.get(sat)
        if dev and dev.display and t not in NOT_FOR_DISPLAY:
            await dev.send(msg(t, **fields))

    async def show_view(self, device: str, view: str, focus: str = "", reason: str = "asked") -> None:
        """A built-in view up on the device's paired screen (#89): the timers when asked about ("asked": 15 s over a
        page, for good over idle) or just set ("set": 5 s, then into its chip). A screen before 1.6 ignores it."""
        await self.to_screen(device, "show", view=view, focus=focus, reason=reason)

    async def _send_to_device(self, name: str, m: dict[str, Any]) -> bool:
        sat = self.satellites.get(name)
        if not sat:
            return False
        return await sat.send(msg(m["t"], **{k: v for k, v in m.items() if k != "t"}))

    # ------------------------------------------------------------------ the device's config
    def night_now(self) -> bool:
        n = self.cfg.night
        return is_night(self.services.now(), n.start_min, n.end_min, self.cfg.timezone)

    def device_config(self, device: str) -> dict[str, Any]:
        """`config` in welcome (and in `config` when it changes): turn timing, the wake floor, and the wake sound
        for this time of day (its night volume between night.start and night.end)."""
        dev = self.cfg.device(device)
        ws = dev.wake_sound if dev else WakeSound()
        return {"follow_up_s": self.cfg.turns.follow_up_seconds, "duck_db": 18,
                "max_turn_s": self.cfg.turns.max_turn_seconds, "min_wake_score": self.cfg.turns.min_wake_score,
                "wake_sound": ws.at(self.night_now())}

    async def push_config(self) -> list[str]:
        """Send `config` to each connected device whose config changed since it was last told (a save on the
        Devices page, night starting or ending). Returns the devices told."""
        told = []
        for name, sat in list(self.satellites.items()):
            if not sat.helloed:
                continue
            c = self.device_config(name)
            if c != sat.sent_config:
                sat.sent_config = c
                if await sat.send(msg("config", config=c)):
                    told.append(name)
        if told:
            log.info("config sent to %s (wake sound %s)", ", ".join(told),
                     "night" if self.night_now() else "day")
        return told

    async def night_watch(self) -> None:
        """Tell the devices when night starts and ends, so their wake sound changes volume on time."""
        while True:
            n = self.cfg.night
            now = self.services.now()
            wait = next_change(now, n.start_min, n.end_min, self.cfg.timezone) - now
            await asyncio.sleep(min(max(wait, 0) + 1.0, 3600.0))
            try:
                await self.push_config()
            except Exception as e:  # noqa: BLE001
                log.warning("config push failed: %s", e)

    def timers_payload(self, device: str) -> list[dict[str, Any]]:
        # in the order they were set: a screen never re-sorts them (by time left or ringing)
        return [t.public() for t in self.services.timers.list(device, order="set")]

    def rings_payload(self, device: str | None) -> list[dict[str, Any]]:
        """The ringing timers and alarms of `device`, for its paired screen: a ring belongs to the device it was set
        on and shows nowhere else (D104, Ryan's correction of 2026-12-21). A screen with no voice device gets none.
        "Stop the timer" said to any other device still stops it (see stops_a_ring_elsewhere)."""
        out = []
        if not device:
            return out
        for t in self.services.timers.list(device, order="set"):
            if t.ringing:
                d = self._dev(t.device)
                out.append({"id": t.id, "kind": t.kind, "name": t.name, "label": t.label, "clock": t.clock,
                            "duration_s": t.duration_s, "ends_at": t.ends_at, "device": t.device,
                            "room": (d.room if d else "") or ""})
        return out

    async def _rings_changed(self) -> None:
        # One at a time, the list taken inside the lock: a later change never goes out before an earlier one, and
        # the last list sent is the store's latest.
        async with self._rings_lock:
            for scr in list(self.screens.values()):
                rings = self.rings_payload(scr.satellite)
                if rings == self._rings_sent.get(scr.name):
                    continue
                self._rings_sent[scr.name] = rings
                await scr.send(msg("rings", list=rings))

    async def _extend(self, device: str, m: dict[str, Any]) -> None:
        """+1 min: add `s` seconds (default 60) to one of this device's timers; a ringing one runs again."""
        t = self.services.timers.get(str(m.get("id") or ""))
        if t is None or t.device != device:
            return
        try:
            secs = float(m.get("s") or 60)
        except (TypeError, ValueError):
            return
        await self.services.timers.extend(t.id, secs)

    def _ring_event(self, device: str) -> asyncio.Event:
        return self._ring_events.setdefault(device, asyncio.Event())

    async def _timers_changed(self, device: str) -> None:
        self._ring_event(device).set()
        sat = self.satellites.get(device)
        lst = self.timers_payload(device)
        if sat:
            await sat.send(msg("timers", list=lst))
        await self.to_screen(device, "timers", list=lst)
        await self._rings_changed()

    async def _timer_rang(self, t) -> None:
        sat = self.satellites.get(t.device)
        if sat:
            await self._maybe_alert(sat)

    async def _maybe_alert(self, sat: Satellite, delay: float = 0.0) -> None:
        """Open an alert turn (mic on, no wake word needed) while a timer rings, so "stop" or "OK" is heard.
        The device rings by itself from ends_at; this only adds the spoken name and the voice stop."""
        if delay:
            await asyncio.sleep(delay)
        if self.satellites.get(sat.name) is not sat or sat.turn or sat.muted:
            return
        if self.services.timers.ringing(sat.name):
            await self.start_turn(sat, wake={"alert": True}, alert=True)

    async def _sound_state_changed(self, device: str, d) -> None:
        await self.to_screen(device, "sound", playing=d.playing, sound=d.sound, volume=d.volume, ends_at=d.ends_at)

    def sounds_msg(self, device: str) -> str:
        d = self.services.sounds.dev(device)
        return msg("sounds", catalog=self.services.catalog.screen_catalog(set(d.holds)),
                   default=self.services.catalog.default, last=d.last)

    # ------------------------------------------------------------------ satellite messages
    async def satellite_connected(self, name: str, link: Any, remote: str = "") -> Satellite | None:
        cfg = self.cfg.device(name)
        if cfg is None:
            return None
        # The swap happens before any await, so two links upgrading at once can't both replace the same old one and
        # leave one of them open but not in self.satellites.
        sat = Satellite(name=name, cfg=cfg, link=link, screen_mute=self._screen_mute.get(name, False),
                        remote=remote)
        old = self.satellites.get(name)
        self.satellites[name] = sat
        if old:
            # The new link wins (a device that restarted or lost Wi-Fi is back before its old link is seen dead).
            # From another address it is two devices on one token, or someone else holding it (#24): said loudly,
            # and kept for the Devices page.
            if self.links.took_over(name, remote, old.remote):
                log.warning("%s: a link from %s took over the open one from %s (%d from another address in the "
                            "last hour): two devices with one token?", name, remote or "?", old.remote or "?",
                            self.links.recent(name))
            else:
                log.info("%s: a new link from %s replaced the open one", name, remote or "?")
            await self._end_turn(old, "cancelled", notify=False, why="taken_over")
            try:
                await old.link.close(code=CLOSE_TAKEN_OVER, message=b"another link for this device took over")
            except Exception:  # noqa: BLE001
                pass
        return sat

    async def satellite_disconnected(self, sat: Satellite) -> None:
        if self.satellites.get(sat.name) is not sat:
            return
        await self._end_turn(sat, "cancelled", notify=False, why="disconnected")
        del self.satellites[sat.name]
        self.services.sounds.device_offline(sat.name)
        if self.services.media is not None:
            await self.services.media.device_offline(sat.name)
        await self.to_screen(sat.name, "satellite", online=False)

    @staticmethod
    def _media_caps(sat: Satellite) -> Any:
        """caps.media from its hello, unless the owner switched music off on it (`off: [media]`, D124)."""
        return None if "media" in sat.cfg.off else sat.caps.get("media")

    async def apply_off(self, name: str) -> None:
        """The owner changed what's switched off on a linked device: its music player comes or goes now, and
        alerts on its ring follow at once (Satellite.notices reads the config)."""
        sat = self.satellites.get(name)
        if sat is None or not sat.helloed or self.services.media is None:
            return
        media = self._media_caps(sat)
        if media is None:
            await self.services.media.device_offline(name)
        else:
            await self.services.media.device_hello(name, media, sat.diag, name, self._room(name))

    def device_caps(self, name: str) -> dict[str, dict[str, Any]]:
        """What a voice device can do now (core/capabilities.py, D124): its hello if linked, its board otherwise,
        less what the owner switched off. The voice engine has no screen reports: those are the screens engine's."""
        sat = self.satellites.get(name)
        return caps_for(self.cfg, name, sat if sat is not None and sat.helloed else None,
                        board=sat.board if sat else "", fw=sat.fw if sat else "")

    def device_rooms(self) -> dict[str, str]:
        """Every device the voice engine knows and its room (rooms_of)."""
        return rooms_of(self.cfg)

    async def satellite_message(self, sat: Satellite, m: dict[str, Any]) -> None:
        sat.last_seen = time.monotonic()
        t = m["t"]
        if not sat.helloed and t not in ("hello", "ping", "pong"):
            raise Refused(CLOSE_HELLO_FIRST, f"hello must come first (got {t[:40]!r})")
        if t.startswith("fw.") and self.firmware is not None and self.firmware.on_message("voice", sat.name, m):
            return
        if t == "hello":
            sat.proto = check_proto(m)          # raises Refused on another major
            if sat.proto is None and not sat.helloed:
                log.warning("%s: hello without proto (a client from before protocol versions); taken as 1.0",
                            sat.name)
            sat.helloed = True
            sat.fw = str(m.get("fw", ""))
            sat.board, sat.variant = _image_id(m.get("board")), _image_id(m.get("variant"))
            sat.mute = bool(m.get("mute"))
            caps = m.get("caps") or {}
            if not isinstance(caps, dict):
                caps = {}
            sat.caps = {k: v for k, v in caps.items() if k != "sounds"}
            sat.wake_words = list(caps.get("wake_words") or [])
            sat.display = bool(caps.get("display"))
            sat.notices_cap = bool(caps.get("notices"))
            sat.lead_s = lead_for(caps.get("playout_s"))
            diag = parse_diag(m.get("diag"))
            sat.diag = {**diag, "at": self.services.now()} if diag else {}
            if diag:
                log.info("%s: hello, %s; %s", sat.name, sat.fw or "no fw", diag_line(diag))
            self.services.sounds.device_hello(sat.name, caps, m.get("sound"))
            if isinstance(m.get("sound"), dict):
                # what it was playing as it linked: a sleep sound that kept going through a server restart (#137)
                log.info("%s: sound at hello: %s", sat.name, sound_line(self.services.sounds.dev(sat.name)))
            if self.services.media is not None:
                # caps.media (1.9): a music player for it, in the format the server picks for its link and board
                await self.services.media.device_hello(sat.name, self._media_caps(sat), diag, sat.name,
                                                       self._room(sat.name))
            timers = self.timers_payload(sat.name)
            sat.sent_config = self.device_config(sat.name)
            await sat.send(msg("welcome", proto=PROTO, server_time=self.services.now(), config=sat.sent_config,
                               timers=timers))
            await self.to_screen(sat.name, "satellite", online=True)
            await self.to_screen(sat.name, "mute", **self.mute_fields(sat))
            d = self.services.sounds.dev(sat.name)
            await self.to_screen(sat.name, "sound", playing=d.playing, sound=d.sound, volume=d.volume,
                                 ends_at=d.ends_at)
            scr = self.screen_for(sat.name)
            if scr:
                await scr.send(self.sounds_msg(sat.name))
            if sat.display:
                await sat.send(self.sounds_msg(sat.name))
            if sat.display or sat.notices:
                await self._replay_notices(sat.name, sat)
            await self._maybe_alert(sat)
            self.services.reminders.poke()
        elif t == "wake":
            if sat.muted or sat.turn:
                return
            try:
                score = float(m.get("score") or 0)
            except (TypeError, ValueError):
                score = 0.0
            floor = self.cfg.turns.min_wake_score
            pre_ms = m.get("pre_ms")
            preroll = isinstance(pre_ms, int) and not isinstance(pre_ms, bool) and 0 <= pre_ms <= 5000
            if score < floor:
                # a near miss (a video, a meeting): the device fired on its own lower threshold; no turn, no chime
                log.info("%s: wake %r at score %.3f is below min_wake_score %.2f; ignored",
                         sat.name, str(m.get("word") or "")[:40], score, floor)
                if preroll:
                    await sat.send(msg("turn_reject", reason="low_score"))    # so it stops sending the audio
                return
            now = time.monotonic()
            ptt = str(m.get("word") or "") == "push_to_talk"     # a button press is meant: never another's words
            why = None if ptt else self._wake_loses(sat, now)
            if why:
                log.info("%s: wake %r at score %.3f rejected: %s", sat.name, str(m.get("word") or "")[:40], score, why)
                await sat.send(msg("turn_reject", reason="other_device"))
                return
            if preroll and (sat.pending is None or sat.name not in self._wakes):
                # a new wake's audio; a second wake inside the same window keeps the first one's (the device
                # sends no second pre-roll), but nothing left from an earlier wake is ever carried over
                sat.pending, sat.pending_pre = [], pre_ms // 20
            elif not preroll and sat.name not in self._wakes:
                sat.pending = None
            prev = self._wakes.get(sat.name) or {}
            if not preroll and sat.pending is not None and "pre_ms" in prev:
                pre_ms, preroll = prev["pre_ms"], True      # a second wake in the window: the first one's audio
            self._wakes[sat.name] = {"word": m.get("word"), "score": score, "at": m.get("at"), "rx": now,
                                     **({"pre_ms": pre_ms} if preroll else {})}
            if self._arbiter is None or self._arbiter.done():
                self._arbiter = asyncio.create_task(self._arbitrate())
        elif t == "mute":
            sat.mute = bool(m.get("state"))
            await self._mute_changed(sat)
        elif t == "turn_end":
            if sat.turn and (m.get("turn") is None or (int(m["turn"]) & 0xFF) == (sat.turn.number & 0xFF)):
                reason = m.get("reason") if isinstance(m.get("reason"), str) and _DEVICE_WORD.fullmatch(
                    m["reason"]) else "cancelled"
                # 1.14: what ended it there (stop_word, button); a device before that says nothing
                by = m.get("by") if isinstance(m.get("by"), str) and _DEVICE_WORD.fullmatch(m["by"]) else ""
                log.info("%s: the device ended turn %d (%s%s)", sat.name, sat.turn.number, reason,
                         f", {by}" if by else "")
                await self._end_turn(sat, reason, notify=False, why=f"{reason} (device{': ' + by if by else ''})")
        elif t == "sound.state":
            d = self.services.sounds.dev(sat.name)
            before = _sound_key(d)
            await self.services.sounds.device_state(sat.name, m)
            if _sound_key(d) != before:
                log.info("%s: sound: %s", sat.name, sound_line(d))
        elif t == "diag":
            # its health while linked (1.10, #166): every 10 minutes, and after a sleep sound starts or stops or a
            # download ends
            diag = parse_diag(m.get("diag"))
            if diag:
                # the hello's drop (1.13) stays until the next hello: the Devices page says why the link last ended
                kept = {"drop": sat.diag["drop"]} if "drop" in (sat.diag or {}) and "drop" not in diag else {}
                sat.diag = {**diag, **kept, "at": self.services.now()}
                why = m.get("why")
                why = why if isinstance(why, str) and _DIAG_WHY.fullmatch(why) else "?"
                log.info("%s: health (%s), %s", sat.name, why, diag_line(diag))
        elif t == "media.state":
            if self.services.media is not None:
                await self.services.media.device_state(sat.name, m)
        elif t == "sound.fetched":
            self.services.sounds.device_fetched(sat.name, m)
        elif t == "sound.dropped":
            self.services.sounds.device_dropped(sat.name, m)
        elif t == "notice.ack" and m.get("id"):
            await self.events.close([str(m["id"])], "acked", by=sat.name)   # Got it on its own display
        elif t == "timer.rang":
            if m.get("id"):
                await self.services.timers.rang(str(m["id"]))
        elif t == "timer.stop":
            room = self._room(sat.name)
            if room:
                self._ring_stopped[room] = (sat.name, time.monotonic())
                # wakes from the same words already queued on other devices here lose too: all of them taken out
                # of the queue (and their audio dropped) before any send can yield to the arbiter
                losers = [n for n, w in self._wakes.items()
                          if n != sat.name and self._room(n) == room and w.get("word") != "push_to_talk"]
                for name in losers:
                    del self._wakes[name]
                    if name in self.satellites:
                        self.satellites[name].pending = None
                for name in losers:
                    if name in self.satellites:
                        await self.satellites[name].send(msg("turn_reject", reason="other_device"))
            ids = m.get("ids")
            await self.services.timers.dismiss(sat.name, [str(i) for i in ids] if ids else None)
        elif t == "timer.snooze":
            # a snooze button: ringing alarms come back in 9 minutes; a ringing timer just stops
            await snooze(self.services.timers, sat.name)
        elif t == "timer.extend":
            await self._extend(sat.name, m)
        elif t == "ping":
            await sat.send(msg("pong"))
        elif t == "pong":
            pass
        else:
            log.info("%s: unknown message %s", sat.name, t)

    def satellite_audio(self, sat: Satellite, turn: int, pcm: bytes) -> None:
        """A mic frame. Raises Refused before hello or for a frame that isn't 20 ms (640 bytes): the VAD, the
        speech-start count and the quiet timer all count frames as 20 ms."""
        if not sat.helloed:
            raise Refused(CLOSE_HELLO_FIRST, "hello must come first (got audio)")
        if len(pcm) != FRAME_BYTES:
            raise Refused(CLOSE_BAD_FRAME, f"mic frames must be {FRAME_BYTES} bytes of PCM (got {len(pcm)})")
        at = sat.turn
        if sat.muted:
            return
        if (turn & 0xFF) == 0:
            # a wake's audio before the device knows its turn number (protocol 1.4)
            if at is None:
                if sat.pending is not None and len(sat.pending) < PENDING_MAX_FRAMES:
                    sat.pending.append(pcm)
                return
            if at.preroll and not at.numbered:
                self._preroll_frame(at, pcm)
            return
        elif at is None or (turn & 0xFF) != (at.number & 0xFF) or at.typed:
            return              # a typed turn's room audio is never heard, recorded or kept (D134)
        else:
            at.numbered = True
            self._verify_frame(at, pcm)     # the pre-roll is in: the half second after it may still be wanted
        self._mic_frame(at, pcm)

    def _preroll_frame(self, at: ActiveTurn, pcm: bytes) -> None:
        """A turn-0 frame of the wake that opened this turn: the wake word's part is kept for who is talking, the
        rest (the margin and what followed) goes on like any mic frame."""
        at.pre_seen += 1
        self._verify_frame(at, pcm)
        if at.pre_seen <= at.pre_cut:
            at.wake_pcm.extend(pcm)
        else:
            self._mic_frame(at, pcm)

    def _verify_frame(self, at: ActiveTurn, pcm: bytes) -> None:
        """A frame of the wake's audio for the check: the whole pre-roll, then VERIFY_AFTER_FRAMES of what came after
        it (turn-0 frames or the turn's own), and then the check starts."""
        if not at.verify_word:
            return
        at.verify_pcm.extend(pcm)
        if len(at.verify_pcm) >= (at.pre_total + VERIFY_AFTER_FRAMES) * FRAME_BYTES:
            self._start_check(at)

    def _start_check(self, at: ActiveTurn) -> None:
        """The wake's audio is in: check the wake word on a worker thread, while the turn already goes on."""
        target, wc = at.verify_target, self.services.wake_check
        pcm, at.verify_pcm, word, at.verify_word = bytes(at.verify_pcm), bytearray(), at.verify_word, ""
        if target is None or target.done() or wc is None:
            return
        job = asyncio.get_running_loop().run_in_executor(None, wc.check, pcm, word)

        def done(f: asyncio.Future) -> None:
            if target.done():
                return
            if f.cancelled():
                target.cancel()
            elif f.exception() is not None:
                target.set_exception(f.exception())
            else:
                target.set_result(f.result())
        job.add_done_callback(done)

    def _mic_frame(self, at: ActiveTurn, pcm: bytes) -> None:
        """One 20 ms frame of the open turn: the recording, the VAD, and the STT queue or the pre-speech ring."""
        sat = at.sat
        if at.recorder:
            at.recorder.add_mic(pcm)
        speech = at.vad(pcm)
        now = time.monotonic()
        at.speech_frames = at.speech_frames + 1 if speech else 0
        if speech:
            at.last_speech = now
        sustained = at.speech_frames >= SPEECH_START_FRAMES      # a click or a knock is shorter than this
        if at.phase == "listening":
            at.queue.put_nowait(pcm)
            if at.alert:
                # the alert turn's last 500 ms, kept for the next listen if this one hears nothing: what was said
                # while the STT closed (its final commit) never reaches it otherwise (#224, agy on #225)
                at.ring.append(pcm)
            if sustained:
                at.speech.set()
            if now - at.last_level >= 0.1:
                at.last_level = now
                asyncio.create_task(self.to_screen(sat.name, "level", db=round(level_db(pcm), 1)))
        else:
            if at.phase in ("follow_up", "alert") and now < at.guard_until:
                at.speech_frames = 0        # the reply's echo tail: not words, and not the words' start either
                return
            at.ring.append(pcm)
            if at.phase in ("follow_up", "alert") and sustained:
                at.speech.set()
            elif at.phase == "speaking" and self.barge_in and sustained:
                at.exchange_cancel.set()      # barge-in: someone spoke over the reply for 200 ms

    # ------------------------------------------------------------------ arbitration and turns
    async def _false_wake(self, at: ActiveTurn, rec: TurnRecord) -> bool:
        """The wake check's verdict, written into the turn log's `wake` (scores only, never audio: the spotter's best
        score and its threshold too). True when it rejected the wake and turns.wake_verify is enforce; a miss on a
        short pre-roll is no verdict (wakecheck.settle) and never rejects."""
        fut, at.verify = at.verify, None
        try:
            try:
                v = await asyncio.wait_for(asyncio.shield(fut), VERIFY_WAIT_S)
            except asyncio.TimeoutError:
                if not at.verify_word or len(at.verify_pcm) < at.pre_total * FRAME_BYTES:
                    raise
                # the whole pre-roll is in, but not all the audio after it (the mic stopped): check what there is
                self._start_check(at)
                v = await asyncio.wait_for(asyncio.shield(fut), VERIFY_WAIT_S)
        except Exception as e:  # noqa: BLE001 - a check that fails or is late never holds a turn back
            v = {"passed": None, "reason": "late" if isinstance(e, asyncio.TimeoutError) else f"error: {e}"[:80]}
        v = settle_wake_check(v, at.pre_total * 20)     # a pre-roll too short to hold the word: no verdict (D152)
        mode = self.cfg.turns.wake_verify
        rec.wake = {**rec.wake, "verify": {**v, "mode": mode}}
        at.wake["verify"] = rec.wake["verify"]
        if v.get("reason") == "short_preroll":
            log.info("%s: the wake check missed a %s wake on a %d ms pre-roll: no verdict (score %s)", at.sat.name,
                     at.wake.get("word"), v.get("pre_ms"), v.get("score"))
        if v.get("passed") is False:
            log.info("%s: the wake check rejected a %s wake (%s, score %s, threshold %s)", at.sat.name,
                     at.wake.get("word"), mode, v.get("score"), v.get("threshold"))
            if mode == "enforce":
                at.false_wake = True
                return True
        return False

    async def _quiet_wake(self, at: ActiveTurn) -> None:
        """A wake that nobody spoke after: no exchange ran, so its wake check verdict gets a turn log row of its
        own (scores only, no audio). Quiet false wakes are what log mode is there to count."""
        sat = at.sat
        rec = TurnRecord(id=new_turn_id(), started_at=time.time(), session=self._session_of(sat.name),
                         device=sat.name, room=sat.cfg.room, fw=sat.fw, error="no speech",
                         wake={**at.wake, "tap": at.tap, "exchange": 0})
        await self._false_wake(at, rec)
        self.turnlog.save(rec)

    def _dev(self, name: str) -> DeviceConfig | None:
        sat = self.satellites.get(name)
        return self.cfg.device(name) or (sat.cfg if sat else None)

    def _room(self, name: str) -> str:
        """The device's earshot group for arbitration: `earshot:` if set, else its room."""
        d = self._dev(name)
        return ((d.earshot or d.room) or "").strip().lower() if d else ""

    def _priority(self, name: str) -> int:
        d = self._dev(name)
        return d.wake_priority if d else 0

    def _wake_loses(self, sat: Satellite, now: float) -> str | None:
        """Why a device's wake can't open a turn though the device itself is free (#83), or None.
        - Late: another device's wake opened a turn less than late_wake_ms ago. It is the same words, heard late
          (a slower wake engine or link), anywhere in the house.
        - Busy room: another device in the same room is in a turn (follow-up and alert turns too). The person is
          talking to that one, and this device may be hearing its reply."""
        late = self.cfg.turns.late_wake_ms / 1000
        w = self._last_win
        if late > 0 and w and w[0] != sat.name and now - w[1] < late:
            return f"{w[0]} opened a turn for a wake {int((now - w[1]) * 1000)} ms earlier"
        room = self._room(sat.name)
        stop = self._ring_stopped.get(room) if room else None
        if late > 0 and stop and stop[0] != sat.name and now - stop[1] < late:
            # the wake word stopped a ring on another device here (it sent timer.stop, no wake): the same words
            return f"{stop[0]} in the same room stopped a ring with the wake word {int((now - stop[1]) * 1000)} ms earlier"
        if room:
            for other in self.satellites.values():
                if other is not sat and other.turn is not None and self._room(other.name) == room:
                    return f"{other.name} in the same room is in a turn"
        return None

    def _snr(self, name: str) -> float | None:
        """Speech over noise of this device's wake, from its pre-roll, with its wake_bias_db; None without one."""
        sat = self.satellites.get(name)
        if sat is None or not sat.pending:
            return None
        snr = wake_snr_db(sat.pending[:sat.pending_pre] if sat.pending_pre else [])
        d = self._dev(name)
        return None if snr is None else snr + (d.wake_bias_db if d else 0.0)

    def _rank(self, wakes: dict[str, dict[str, Any]]) -> list[str]:
        """A push-to-talk press first (someone chose that device), then the highest wake_priority. Within it, when
        every device measured its wake's speech over noise (the pre-roll), the loudest over its room wins, and those
        within snr_tie_db of it are a tie: a ringing device, then the room used last, then the higher score, then the
        first wake. Otherwise: score, then room used last (scores from different wake engines don't compare, which
        is why priority comes first)."""
        last = (self.last_room or "").strip().lower()
        for n, w in wakes.items():
            w["snr_db"] = self._snr(n)
        groups: dict[tuple[int, int], list[str]] = {}
        for n, w in wakes.items():
            groups.setdefault((1 if w.get("word") == "push_to_talk" else 0, self._priority(n)), []).append(n)

        def room_last(n: str) -> int:
            # last_room is the physical room of the last turn, not the earshot group
            d = self._dev(n)
            return 0 if last and d and (d.room or "").strip().lower() == last else 1

        out: list[str] = []
        for key in sorted(groups, reverse=True):
            names = groups[key]
            if len(names) > 1 and all(wakes[n]["snr_db"] is not None for n in names):
                best = max(wakes[n]["snr_db"] for n in names)
                tie = self.cfg.turns.snr_tie_db
                ringing = lambda n: 0 if self.services.timers.ringing(n) else 1   # noqa: E731
                head = sorted((n for n in names if wakes[n]["snr_db"] >= best - tie), key=lambda n: (
                    ringing(n), room_last(n), -wakes[n]["score"], wakes[n]["rx"], -wakes[n]["snr_db"]))
                rest = sorted((n for n in names if n not in head), key=lambda n: -wakes[n]["snr_db"])
                names = head + rest
            else:
                names.sort(key=lambda n: (-wakes[n]["score"], room_last(n), wakes[n]["rx"]))
            out += names
        return out

    def _preferred_idle(self, winner: str, woke: set[str]) -> bool:
        """An idle, unmuted device in the winner's room with a higher wake_priority that hasn't woken (yet)."""
        room, prio = self._room(winner), self._priority(winner)
        return bool(room) and any(
            n not in woke and o.helloed and not o.muted and o.turn is None and self._room(n) == room
            and self._priority(n) > prio for n, o in self.satellites.items())

    async def _arbitrate(self) -> None:
        await asyncio.sleep(self.cfg.turns.arbitration_ms / 1000)
        top = self._rank(self._wakes)[0] if self._wakes else None
        # only a winner that holds its audio (it sent pre_ms, protocol 1.4) can wait: anything else opens its mic
        # at turn_start, and the wait would cut the start of the request
        if top and self.cfg.turns.priority_wait_ms > 0 and "pre_ms" in self._wakes[top] and \
                self._wakes[top].get("word") != "push_to_talk" and \
                self._preferred_idle(top, set(self._wakes)):
            await asyncio.sleep(self.cfg.turns.priority_wait_ms / 1000)
        wakes, self._wakes = self._wakes, {}
        if not wakes:
            return
        ranked = self._rank(wakes)
        winner = ranked[0]
        self._last_win = (winner, wakes[winner]["rx"])
        if len(ranked) > 1:
            # what was weighed, for the turn log (scores only)
            wakes[winner]["arbitration"] = [{"device": n, "score": round(wakes[n]["score"], 3),
                                             "snr_db": wakes[n].get("snr_db"), "priority": self._priority(n)}
                                            for n in ranked]
            log.info("arbitration: %s won over %s", winner, ", ".join(ranked[1:]))
        for name in ranked[1:]:
            sat = self.satellites.get(name)
            if sat:
                sat.pending = None
                await sat.send(msg("turn_reject", reason="other_device"))
        sat = self.satellites.get(winner)
        if sat:
            await self.start_turn(sat, tap=False, wake=wakes[winner])

    async def start_turn(self, sat: Satellite, tap: bool = False, wake: dict[str, Any] | None = None,
                         alert: bool = False, text: str | None = None) -> ActiveTurn | None:
        # a wake's held audio belongs to this turn or to none: never kept for a later one
        pending, sat.pending = sat.pending, None
        if sat.muted or sat.turn:
            return None
        sat.turn_no = sat.turn_no % 255 + 1          # 1..255; 0 is for announcements
        at = ActiveTurn(number=sat.turn_no, sat=sat, tap=tap, wake=dict(wake or {}), alert=alert)
        local = self.local_speech_for(sat.name, at.wake)
        if local:
            at.wake["local_speech"] = local       # the turn log says so; its speech is Parakeet's and Supertonic's
        else:
            at.wake.pop("local_speech", None)
        sat.turn = at
        at.typed = text is not None
        if self.firmware is not None and text is None:  # never update during a voice turn: stop a download under way
            # (text_turn refuses while one is under way: a token may not cancel an update, D133)
            await self.firmware.turn_started(sat.name, self.display_screen_for(sat.name))
        if alert:
            at.phase = "alert"
            await sat.send(msg("turn_start", turn=at.number, alert=True))
            at.task = speech_mode.task(self._run_alert(at), local)
            return at
        self.last_room = sat.cfg.room
        if text is not None:
            # a typed command (D134): no listening, straight to thinking; the mic frames the device streams after
            # turn_start are not heard (only the listening phase queues them), and no follow-up window opens
            at.phase = "thinking"
            sent = await sat.send(msg("turn_start", turn=at.number))
            if at.cancelled.is_set() or sat.turn is not at:
                return None      # muted, gone or taken over while turn_start was sent: its turn_end went out
            sent = sent and await sat.send(msg("thinking"))
            if not sent and sat.turn is at:
                await self._end_turn(sat, "error", notify=False, why="the device didn't take turn_start")
            if at.cancelled.is_set() or sat.turn is not at:
                return None      # muted, gone or taken over while the sends waited: nothing runs
            await self.to_screen(sat.name, "state", phase="thinking", turn=at.number)
            if at.cancelled.is_set() or sat.turn is not at:
                return None
            at.task = speech_mode.task(self._run_text(at, text), local)
            return at
        # the held audio goes into the turn before anything is awaited: frames that arrive while a send waits
        # then come after it, in order (review on #100)
        if pending is not None and not tap and wake and "pre_ms" in wake:
            # the wake's audio so far: the wake word is kept for who is talking and cut from what the STT hears,
            # all but its last PREROLL_MARGIN_FRAMES (a request said straight after it keeps its first word)
            # The pre-roll may still be uploading (a slow link): its frames that come later are split the same way
            at.preroll = True
            at.pre_cut = max(0, sat.pending_pre - PREROLL_MARGIN_FRAMES)
            at.pre_total = sat.pending_pre
            wc = self.services.wake_check
            word = str(wake.get("word") or "")
            if wc is not None and self.cfg.turns.wake_verify != "off" and at.pre_total and word != "push_to_talk":
                # the second check runs once the whole pre-roll is in (_preroll_frame), on a worker thread
                at.verify_word = word
                at.verify = at.verify_target = asyncio.get_running_loop().create_future()
            for f in pending:
                self._preroll_frame(at, f)
        await sat.send(msg("turn_start", turn=at.number, **({"tap": True} if tap else {})))
        await sat.send(msg("listening"))
        await self.to_screen(sat.name, "state", phase="listening", turn=at.number)
        at.task = speech_mode.task(self._run(at), local)
        return at

    # ---- local speech only (D155): test traffic never reaches ElevenLabs
    def set_test_mode(self, name: str, minutes: float) -> float:
        """Test mode on a device for `minutes` (at most TEST_MODE_MAX_MIN; 0 or less turns it off): every turn that
        starts on it meanwhile, spoken or typed, and every announcement it plays, is heard by Parakeet and spoken by
        Supertonic. It ends by itself, and a restart ends it. Returns when it ends (time.time()), 0 for off."""
        if minutes <= 0:
            if self.test_mode.pop(name, None) is not None:
                log.info("%s: test mode off (local speech only ends)", name)
            return 0.0
        minutes = min(float(minutes), float(speech_mode.TEST_MODE_MAX_MIN))
        until = time.time() + minutes * 60
        self.test_mode[name] = until
        log.info("%s: test mode on for %.0f min: local speech only (Parakeet and Supertonic, never ElevenLabs)",
                 name, minutes)
        return until

    def test_mode_until(self, name: str) -> float:
        """When the device's test mode ends (time.time()), 0 when it is off; an ended one is forgotten here."""
        until = self.test_mode.get(name, 0.0)
        if until and until <= time.time():
            self.test_mode.pop(name, None)
            log.info("%s: test mode ended (its time was up)", name)
            return 0.0
        return until

    def local_speech_for(self, name: str, wake: dict[str, Any] | None = None) -> str:
        """Why a turn (or an announcement) on `name` must use local speech only, "" when it needn't: the turn asked
        (a typed command's or an API's `local_speech`), or the device is in test mode."""
        if (wake or {}).get("local_speech"):
            v = (wake or {})["local_speech"]
            return v if isinstance(v, str) else "requested"
        if self.test_mode_until(name):
            return "test mode"
        return speech_mode.from_env()         # never the calling task's flag: that was another turn's

    async def text_turn(self, name: str, text: str, by: str = "", local_speech: bool = False) -> dict[str, Any]:
        """A typed command into a device's voice session, as if it had been said there (D134): one exchange on the
        device's agent and conversation, the reply spoken on the device and shown on its screen, then the turn ends
        (no follow-up window). `by` (the API token's name) goes into the turn log's wake. `local_speech`: test traffic,
        spoken by Supertonic and never ElevenLabs (D155), as in the device's test mode. Raises TextTurnRefused when
        the device is not linked, is muted, or has a turn open; returns what was heard, said and done."""
        sat = self.satellites.get(name)
        if sat is None or not sat.helloed:
            raise TextTurnRefused("offline", f"{name} is not connected")
        if sat.muted:
            raise TextTurnRefused("muted", f"{name} is muted")
        arbitrating = self._arbiter is not None and not self._arbiter.done()
        if sat.turn is not None or sat.pending is not None or name in self._wakes or arbitrating:
            raise TextTurnRefused("busy", f"{name} is in a conversation")     # or a wake is being arbitrated
        if self.firmware is not None and self.firmware.updating(name, self.display_screen_for(name)):
            raise TextTurnRefused("updating", f"{name} is taking a firmware update")
        by = by[:64]
        t0 = time.monotonic()
        at = await self.start_turn(sat, wake={"typed": True, **({"by": by} if by else {}),
                                              **({"local_speech": "requested"} if local_speech else {})}, text=text)
        if at is None:
            raise TextTurnRefused("busy", f"{name} couldn't start the turn (muted, gone or in a conversation)")
        log.info("%s: typed command%s (%d characters), turn %d", name, f" from {by}" if by else "", len(text),
                 at.number)       # the words are in the turn log, under its own access and retention
        if at.task is not None:
            await asyncio.wait({at.task})      # a caller that goes away doesn't cut the device's turn short
        rec = at.recorder.rec if at.recorder is not None else None
        ended = at.end_reason or ""
        out: dict[str, Any] = {"ok": rec is not None and not rec.error and ended == "done", "device": name,
                               "ended": ended, "ms": round((time.monotonic() - t0) * 1000),
                               "local_speech": str(at.wake.get("local_speech") or "")}
        if rec is not None:
            # what was said aloud in the room and which tools ran, never their results: a whole-API token can't
            # read the turn log (D126), so it gets no more of a tool's answer than the room heard; an error is only
            # its kind (the message can carry a vendor's or a tool's words)
            out.update(turn=rec.id, heard=rec.heard, reply=rec.reply,
                       error=rec.error.split(":", 1)[0].strip() if rec.error else "",
                       tools=[{"name": c.get("name"), "ok": _tool_ok(c)} for c in rec.tool_calls])
        return out

    async def _run_text(self, at: ActiveTurn, text: str) -> None:
        sat = at.sat
        try:
            await self._exchange(at, 0, typed=text)
            if not at.cancelled.is_set():
                await self._end_turn(sat, "done")
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001
            log.exception("typed turn failed")
            self._log_failed(at, e)
            if sat.turn is at:
                await self._end_turn(sat, "error")

    async def cancel_turn(self, sat: Satellite, reason: str = "cancelled", why: str = "") -> None:
        await self._end_turn(sat, reason, why=why)

    async def _end_turn(self, sat: Satellite, reason: str, notify: bool = True, why: str = "") -> None:
        at = sat.turn
        if at is None:
            return
        sat.turn = None
        self.turn_ended_at[sat.name] = time.monotonic()
        at.end_reason = reason
        at.end_why = why or reason
        dc = self.convs.get(sat.name)
        if dc is not None:
            dc.conv.enroll = None        # an enrollment lives inside one conversation; the audio is dropped
        at.cancelled.set()
        at.exchange_cancel.set()
        at.queue.put_nowait(None)
        if at.task and at.task is not asyncio.current_task():
            at.task.cancel()
        if notify:
            await sat.send(msg("stop_playback", turn=at.number))
            await sat.send(msg("turn_end", turn=at.number, reason=reason))
        await self.to_screen(sat.name, "state", phase="idle", turn=at.number)
        self.turn_done.set()
        ringing = self.services.timers.ringing(sat.name) if reason != "muted" else []
        if ringing:
            # Something still rings, so voice must still be able to stop it: after a normal turn (a timer rang
            # during it), after an alert turn the device or screen cancelled, and after any alert turn if a timer
            # it never named rings now (it rang just as the turn ended). An alert turn that ended itself after
            # ALERT_MAX_EXCHANGES (noise) is not reopened for timers it already named; the wake word still works.
            named = self._announced.get(sat.name, set())
            if not at.alert or reason == "cancelled" or any(t.id not in named for t in ringing):
                asyncio.create_task(self._maybe_alert(sat, ALERT_REOPEN_S if at.alert else 0.0))
        self.services.reminders.poke()                      # a reminder that came due during the turn

    def _log_failed(self, at: ActiveTurn, e: BaseException | None) -> None:
        """A turn that failed outside its exchange's own handling: the exchange's row says so, not in_progress."""
        rec = at.recorder.rec if at.recorder is not None else None
        if rec is None or rec.status != "in_progress":
            return
        rec.error = rec.error or (f"{type(e).__name__}: {e}" if e else "turn failed")
        try:
            self.turnlog.save(at.recorder.finish())
        except Exception:  # noqa: BLE001
            log.exception("turn log")

    def _context(self, sat: Satellite) -> str:
        return describe_now(self.services, sat.name, sat.cfg.room, this_device=self.spoken_name(sat))

    def spoken_name(self, sat: Satellite) -> str:
        """What a voice device that isn't a nightstand is called in a reply: its devices.yaml `name`, else its
        room and board ("the office Satellite1"); "" for a nightstand (or a device that hasn't said its board)."""
        board = BOARD_WORDS.get(sat.board or "")
        if not board:
            return ""
        return sat.cfg.label or (f"the {sat.cfg.room} {board}" if sat.cfg.room else f"the {board}")

    def _conversation(self, name: str) -> DeviceConversation:
        dc = self.convs.get(name)
        if dc is None or time.monotonic() - dc.last > HISTORY_KEEP_S:
            old = dc
            dc = DeviceConversation()
            log_ = getattr(self, "turnlog", None)
            if old is None and log_ is not None:     # none since the server started: one a restart cut into goes on
                resume_conversation(log_, name, dc, HISTORY_KEEP_S)
            carry_over(old.conv if old else None, dc.conv)      # what "send that to my phone" can still send
            self.convs[name] = dc
        return dc

    def _session_of(self, name: str) -> str:
        """The turn log session for a row that is not an exchange (a quiet wake, an announcement): the device's
        conversation if one is under way, else a new one that the next exchange within the window joins."""
        dc = self.convs.get(name)
        if dc is None or time.monotonic() - dc.last > HISTORY_KEEP_S:
            dc = self._conversation(name)
            dc.last = time.monotonic()
        return dc.session

    async def _run(self, at: ActiveTurn) -> None:
        sat = at.sat
        exchange = 0
        try:
            while not at.cancelled.is_set():
                follow_up_end = None
                if exchange == 0:
                    timeout = self.cfg.turns.no_speech_seconds
                else:
                    at.phase = "follow_up"
                    at.speech.clear()
                    # the window opens on fresh speech, not on the reply's echo tail: what the pre-speech ring
                    # holds is the reply, and the next TAIL_GUARD_S still is (#142)
                    at.ring.clear()
                    at.speech_frames = 0
                    at.guard_until = time.monotonic() + TAIL_GUARD_S
                    # after a reply the mic is open at most follow_up_max_seconds unless words are heard by then
                    cap = self.cfg.turns.follow_up_max_seconds
                    timeout = min(self.cfg.turns.follow_up_seconds, cap)
                    if timeout <= 0:
                        break
                    follow_up_end = time.monotonic() + cap + TAIL_GUARD_S
                    await sat.send(msg("reply_end", follow_up_s=timeout))
                    await self.to_screen(sat.name, "state", phase="listening", turn=at.number, follow_up=True)
                    timeout += TAIL_GUARD_S     # the guard doesn't shorten the window: it starts after the tail
                try:
                    await asyncio.wait_for(at.speech.wait(), timeout)
                except asyncio.TimeoutError:
                    if exchange == 0 and at.verify is not None:
                        await self._quiet_wake(at)
                    break
                if exchange > 0:
                    # move the pre-speech ring into the queue so the start of the words isn't lost
                    at.queue = asyncio.Queue()
                    for f in at.ring:
                        at.queue.put_nowait(f)
                    at.ring.clear()
                    at.phase = "listening"
                    await sat.send(msg("listening"))
                answered = await self._exchange(at, exchange, follow_up_end=follow_up_end)
                exchange += 1
                if not answered or at.closing:
                    break       # nothing said or done (noise, echo), or they ended it: no follow-up window
            if not at.cancelled.is_set():
                await self._end_turn(sat, "false_wake" if at.false_wake else "done" if exchange else "timeout")
                if at.missed:
                    await self._missed_cue(sat)
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001
            log.exception("turn failed")
            self._log_failed(at, e)
            if sat.turn is at:
                await self._end_turn(sat, "error")

    async def _run_alert(self, at: ActiveTurn) -> None:
        """While timers ring: say which finished, then listen (no wake word) for "stop"/"OK" or anything else.
        Ends when nothing rings any more, or after ALERT_MAX_EXCHANGES utterances."""
        sat = at.sat
        store = self.services.timers
        ev = self._ring_event(sat.name)
        announced = self._announced.setdefault(sat.name, set())    # kept if the turn is cancelled and reopens
        exchanges = 0                # exchanges that heard words
        quiet = 0                    # ... and ones that heard none (the ring's notes passing the VAD, #224)
        waiting = False
        played = True                # what the device played last may still sound: the next listen guards it
        reset = True                 # ... or the last listen failed: start the next one afresh
        over = False                 # the last listen's audio ended (speech since then may open the next)
        worded = False               # the last listen heard words (what it heard is not kept)
        try:
            while not at.cancelled.is_set():
                ev.clear()
                ringing = store.ringing(sat.name)
                announced.intersection_update(t.id for t in ringing)
                if not ringing:
                    break
                new = [t for t in ringing if t.id not in announced]
                if new:
                    announced |= {t.id for t in new}
                    waiting = False
                    await self._announce(at, self._agent(sat.name).line("alert", announcement(new)))
                    played = reset = True
                    continue
                if not waiting:
                    waiting = True
                    at.phase = "alert"
                    if played or reset:
                        at.speech.clear()
                        at.ring.clear()
                        at.speech_frames = 0
                        if played:
                            at.guard_until = time.monotonic() + TAIL_GUARD_S     # what it played: its tail (#142)
                    else:
                        # a listen that played nothing: there is no tail to guard. If it heard no word, its last
                        # 500 ms (the STT's closing commit too) stay as the next one's start, and speech since its
                        # audio ended (a short "stop" said while it closed) opens the next at once; so does someone
                        # still talking, so words begun as it closed are heard whole (#224)
                        if worded or not over:
                            at.speech.clear()       # no speech since its audio ended is known: only new speech
                        if at.speech_frames >= SPEECH_START_FRAMES:
                            at.speech.set()
                    await sat.send(msg("alert"))
                    await self.to_screen(sat.name, "state", phase="listening", turn=at.number, alert=True)
                left = min(t.ends_at + t.ring_max for t in ringing) - store.now()
                speech = asyncio.ensure_future(at.speech.wait())
                change = asyncio.ensure_future(ev.wait())
                done, pending = await asyncio.wait({speech, change}, timeout=max(0.5, left),
                                                   return_when=asyncio.FIRST_COMPLETED)
                for p in pending:
                    p.cancel()
                if not done:
                    await store.fire_due()          # rung for ring_max: drop it
                    continue
                if speech not in done:
                    continue
                at.queue = asyncio.Queue()
                for f in at.ring:
                    at.queue.put_nowait(f)
                at.ring.clear()
                at.phase = "listening"
                waiting = False
                await sat.send(msg("listening"))
                await self.to_screen(sat.name, "state", phase="listening", turn=at.number)
                await self._exchange(at, exchanges + quiet)
                played, reset, over = at.played, at.failed, at.audio_over
                worded = bool(tokens(at.heard))    # "(beeping)", Scribe's tag for the ring's notes, is not a word
                if worded:
                    exchanges += 1
                else:
                    quiet += 1
                if exchanges >= ALERT_MAX_EXCHANGES or quiet >= ALERT_MAX_QUIET_EXCHANGES:
                    break
            if not at.cancelled.is_set():
                await self._end_turn(sat, "done")
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("alert turn failed")
            self._log_failed(at, None)
            if sat.turn is at:
                await self._end_turn(sat, "error")

    def _agent(self, device: str):
        """The device's voice agent (#27)."""
        return self.cfg.agents.for_device(device)

    def _brain_key(self, device: str, brain: str | None = None) -> str:
        """The brain factory's name for this device's agent: "chain-haiku" for the default agent, else
        "rocky/chain-haiku". With no brain given, the agent's own brain or the configured one."""
        a = self._agent(device)
        brain = brain or a.brain or self.cfg.brain
        return brain if a.name == self.cfg.agents.default else f"{a.name}/{brain}"

    def _tts(self, device: str | None = None):
        """The text-to-speech of the device's agent on the configured brain (or the fallback), for announcements.
        None if neither has one."""
        a = self._agent(device or "")
        for name in (a.brain or self.cfg.brain, self.cfg.fallback_brain):
            if not name:
                continue
            try:
                tts = getattr(self.brain_factory(self._brain_key(device or "", name)), "tts", None)
            except Exception:  # noqa: BLE001
                continue
            if tts is not None:
                return tts
        return None

    async def _announce(self, at: ActiveTurn, text: str) -> None:
        """Say which timer finished, inside the alert turn. Logged as a turn record with wake.announce."""
        sat = at.sat
        log.info("%s: %s", sat.name, text)
        rec = TurnRecord(id=new_turn_id(), started_at=time.time(), session=self._session_of(sat.name),
                         device=sat.name, room=sat.cfg.room, brain="announce", fw=sat.fw, reply=text,
                         wake={"alert": True, "announce": True,
                               **({"local_speech": at.wake["local_speech"]} if at.wake.get("local_speech") else {})})
        tts = self._tts(sat.name)
        rec.usage = metered_usage([tts_usage(tts, text)] if tts is not None else [])
        self.turnlog.save(rec, progress=True)
        if tts is not None:
            at.phase = "speaking"
            await sat.send(msg("speaking"))
            # the state first: a screen clears the words when a turn opens, so the text must come after it
            await self.to_screen(sat.name, "state", phase="speaking", turn=at.number, alert=True)
        await self.to_screen(sat.name, "reply", text=text, final=True)
        if tts is not None:
            clock = {"start": time.monotonic(), "samples": 0}
            spk = bytearray()
            meter, kw = _meter(tts)
            try:
                async for pcm in tts.synthesize(text, **kw):
                    if at.cancelled.is_set():
                        break
                    spk += pcm
                    await self._send_speaker(at, pcm, clock)
            except Exception as e:  # noqa: BLE001
                log.warning("announcement TTS failed: %s", e)
                rec.error = f"tts: {e}"
            rec.usage = metered_usage([tts_usage(tts, text, used=meter.get("model"), fallback=meter.get("fallback"))])
            left = clock["start"] + clock["samples"] / 16000 - time.monotonic()
            if left > 0 and not at.cancelled.is_set():
                await asyncio.sleep(left)
            if at.cancelled.is_set():
                rec.ended = at.end_why or at.end_reason
            self.turnlog.save(rec, b"", bytes(spk))
        else:
            self.turnlog.save(rec, b"", b"")

    async def _alarm_stopped(self, device: str, stopped: list) -> None:
        """A morning alarm was stopped (not snoozed): give the morning brief once the alert turn is over."""
        if not self.services.features.morning_brief or not is_morning_alarm(stopped, self.services.timezone):
            return
        task = asyncio.create_task(self._speak_brief(device))
        self._brief_tasks.add(task)
        task.add_done_callback(self._brief_tasks.discard)

    async def _speak_brief(self, device: str, wait_s: float = 20.0) -> None:
        try:
            text = await morning_brief(self.services, device)
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                sat = self.satellites.get(device)
                if sat is not None and sat.turn is None and not self.services.timers.ringing(device):
                    break
                await asyncio.sleep(0.2)
            else:
                log.info("%s: morning brief skipped (the device stayed busy)", device)
                return
            await self.speak_unprompted(sat, text, wake={"morning_brief": True})
        except Exception:  # noqa: BLE001
            log.exception("morning brief")

    async def speak_unprompted(self, sat: Satellite, text: str, chime: bool = False,
                               wake: dict[str, Any] | None = None) -> None:
        """Say something outside any turn (turn 0): on the screen, then as speech (after the reminder chime if
        asked). Logged as a turn record."""
        local = self.local_speech_for(sat.name)
        with speech_mode.local_speech(local):           # a device in test mode: its announcements too (D155)
            await self._speak_unprompted(sat, text, chime, {**(wake or {}),
                                                            **({"local_speech": local} if local else {})})

    async def _speak_unprompted(self, sat: Satellite, text: str, chime: bool, wake: dict[str, Any]) -> None:
        log.info("%s: %s", sat.name, text)
        rec = TurnRecord(id=new_turn_id(), started_at=time.time(), session=self._session_of(sat.name),
                         device=sat.name, room=sat.cfg.room, brain="announce", fw=sat.fw, reply=text,
                         wake={**wake, "announce": True})
        tts = self._tts(sat.name)
        rec.usage = metered_usage([tts_usage(tts, text)] if tts is not None else [])
        self.turnlog.save(rec, progress=True)
        await self.to_screen(sat.name, "reply", text=text, final=True)
        spk = bytearray(chime_pcm() if chime else b"")
        if tts is not None:
            meter, kw = _meter(tts)
            try:
                async for pcm in tts.synthesize(text, **kw):
                    spk += pcm
            except Exception as e:  # noqa: BLE001 - the chime and the screen still tell them
                log.warning("announcement TTS failed: %s", e)
                rec.error = f"tts: {e}"
            rec.usage = metered_usage([tts_usage(tts, text, used=meter.get("model"), fallback=meter.get("fallback"))])
        await self._send_unprompted(sat, bytes(spk))
        self.turnlog.save(rec, b"", bytes(spk))

    async def _reminders_due(self, device: str, due: list) -> bool:
        """Speak due reminders on their device: the chime, then "Reminder: ...". Not while the device is away, a
        turn is open or a timer rings (the store tries again when that changes). True once spoken."""
        sat = self.satellites.get(device)
        if sat is None or sat.turn or self.services.timers.ringing(device):
            return False
        text = self._agent(device).line("reminder", reminder_text([r.text for r in due]))
        await self.speak_unprompted(sat, text, chime=True, wake={"reminder": True})
        return True

    async def _send_unprompted(self, sat: Satellite, pcm: bytes) -> None:
        """Audio outside any turn (turn 0, which the device always plays), paced like reply audio. Stops if a turn
        opens meanwhile."""
        start, samples, seq = time.monotonic(), 0, 0
        for f in frames(pcm):
            if sat.turn is not None or self.satellites.get(sat.name) is not sat:
                return
            ahead = start + samples / 16000 - time.monotonic()
            if ahead > sat.lead_s:
                await asyncio.sleep(ahead - sat.lead_s + 0.1)
            seq = (seq + 1) & 0xFFFF
            try:
                await sat.link.send_bytes(pack_audio(KIND_SPEAKER, 0, seq, f))
            except Exception:  # noqa: BLE001
                return
            samples += len(f) // 2

    async def _audio_iter(self, at: ActiveTurn, q: asyncio.Queue, endpointed: asyncio.Event | None = None,
                          words: asyncio.Event | None = None, follow_up_end: float | None = None,
                          again: dict[str, float] | None = None):
        """The exchange's audio for the brain. Ends at max_turn_seconds, or after QUIET_END_S without speech while
        the brain hasn't found the end of speech itself: noise its STT never commits doesn't keep the mic open.
        Room noise the VAD keeps calling speech is caught by words: with `words` (set when the brain's STT streams
        a partial transcript with text) the audio also ends after NO_WORDS_S without a word, and in a follow-up at
        `follow_up_end` (follow_up_max_seconds after the reply) unless a word has been heard by then. Once someone
        is talking only the quiet cap and max_turn_seconds apply, so nobody is cut off mid-sentence. `again["at"]`
        (the brain heard only the wake word and listens once more) starts the quiet and no-words caps over from
        then, and the follow-up window no longer applies: the wake word was said in time."""
        start = time.monotonic()
        limit = start + self.cfg.turns.max_turn_seconds
        while True:
            end = limit
            since = max(start, (again or {}).get("at", start))
            if endpointed is None or not endpointed.is_set():
                end = min(limit, max(at.last_speech, since) + QUIET_END_S)
            if words is not None and not words.is_set():
                end = min(end, since + NO_WORDS_S)
            if follow_up_end is not None and (words is None or not words.is_set()) and not again and \
                    (endpointed is None or not endpointed.is_set()):
                end = min(end, follow_up_end)
            if time.monotonic() >= end:
                self._audio_over(at)
                return
            try:
                f = await asyncio.wait_for(q.get(), max(0.01, end - time.monotonic()))
            except asyncio.TimeoutError:
                continue        # the deadline may have moved (speech, or the brain's endpoint): check again
            if f is None:
                self._audio_over(at)
                return
            yield f

    @staticmethod
    def _audio_over(at: ActiveTurn) -> None:
        """An alert turn's listen has sent its last audio: speech from now on, while the STT closes (its final
        commit), may open the next listen if this one hears nothing (#224, agy on #225). The web page's listening
        (webchat.Listening) is never an alert."""
        if getattr(at, "alert", False):
            at.speech.clear()
            at.audio_over = True

    async def _exchange(self, at: ActiveTurn, index: int, brain_name: str | None = None,
                        follow_up_end: float | None = None, typed: str | None = None) -> bool:
        """One thing said and its answer. False if it was neither answered nor acted on. Sets at.closing when what
        was said ends the conversation (endings.py), so no follow-up window opens after it. `typed`: the words came
        as text (D134), not from the mic: the brain gets them without STT and nobody is identified by voice."""
        sat = at.sat
        brain_name = self._brain_key(sat.name, brain_name)
        brain = self.brain_factory(brain_name)
        # a typed turn has a conversation of its own (D134): nothing said there before (history, what "send that to
        # my phone" would send, a pending confirmation, an enrollment) reaches it, and nothing of it reaches them
        dc = DeviceConversation() if typed is not None else self._conversation(sat.name)
        dc.conv.turn_index += 1
        dev = DeviceContext(sat.name, sat.cfg.room, sat.cfg.screen)
        rec = TurnRecord(id=new_turn_id(), started_at=time.time(), session=dc.session,
                         device=sat.name, room=sat.cfg.room, brain=brain_name,
                         models=getattr(brain, "models", {}),
                         prompt_hash=self.cfg.prompt_hash_for(self._agent(sat.name).name),
                         entities_hash=self.services.exposure.file.text_hash, toolset_version=self.toolset.version,
                         fw=sat.fw, wake={**at.wake, "tap": at.tap, "exchange": index})
        recorder = Recorder(rec, log=self.turnlog)      # the row is there from now on, and kept up as it goes
        at.recorder = recorder
        at.exchange_cancel = asyncio.Event()
        q = at.queue
        reply_text: list[str] = []
        speak_clock = {"start": 0.0, "samples": 0}
        spoke = {"any": False, "answer": False}   # any: audio played (a cue too); answer: the reply's own audio
        calls: dict[Any, dict[str, Any]] = {}  # tool calls of this exchange by id (show_recipe's arguments)
        endpointed = asyncio.Event()     # the brain heard the end of speech: its own endpointing takes over
        words = asyncio.Event()          # the brain's STT has heard a word (a partial transcript with text)
        again: dict[str, float] = {}     # when the brain started listening once more after only the wake word
        at.closing = False
        at.heard, at.played, at.failed, at.audio_over = "", False, False, False
        heard_pcm = bytearray()          # what the STT heard (the pre-roll too): who is talking, enrollment
        voice_act: dict[str, Any] = {}   # "learn my voice", an enrollment phrase, "who am I?" (speakers/commands.py)
        sp = self.services.speakers
        heard_once = {"done": False}     # a typed turn's words are taken once, by the hub, before the brain runs

        async def tee(it):
            async for f in it:
                if len(heard_pcm) < 16000 * 2 * 30:
                    heard_pcm.extend(f)
                yield f

        async def emit(ev: TurnEvent) -> None:
            ev = self._played(sat.name, ev)
            if ev is None:
                return                          # a filler that plays as nothing at night: not logged either
            if typed is not None and ev.kind == "heard_final":
                if heard_once["done"]:
                    return                      # the hub took the typed words before the brain started (below)
                heard_once["done"] = True
            recorder.event(ev)
            k = ev.kind
            if k == "end_of_speech":
                endpointed.set()
            elif k == "listen_again":
                # the wake word's words don't hold the mic open for the request; its caps count from now
                again["at"] = time.monotonic()
                words.clear()
            elif k == "heard_partial":
                if (ev.data.get("text") or "").strip():
                    words.set()
                await self.to_screen(sat.name, "heard", text=ev.data["text"], final=False)
            elif k == "heard_final":
                q.put_nowait(None)              # stop feeding the STT
                at.phase = "thinking"
                await sat.send(msg("thinking"))
                if ev.data.get("text"):
                    # Nothing heard (noise opened a follow-up window): no empty `heard`, which the screen
                    # (homespeak-hardware d6f051a) took as a follow-up's first words and dropped the answer for
                    await self.to_screen(sat.name, "heard", text=ev.data["text"], final=True)
                await self.to_screen(sat.name, "state", phase="thinking", turn=at.number)
                text = ev.data.get("text") or ""
                at.heard = text
                if at.alert and tokens(text):
                    at.ring.clear()             # heard: not the next listen's start (agy on #225)
                    at.speech_frames = 0
                ringing = self.services.timers.ringing(sat.name) if text else []
                # nothing rings here and an alert is up on this device's screen: "got it" / "OK" acknowledges it
                acks = (to_acknowledge(self.alerts_for_device(sat.name))
                        if text and not ringing and is_ack_phrase(text) else [])
                # nothing rings here but "stop the timer" was said: stop the house's rings elsewhere (D104)
                elsewhere = (self.services.timers.ringing()
                             if text and not ringing and not acks and stops_a_ring_elsewhere(text) else [])
                snoozing = any(t.kind == "alarm" for t in ringing) and is_snooze_phrase(text)
                # "add a minute" while a timer rings here: it runs again for that long (#90); an alarm snoozes
                ringing_timers = [t for t in ringing if t.kind == "timer"]
                extend_s = extend_phrase_s(text) if ringing_timers and not snoozing else None
                ends = ending(text) if text else None
                enroll = dc.conv.enroll if sp is not None else None
                if enroll is not None and (ends or time.monotonic() - enroll.started > voice_id.ENROLL_IDLE_S):
                    dc.conv.enroll = enroll = None          # "never mind" ends it; nothing was kept
                # "learn my voice", "who am I?" and "report a bug" are for someone in the room, never a typed turn:
                # they name the household's people or publish the device's last turn (D134)
                cmd = (voice_id.voice_command(text) if sp is not None and text and enroll is None and typed is None
                       else None)
                bug = (bug_command(text) if self.bugs is not None and self.bugs.enabled() and text and enroll is None
                       and typed is None else None)
                # a bug report drafted on this device waits for "yes" or "no" (D145); anything else said drops it, so
                # a "yes" meant for something later can never post it. A typed turn never answers it, and while
                # something rings or an alert is up the words are the ring's or the alert's ("okay yes", "cancel"):
                # they drop the draft and go there
                answer = None
                if self.bugs is not None and text and bug is None and self.bugs.waiting(sat.name) is not None:
                    answer = (draft_answer(text) if typed is None and enroll is None and not ringing and not acks
                              and not elsewhere else None)
                    if answer is None:
                        self.bugs.drop(sat.name)
                if answer is not None:
                    # the answer to "Should I file it on GitHub?": the server's, without asking the model
                    cancel.set()
                    at.closing = True
                    voice_act.update(kind="bug_" + answer, text=text)
                elif acks:
                    cancel.set()
                    at.closing = True
                    name, result = "dismiss_alert", {"ok": True, "dismissed": [
                        e.title for e in await self.events.close([e.id for e in acks], "acked", by=sat.name)]}
                    recorder.event(TurnEvent("tool_call", {"id": "alert", "name": name, "args": {}}))
                    recorder.event(TurnEvent("tool_result", {"id": "alert", "name": name, "ms": 0, "result": result}))
                elif elsewhere:
                    cancel.set()
                    at.closing = True
                    name, result = "stop_timer_alert", {"ok": True, "stopped": [
                        t.name for t in await self.services.timers.dismiss_ids([t.id for t in elsewhere])]}
                    recorder.event(TurnEvent("tool_call", {"id": "alert", "name": name, "args": {}}))
                    recorder.event(TurnEvent("tool_result", {"id": "alert", "name": name, "ms": 0, "result": result}))
                elif extend_s:
                    cancel.set()
                    at.closing = True
                    for t in ringing_timers:
                        await self.services.timers.extend(t.id, extend_s)
                    name, result = "extend_timer", {"ok": True, "extended": [t.name for t in ringing_timers],
                                                    "added": say_duration(extend_s)}
                    recorder.event(TurnEvent("tool_call", {"id": "alert", "name": name, "args": {}}))
                    recorder.event(TurnEvent("tool_result", {"id": "alert", "name": name, "ms": 0, "result": result}))
                elif ringing and (is_snooze_phrase(text) or is_stop_phrase(text) or ends == "stop"):
                    # "stop" / "OK" / "snooze" while something rings: handle it here, without asking the model, and
                    # end the conversation. "snooze" with only a timer ringing stops it (a timer can't come back)
                    cancel.set()
                    at.closing = True
                    if snoozing:
                        name, result = "snooze_alarm", {"ok": True, "snoozed": [
                            t.name for t in await snooze(self.services.timers, sat.name)]}
                    else:
                        name, result = "stop_timer_alert", {"ok": True, "stopped": [
                            t.name for t in await self.services.timers.dismiss(sat.name)]}
                    recorder.event(TurnEvent("tool_call", {"id": "alert", "name": name, "args": {}}))
                    recorder.event(TurnEvent("tool_result", {"id": "alert", "name": name, "ms": 0, "result": result}))
                elif bug is not None:
                    # "report a bug": the server drafts it about the turn before, without asking the model (#160),
                    # and asks before posting it (D145): the conversation stays open for the answer
                    cancel.set()
                    voice_act.update(kind="bug", desc=bug, text=text)
                elif enroll is not None or cmd is not None:
                    # speaker enrollment and "who am I?": the server's, without asking the model
                    cancel.set()
                    voice_act.update(kind="enroll" if enroll is not None else cmd[0],
                                     name="" if cmd is None else cmd[1], text=text, pcm=bytes(heard_pcm))
                elif closes_screen(text) and (self._screen_reading(sat.name)
                                              or (closes_timer_view(text) and self._timer_view_may_be_up(sat.name))):
                    # "close", "done" while the screen holds a long reply (instructions): close it and end the
                    # conversation, without asking the model. A bare "stop" or "stop listening" leaves it up.
                    # "close the timer" with a timer running closes the timer view even if the screen didn't say
                    # it is up (#89): the model took it to mean cancel the timer.
                    cancel.set()
                    at.closing = True
                    scr = self.screen_for(sat.name)
                    if scr is not None and closes_timer_view(text):
                        # only the timer view: a recipe held under it stays
                        await scr.send(msg("hide", view="timers"))
                        scr.views.discard("timers")
                    elif scr is not None:
                        if scr.reading:
                            scr.reading = False
                            await scr.send(msg("close"))
                        for v in sorted(scr.views):
                            await scr.send(msg("hide", view=v))
                        scr.views.clear()
                    name, result = "close_screen", {"ok": True}
                    recorder.event(TurnEvent("tool_call", {"id": "end", "name": name, "args": {}}))
                    recorder.event(TurnEvent("tool_result", {"id": "end", "name": name, "ms": 0, "result": result}))
                elif ends:
                    # "stop listening", "never mind", "that's all", "stop"...: the conversation ends here, without
                    # asking the model: no reply and no follow-up window. A bare "stop" also stops what sounds on
                    # this device: its music (or its room's speaker's), else its sleep sound; never another
                    # device's (D105, D120; tools/music.py local_stop, the evals' path too).
                    cancel.set()
                    at.closing = True
                    args: dict[str, Any] = {}
                    if ends == "stop":
                        name, args, result = await local_stop(self.services, self.toolset,
                                                              ToolContext(self.services, dev, dc.conv, rec.id))
                    else:
                        name, result = "end_conversation", {"ok": True}
                    recorder.event(TurnEvent("tool_call", {"id": "end", "name": name, "args": args}))
                    recorder.event(TurnEvent("tool_result", {"id": "end", "name": name, "ms": 0, "result": result}))
                elif text and typed is None:
                    # who is talking, from what the STT heard; wait briefly so the turn prompt/context can address
                    # them by name (overriding human_name / {human} for this turn) and say how they are known, or
                    # that nobody is (a Speaker: line every turn). Never used for security checks.
                    m, unchecked = None, self.unchecked() if typed is None else TYPED_UNCHECKED
                    if sp is not None and sp.active and typed is None:
                        voice = (bytes(at.wake_pcm) if index == 0 else b"") + bytes(heard_pcm)   # the wake word too
                        dev.speaker_task = asyncio.create_task(sp.identify(voice))
                        unchecked = "the voice check didn't finish in time"
                        try:
                            m = await asyncio.wait_for(asyncio.shield(dev.speaker_task), SPEAKER_PROMPT_WAIT_S)
                        except Exception:  # noqa: BLE001
                            m = None
                    if m is not None and m.person:
                        dev.speaker = m.person
                    agent_name = self._agent(sat.name).name
                    dev.speaker_line = self.speaker_line(agent_name, None, m, True, unchecked)
                    self._apply_speaker(turn, agent_name, dev.speaker, dev.speaker_line)
            elif k == "tool_call":
                calls[ev.data.get("id")] = ev.data
            elif k == "tool_result":
                await self._screen_refusal(sat.name, ev)
                await self._screen_recipe(sat.name, ev, calls)
            elif k == "reply_text":
                reply_text.append(ev.data["delta"])
                await self.to_screen(sat.name, "reply", text="".join(reply_text).strip(), final=False)
            elif k == "reply_audio":
                audio = ev.audio
                if not spoke["any"]:
                    spoke["any"] = True
                    at.phase = "speaking"
                    speak_clock["start"] = time.monotonic()
                    await sat.send(msg("speaking"))
                if not ev.data.get("filler") and not spoke["answer"]:
                    # the screen stays on "thinking" through a filler (#31, D115): speaking is the answer's own
                    spoke["answer"] = True
                    await self.to_screen(sat.name, "state", phase="speaking", turn=at.number)
                await self._send_speaker(at, audio, speak_clock)
            elif k == "reply_done":
                if ev.data.get("quiet"):
                    at.closing = True           # the tool's action was the answer (#143): no follow-up window
                done_text = (ev.data.get("text") or "".join(reply_text)).strip()
                if done_text or not ev.data.get("empty"):
                    # nothing heard, nothing said: the answer on the screen from before stays (no empty reply)
                    await self.to_screen(sat.name, "reply", text=done_text, final=True)

        cancel = asyncio.Event()

        if index == 0 and at.verify is not None and self.cfg.turns.wake_verify == "enforce":
            # enforce: the verdict comes before the brain hears anything, so a rejected wake shows no partial
            # transcript and starts no realtime reply. The check runs on the pre-roll (under 100 ms of CPU) while the
            # request's audio waits in the queue; a late or failed check lets the turn go on
            if await self._false_wake(at, rec):
                at.closing = True
                recorder.drop_audio()
                self.turnlog.save(recorder.finish(), b"", b"")
                return False

        async def watch():
            await at.exchange_cancel.wait()
            cancel.set()

        tools = await self.services.turn_tools(self.toolset, self._agent(sat.name).name)     # MCP tools (#84)
        turn = Turn(id=rec.id, device=dev, tools=tools,
                    tool_ctx=ToolContext(self.services, dev, dc.conv, rec.id), emit=emit,
                    audio_in=None if typed is not None else tee(self._audio_iter(
                        at, q, endpointed, words if getattr(brain, "partials", False) else None, follow_up_end,
                        again)),
                    # a typed turn starts from no history: the token gets nothing of what was said there before
                    text=typed, history=[] if typed is not None else list(dc.history), context=self._context(sat),
                    cancelled=cancel,
                    clean_text=None if typed is not None else (lambda t: strip_wake(t, sat.wake_words or None)),
                    # a push-to-talk or an empty pre-roll has no wake word in its audio
                    wake_lead=typed is None and index == 0 and at.preroll and at.pre_total > 0 and
                    at.wake.get("word") != "push_to_talk",
                    woken=typed is None and index == 0 and not at.alert,
                    # an alert turn's open mic while a timer rings: what is said is most likely about it
                    keyterms=list(ALERT_KEYTERMS) if typed is None and at.alert and any(
                        t.kind == "timer" for t in self.services.timers.ringing(sat.name)) else [],
                    cue_pcm=self._night_cue(sat.name))
        if typed is not None:
            # who is talking goes in before the brain starts (the realtime one sends its session first): nobody
            agent_name = self._agent(sat.name).name
            dev.speaker_line = self.speaker_line(agent_name, None, None, True, TYPED_UNCHECKED)
            self._apply_speaker(turn, agent_name, None, dev.speaker_line)
        watcher = asyncio.create_task(watch())
        verdict = asyncio.create_task(self._false_wake(at, rec)) if index == 0 and at.verify is not None else None
        try:
            if typed is not None:
                # the server's own phrases ("stop", "never mind", a ring's "OK", an alert's "got it") are handled
                # before any brain is asked, so neither the model nor a fallback ever sees them (D134)
                await emit(TurnEvent("heard_final", {"text": typed}))
            added = [] if typed is not None and cancel.is_set() else await brain.run_turn(turn)
            if voice_act.get("kind") in ("bug", "bug_file", "bug_drop"):
                await self._report_bug(at, voice_act, recorder, speak_clock, spoke)
            elif voice_act:
                await self._voice_id(at, dc, voice_act, recorder, speak_clock, spoke)
            else:
                remember_reply(dc.conv, added)
                dc.history.extend(keep_for_history(added, dc.conv))
                said = "".join(reply_text).strip()
                if typed is not None and said and not spoke["answer"] and not at.cancelled.is_set():
                    # a brain that answers text with text only (the realtime one): the server says it on the device
                    await self._say_server(at, said, recorder, speak_clock, spoke, "typed turn")
            dc.last = time.monotonic()
            if typed is None:
                keep_conversation(self.turnlog, sat.name, sat.name, dc)
        except asyncio.CancelledError:
            rec.error = "cancelled"
            if not at.cancelled.is_set():
                rec.ended = "task_cancelled"        # not the turn's end: the server stopping, most likely
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("brain %s failed: %s", brain_name, e)
            rec.error = f"{type(e).__name__}: {e}"
            fb = self.cfg.fallback_brain and self._brain_key(sat.name, self.cfg.fallback_brain)
            # only the answer's own audio rules the fallback out: after a "working on it" cue alone it still runs,
            # without a second cue (#31, D115)
            heard = rec.heard or (typed or "")      # a brain that failed before it said what it heard (realtime)
            acted = [c["name"] for c in rec.tool_calls if c.get("name") not in READ_ONLY_TOOLS]
            if acted and not spoke["answer"] and not at.cancelled.is_set():
                # The turn already did something (a timer set, a light turned off) and only a later step failed
                # (the reply's speech, most often): running it again on the fallback would do it twice (#237, D153).
                # The answer its finished rounds wrote is kept, shown and said in the fallback's voice; with no
                # answer or no voice to say it, the turn ends in an error.
                # the answer is the last round's, and only when that round finished with no tool calls: text
                # written next to a tool call ("Opening the garage now.") is a preamble, not what came of it
                last = rec.llm[-1] if rec.llm else {}
                written = "" if last.get("tool_calls") else (last.get("text") or "").strip()
                if written:
                    recorder.event(TurnEvent("reply_done", {"text": written}))
                    await self.to_screen(sat.name, "reply", text=written, final=True)
                tts = self._brain_tts(fb) if (written and fb and fb != brain_name) else None
                if tts is not None and await self._respeak(at, written, tts, recorder, speak_clock, spoke):
                    rec.error = ""
                    rec.wake = {**rec.wake, "respoken": fb, "first_error": f"{type(e).__name__}"}
                elif not at.cancelled.is_set():
                    log.info("not running the turn again on %s: it already ran %s", fb or "a fallback",
                             ", ".join(acted))
                    at.failed = True
                    await sat.send(msg("turn_error", reason="brain"))
            elif fb and fb != brain_name and not spoke["answer"] and heard and not at.cancelled.is_set():
                log.info("retrying turn with fallback brain %s", fb)
                self.turnlog.save(recorder.finish(), bytes(recorder.mic), bytes(recorder.spk))
                played = await self._text_retry(at, heard, fb, dc, speaker=dev.speaker, line=dev.speaker_line,
                                                cued=spoke["any"], clock=speak_clock if spoke["any"] else None,
                                                typed=typed is not None)
                spoke["any"] = spoke["any"] or played   # the fallback's reply played: the next listen guards it
                return not at.failed                    # a fallback that failed too ends the turn (D153)
            else:
                at.failed = True
                await sat.send(msg("turn_error", reason="brain"))
        finally:
            at.played = spoke["any"]
            watcher.cancel()
            if verdict is not None:
                # log mode: the verdict is only written into the turn log, so the turn never waits on it
                await asyncio.wait({verdict}, timeout=VERIFY_WAIT_S)
            # a "working on it" cue alone is not an answer (#31): nothing came of the words, so the missed cue plays
            if self._missed(at, index, rec, spoke["answer"] or bool(voice_act)):
                at.missed = True
                rec.wake = {**rec.wake, "missed_cue": True}
            if at.exchange_cancel.is_set() and not at.cancelled.is_set():
                await sat.send(msg("stop_playback", turn=at.number))
                rec.ended = rec.ended or "barge_in"
            if at.cancelled.is_set():
                rec.ended = rec.ended or at.end_why or at.end_reason     # cancelled, disconnected, muted...
            await self._log_speaker(dev, rec, wait=not at.cancelled.is_set())
            rec = recorder.finish()
            self.turnlog.save(rec, bytes(recorder.mic), bytes(recorder.spk))
        # wait for the reply to finish playing on the device before the follow-up window opens
        if spoke["any"]:
            left = speak_clock["start"] + speak_clock["samples"] / 16000 - time.monotonic()
            if left > 0:
                try:
                    await asyncio.sleep(left)
                except asyncio.CancelledError:
                    self._ended_while_playing(at, rec)
                    raise
        return (spoke["answer"] or bool(rec.tool_calls)) and not at.failed     # an error ends the turn (D153)

    def _ended_while_playing(self, at: ActiveTurn, rec: TurnRecord) -> None:
        """The row is already saved, and the turn ended while its reply still played (the device's stop word or
        button, a drop): it says so in the row, as a turn that ended before the row was written does. A storage
        error is only logged, so the turn's own cancellation goes on."""
        if not at.cancelled.is_set() or rec.ended:
            return
        rec.ended = at.end_why or at.end_reason
        try:
            self.turnlog.save(rec)
        except Exception:  # noqa: BLE001
            log.exception("%s: the turn log row's end", at.sat.name)

    @staticmethod
    def _missed(at: ActiveTurn, index: int, rec: TurnRecord, answered: bool) -> bool:
        """#70: the device was woken for this (the wake word or a tap; not an alert turn or a follow-up), words were
        heard, and nothing came of them: no reply, no tool, no error, not cut short. A wake the check rejected (even
        in log mode) gets no cue: that was most likely not someone talking to it."""
        return (index == 0 and not at.alert and not answered and not at.closing and bool(rec.heard.strip())
                and not rec.reply.strip() and not rec.tool_calls and not rec.error
                and not at.exchange_cancel.is_set() and not at.cancelled.is_set()
                and (rec.wake.get("verify") or {}).get("passed") is not False)

    def _night_cue(self, device: str) -> bytes | None:
        """For Turn.cue_pcm: at night the soft "working on it" cue at the device's night wake sound volume (b"" when
        that is off or 0), so a brain plays it at the deadline without fetching speech it would lose; None by day."""
        if not self.night_now():
            return None
        dev = self._dev(device)
        return working_pcm((dev.wake_sound if dev else WakeSound()).at(True)["volume"])

    def _played(self, device: str, ev: TurnEvent) -> TurnEvent | None:
        """The event as the device will play it, for the turn log too: a night filler carries the soft cue instead
        (_reply_audio), and one that plays as nothing is None."""
        if ev.kind != "reply_audio" or not ev.data.get("filler"):
            return ev
        audio = self._reply_audio(device, ev)
        if audio is ev.audio:
            return ev
        return TurnEvent(ev.kind, ev.data, audio=audio, t=ev.t) if audio else None

    def _reply_audio(self, device: str, ev: TurnEvent) -> bytes:
        """What a reply_audio event plays on the device. A slow reply's filler (a spoken "One moment.", or the
        realtime earcon) is, at night, the soft "working on it" cue at the device's night wake sound volume instead,
        or nothing when that is off or 0 (#31, D115): never louder than the wake sound in a dark room. The cue goes
        in at the filler's first chunk (filler_start); the rest of a spoken filler is dropped."""
        cue = self._night_cue(device) if ev.data.get("filler") else None
        if cue is None:
            return ev.audio
        return cue if ev.data.get("filler_start") else b""

    async def _missed_cue(self, sat: Satellite) -> None:
        """The soft "didn't catch that" cue as turn-0 audio, at the device's wake sound volume for this time of day
        (night_volume at night; none when that is off or 0). Not while a timer rings there."""
        if sat.turn is not None or self.services.timers.ringing(sat.name):
            return
        dev = self._dev(sat.name)
        pcm = missed_pcm((dev.wake_sound if dev else WakeSound()).at(self.night_now())["volume"])
        if pcm:
            log.info("%s: no reply to what was heard; the missed cue plays", sat.name)
            await self._send_unprompted(sat, pcm)

    def _say(self, person: str) -> str:
        sp = self.services.speakers
        return voice_id.speaker_say(person, self.services.features, sp.store.people if sp else None)

    def unchecked(self) -> str:
        """Why a spoken turn's voice isn't checked (for speaker_line), or the reason a check found nobody."""
        sp = self.services.speakers
        if sp is None:
            return "voice recognition isn't set up"
        if not sp.settings().enabled:
            return "voice recognition is off"
        if not sp.active:
            return "no voices are enrolled yet"
        return "the voice check didn't finish in time"

    def speaker_line(self, agent_name: str, signed_in: str | None, match: Any, spoken: bool,
                     unchecked: str = "") -> str:
        """The turn's "Speaker: ..." line (speakers/identity.py): who is talking and how the server knows, or that
        nobody is and the agent's human_name is only the default."""
        return speaker_line(self._say, signed_in, match, spoken, default_name(self.cfg.agent(agent_name)), unchecked)

    def _apply_speaker(self, turn: Turn, agent_name: str, person: str | None, line: str = "") -> None:
        """Tell the agent who is talking: a recognised person's spoken name goes into the turn's prompt (overriding
        human_name / {human} for this turn), and `line` (speaker_line: who, and how the server knows, or that
        nobody is) into its context. Never gates anything security-sensitive."""
        say = self._say(person) if person else ""
        if say:
            agent = self.cfg.agent(agent_name)
            if agent.persona_path is not None:
                turn.system_prompt = self.cfg.prompt_for(agent.name, human_name=say)
        line = line or (f"Speaker: {say}." if say else "")
        if not line:
            return
        if turn.context.endswith("]"):
            turn.context = f"{turn.context[:-1]} {line}]"
        elif turn.context:
            turn.context = f"{turn.context} [{line}]"
        else:
            turn.context = f"[{line}]"

    async def _log_speaker(self, dev: DeviceContext, rec: TurnRecord, wait: bool = True) -> None:
        """Who was talking, in the turn log: the name and the score (no audio is kept for it)."""
        task = dev.speaker_task
        if task is None:
            return
        if not task.done() and wait:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(task), 2.0)
        if task.done() and not task.cancelled() and task.exception() is None and task.result() is not None:
            rec.speaker = task.result().log()
        elif not task.done():
            task.cancel()

    async def _voice_id(self, at: ActiveTurn, dc: DeviceConversation, act: dict[str, Any], recorder: Recorder,
                        clock: dict[str, float], spoke: dict[str, bool]) -> None:
        """"learn my voice", each enrollment phrase, "who am I?": what to say, said in the agent's voice, logged as a
        tool call (learn_voice / who_am_i) with its result. Never the audio."""
        sat = at.sat
        rid = "voice-id"
        name = "who_am_i" if act["kind"] == "who" else "learn_voice"
        recorder.event(TurnEvent("tool_call", {"id": rid, "name": name,
                                               "args": {"name": act["name"]} if act.get("name") else {}}))
        say, result, closing = await self._voice_id_step(sat, dc, act)
        at.closing = closing
        recorder.event(TurnEvent("tool_result", {"id": rid, "name": name, "ms": 0, "result": result}))
        recorder.event(TurnEvent("reply_done", {"text": say}))
        log.info("%s: %s %s", sat.name, name, {k: v for k, v in result.items() if k != "score"})
        await self._say_server(at, say, recorder, clock, spoke, "voice id")

    async def _report_bug(self, at: ActiveTurn, act: dict[str, Any], recorder: Recorder,
                          clock: dict[str, float], spoke: dict[str, bool]) -> None:
        """"report a bug" and its answer (bugreport/report.py, D145). "report a bug" drafts the issue about the turn
        before on this device and asks "Should I file it on GitHub?", leaving the conversation open; "yes" posts
        that draft ("Filed bug 150.") and "no" drops it. Each is logged as a tool call (report_bug, file_bug,
        cancel_bug) whose result holds the draft, the link and the private detail (the Conversations page shows
        it; the turn log is never public)."""
        from ..bugreport.report import CANCEL_TOOL, FILE_TOOL, TOOL_NAME
        sat = at.sat
        rid = "bug"
        kind = act["kind"]
        name = {"bug": TOOL_NAME, "bug_file": FILE_TOOL, "bug_drop": CANCEL_TOOL}[kind]
        recorder.event(TurnEvent("tool_call", {"id": rid, "name": name,
                                               "args": {"description": act["desc"]} if act.get("desc") else {}}))
        t0 = time.monotonic()
        dev_raw = ((self.cfg.raw.get("devices") or {}).get(sat.name) or {}) if isinstance(self.cfg.raw, dict) else {}
        try:
            if kind == "bug_drop":
                filed = self.bugs.cancel(sat.name)
            elif kind == "bug_file":
                filed = await self.bugs.confirm(device=sat.name)
            else:
                filed = await self.bugs.draft(desc=act.get("desc") or "", device=sat.name,
                                              device_name=str(dev_raw.get("name") or sat.board or sat.variant or ""),
                                              room=sat.cfg.room, fw=sat.fw, tz=self.cfg.timezone,
                                              current=recorder.rec)
            say, result = filed.say, filed.result
        except Exception as e:  # noqa: BLE001 - a broken report must still answer
            log.exception("bug report failed")
            self.bugs.drop(sat.name)
            say, result = "I couldn't file that bug.", {"ok": False, "error": type(e).__name__}
        # only a draft waits for an answer; everything else ends the conversation
        at.closing = not (kind == "bug" and result.get("draft"))
        recorder.event(TurnEvent("tool_result", {"id": rid, "name": name,
                                                 "ms": round((time.monotonic() - t0) * 1000), "result": result}))
        recorder.event(TurnEvent("reply_done", {"text": say}))
        await self._say_server(at, say, recorder, clock, spoke, "bug report")

    def _brain_tts(self, brain_name: str):
        """A brain's own text to speech (None for one that speaks natively, or that can't be made)."""
        try:
            return getattr(self.brain_factory(brain_name), "tts", None)
        except Exception:  # noqa: BLE001
            return None

    async def _respeak(self, at: ActiveTurn, said: str, tts, recorder: Recorder, clock: dict[str, float],
                       spoke: dict[str, bool]) -> bool:
        """The answer a failed turn had already written, said in another voice with nothing run again (#237, D153).
        The device hears "speaking" only once audio comes. True if any of it went to the device."""
        sat = at.sat
        played = False
        meter, kw = _meter(tts)
        try:
            async for pcm in tts.synthesize(said, **kw):
                if at.cancelled.is_set() or at.exchange_cancel.is_set():
                    break
                if not played:
                    played = True
                    spoke["any"] = spoke["answer"] = True
                    at.phase = "speaking"
                    now = time.monotonic()
                    if clock["start"] + clock["samples"] / 16000 <= now:
                        clock["start"], clock["samples"] = now, 0
                    await sat.send(msg("speaking"))
                    await self.to_screen(sat.name, "state", phase="speaking", turn=at.number)
                recorder.event(TurnEvent("reply_audio", audio=pcm))
                await self._send_speaker(at, pcm, clock)
        except Exception as e2:  # noqa: BLE001
            log.warning("saying the written answer in the fallback's voice failed too: %s", e2)
        recorder.event(TurnEvent("tts_usage", tts_usage(tts, said, used=meter.get("model"),
                                                          fallback=meter.get("fallback"))))
        return played

    async def _say_server(self, at: ActiveTurn, say: str, recorder: Recorder, clock: dict[str, float],
                   spoke: dict[str, bool], what: str) -> None:
        """A reply the server wrote itself (not the model's), said in the agent's voice and shown on the screen."""
        sat = at.sat
        tts = self._tts(sat.name)
        if tts is not None:
            spoke["any"] = spoke["answer"] = True
            at.phase = "speaking"
            now = time.monotonic()
            if clock["start"] + clock["samples"] / 16000 <= now:
                clock["start"], clock["samples"] = now, 0      # what played before (a cue) is over: pace from now
            await sat.send(msg("speaking"))
            await self.to_screen(sat.name, "state", phase="speaking", turn=at.number)
        await self.to_screen(sat.name, "reply", text=say, final=True)
        if tts is not None:
            meter, kw = _meter(tts)
            try:
                async for pcm in tts.synthesize(say, **kw):
                    if at.cancelled.is_set():
                        break
                    recorder.event(TurnEvent("reply_audio", audio=pcm))
                    await self._send_speaker(at, pcm, clock)
            except Exception as e:  # noqa: BLE001
                log.warning("%s TTS failed: %s", what, e)
            recorder.event(TurnEvent("tts_usage", tts_usage(tts, say, used=meter.get("model"),
                                                              fallback=meter.get("fallback"))))

    async def _voice_id_step(self, sat: Satellite, dc: DeviceConversation,
                             act: dict[str, Any]) -> tuple[str, dict[str, Any], bool]:
        """(what to say, the result for the turn log, whether the conversation ends)."""
        sp = self.services.speakers
        known = voice_id.people(self.services.features, sp.store.people)
        kind = act["kind"]
        if kind == "who":
            m = await sp.identify(act["pcm"]) if sp.active else None
            return voice_id.who(m, known, sp.active), {"ok": True, **(m.log() if m else {})}, False
        if kind == "learn":
            if not sp.settings().voice_enrollment:
                return voice_id.voice_enrollment_off(), {"ok": False, "off": True}, True
            if not await asyncio.to_thread(lambda: sp.available):
                return voice_id.not_available(), {"ok": False, "not_installed": True}, True
            e = Enrollment()
            if act["name"]:
                key, say = voice_id.find_person(known, act["name"])
                if key is None:
                    return voice_id.unknown_name(act["name"], known), {"ok": False, "unknown": act["name"]}, True
                e.person, e.say = key, say
                dc.conv.enroll = e
                return voice_id.first_phrase(say), {"ok": True, "person": key, "phrase": 1}, False
            dc.conv.enroll = e
            return voice_id.ask_name(), {"ok": True, "asking": "name"}, False
        e = dc.conv.enroll
        e.started = time.monotonic()
        if not e.person:
            said = voice_id.said_name(act["text"])
            key, say = voice_id.find_person(known, said) if said else (None, "")
            if key is None:
                dc.conv.enroll = None
                return (voice_id.unknown_name(said or act["text"] or "that", known),
                        {"ok": False, "unknown": said or act["text"]}, True)
            e.person, e.say = key, say
            return voice_id.first_phrase(say), {"ok": True, "person": key, "phrase": 1}, False
        seconds = speech_frames(act["pcm"])[1] if act["text"] else 0.0
        if seconds < MIN_ENROLL_SECONDS:
            e.misses += 1
            if e.misses > voice_id.MAX_MISSES:
                dc.conv.enroll = None
                return voice_id.gave_up(), {"ok": False, "person": e.person, "gave_up": True}, True
            return voice_id.again(e), {"ok": True, "person": e.person, "again": e.phrase + 1}, False
        e.clips.append(act["pcm"])
        e.phrase += 1
        if len(e.clips) < NEEDED:
            return voice_id.next_phrase(e), {"ok": True, "person": e.person, "phrase": e.phrase + 1}, False
        dc.conv.enroll = None
        r = await sp.enroll(e.person, e.clips, f"voice:{sat.name}", replace=False)
        e.clips.clear()
        return (voice_id.done(e, r, known), {"ok": r.ok, "person": e.person, "reason": r.reason,
                                             "samples": r.samples, "seconds": round(r.seconds, 1)}, True)

    def _timer_view_may_be_up(self, sat: str) -> bool:
        """The device has a linked screen and a timer running on it: the screen may show the timer view (over the
        clock or the photos it does, for as long as a timer runs)."""
        return self.screen_for(sat) is not None and any(
            t.kind == "timer" and not t.ringing for t in self.services.timers.list(sat))

    def _screen_reading(self, sat: str) -> bool:
        """The device's screen holds a long reply (it said `reading`) or shows a built-in view (`view`): "close"
        closes it."""
        scr = self.screen_for(sat)
        return bool(scr and (scr.reading or scr.views))

    async def _text_retry(self, at: ActiveTurn, text: str, brain_name: str, dc: DeviceConversation,
                          speaker: str | None = None, line: str = "", cued: bool = False,
                          clock: dict[str, float] | None = None, typed: bool = False) -> bool:
        """Re-run a turn whose brain failed, from the text already heard, on the fallback brain. cued: the failed
        brain already played the request's one "working on it" cue, so this one gives none; clock is then the first
        try's playback clock, so the cue's audio still buffered on the device counts against the answer's lead.
        True if it played anything."""
        at.queue = asyncio.Queue()
        at.queue.put_nowait(None)
        brain = self.brain_factory(brain_name)
        sat = at.sat
        dev = DeviceContext(sat.name, sat.cfg.room, sat.cfg.screen, speaker=speaker, speaker_line=line)
        rec = TurnRecord(id=new_turn_id(), started_at=time.time(), session=dc.session,
                         device=sat.name, room=sat.cfg.room, brain=brain_name, models=getattr(brain, "models", {}),
                         prompt_hash=self.cfg.prompt_hash_for(self._agent(sat.name).name),
                         entities_hash=self.services.exposure.file.text_hash,
                         toolset_version=self.toolset.version, fw=sat.fw,
                         wake={**({k: v for k, v in at.wake.items() if k in ("typed", "by")} if typed else {}),
                               **({"local_speech": at.wake["local_speech"]} if at.wake.get("local_speech") else {}),
                               "fallback": True})
        recorder = Recorder(rec, log=self.turnlog)
        at.recorder = recorder              # the turn's answer is the fallback's now (a typed turn returns it)
        clock = clock if clock is not None else {"start": time.monotonic(), "samples": 0}
        answered = {"screen": False}

        async def emit(ev: TurnEvent) -> None:
            ev = self._played(sat.name, ev)
            if ev is None:
                return
            recorder.event(ev)
            if ev.kind == "reply_audio":
                if at.phase != "speaking":
                    at.phase = "speaking"
                    await sat.send(msg("speaking"))
                if not ev.data.get("filler") and not answered["screen"]:
                    # the fallback's answer moves the screen to speaking too (#31, D115), as the first try's would
                    answered["screen"] = True
                    await self.to_screen(sat.name, "state", phase="speaking", turn=at.number)
                await self._send_speaker(at, ev.audio, clock)
            elif ev.kind == "reply_done":
                if ev.data.get("quiet"):
                    at.closing = True           # the tool's action was the answer (#143): no follow-up window
                await self.to_screen(sat.name, "reply", text=ev.data.get("text", ""), final=True)
            elif ev.kind == "tool_call":
                calls[ev.data.get("id")] = ev.data
            elif ev.kind == "tool_result":
                await self._screen_refusal(sat.name, ev)
                await self._screen_recipe(sat.name, ev, calls)

        calls: dict[Any, dict[str, Any]] = {}
        tools = await self.services.turn_tools(self.toolset, self._agent(sat.name).name)     # MCP tools (#84)
        turn = Turn(id=rec.id, device=dev, tools=tools,
                    tool_ctx=ToolContext(self.services, dev, dc.conv, rec.id), emit=emit, text=text,
                    history=list(dc.history), context=self._context(sat),
                    waited=cued, cue_pcm=self._night_cue(sat.name))
        if speaker or line:
            self._apply_speaker(turn, self._agent(sat.name).name, speaker, line)
        spoke = {"any": False, "answer": answered["screen"]}
        try:
            added = await brain.run_turn(turn)
            remember_reply(dc.conv, added)
            dc.history.extend(keep_for_history(added, dc.conv))
            said = (rec.reply or "").strip()
            if typed and said and not answered["screen"] and not at.cancelled.is_set():
                # a fallback that answers text with text only: the server says it, as on the first try (D134)
                await self._say_server(at, said, recorder, clock, spoke, "typed turn")
            dc.last = time.monotonic()
            if not typed:
                keep_conversation(self.turnlog, sat.name, sat.name, dc)
        except asyncio.CancelledError:
            rec.error = "cancelled"
            rec.ended = (at.end_why or at.end_reason) if at.cancelled.is_set() else "task_cancelled"
            raise
        except Exception as e:  # noqa: BLE001
            rec.error = f"fallback failed: {e}"
            at.failed = True
            await sat.send(msg("turn_error", reason="brain"))
        finally:
            if at.cancelled.is_set() and not rec.ended:
                rec.ended = at.end_why or at.end_reason
            rec = recorder.finish()
            self.turnlog.save(rec, b"", bytes(recorder.spk))
        # the answer plays out on the device before the turn goes on (or ends: a typed one's turn_end would cut it)
        left = clock["start"] + clock["samples"] / 16000 - time.monotonic()
        if left > 0 and not at.cancelled.is_set() and not at.exchange_cancel.is_set():
            # a barge-in (or the turn's end) during the wait stops it: the exchange sends stop_playback at once
            stop = asyncio.ensure_future(at.exchange_cancel.wait())
            end = asyncio.ensure_future(at.cancelled.wait())
            try:
                await asyncio.wait({stop, end}, timeout=left, return_when=asyncio.FIRST_COMPLETED)
            finally:
                stop.cancel()
                end.cancel()
                self._ended_while_playing(at, rec)
        return clock["samples"] > 0

    async def _screen_refusal(self, sat: str, ev: TurnEvent) -> None:
        """A safe-mode refusal goes to the screen in the server's own words, whatever the model then says."""
        res = ev.data.get("result") or {}
        if res.get("refused"):
            await self.to_screen(sat, "refused", reason=res["refused"], text=res.get("error", ""))

    async def _screen_recipe(self, sat: str, ev: TurnEvent, calls: dict[Any, dict[str, Any]]) -> None:
        """show_recipe went through: the recipe (cleaned up, tools/recipe.py) goes to the screen, which holds it."""
        if ev.data.get("name") != "show_recipe" or not (ev.data.get("result") or {}).get("shown"):
            return
        call = calls.get(ev.data.get("id")) or {}
        r = normalize_recipe(call.get("args"))
        if r is not None:
            await self.to_screen(sat, "recipe", **r)

    async def _send_speaker(self, at: ActiveTurn, pcm: bytes, clock: dict[str, float]) -> None:
        """Send reply audio in 20 ms frames, paced to stay at most the device's lead (0.4 s, or up to 1.5 s for a device
        that can hold more: hello caps.playout_s) ahead of real time."""
        lead = at.sat.lead_s
        for f in frames(pcm):
            if at.cancelled.is_set() or at.exchange_cancel.is_set():
                return
            ahead = clock["start"] + clock["samples"] / 16000 - time.monotonic()
            if ahead < 0:
                # the device has played all it was sent (a gap, as after a "working on it" cue): it plays from now,
                # so what comes next is paced from now, not sent at once to make up the gap (#31)
                clock["start"], clock["samples"] = time.monotonic(), 0
            elif ahead > lead:
                await asyncio.sleep(ahead - lead + 0.1)
            at.spk_seq = (at.spk_seq + 1) & 0xFFFF
            try:
                await at.sat.link.send_bytes(pack_audio(KIND_SPEAKER, at.number, at.spk_seq, f))
            except Exception:  # noqa: BLE001
                return
            clock["samples"] += len(f) // 2

    # ------------------------------------------------------------------ screens
    def mute_fields(self, sat: Satellite) -> dict[str, bool]:
        """The screen's `mute`: `state` is whether the satellite is muted at all; `device` its own switch,
        `screen` the screen's mute button (what a toggle flips)."""
        return {"state": sat.muted, "device": sat.mute, "screen": sat.screen_mute}

    async def _mute_changed(self, sat: Satellite) -> None:
        if sat.muted:
            sat.pending = None          # a wake's held audio is dropped, not kept for after the mute
            self._wakes.pop(sat.name, None)     # and a wake still waiting for the window opens nothing
            await self._end_turn(sat, "muted")
        await self.to_screen(sat.name, "mute", **self.mute_fields(sat))
        if not sat.muted:
            await self._maybe_alert(sat)

    async def apply_screen_mute(self, satellite: str, on: bool) -> None:
        """Mute or unmute `satellite` from a screen (the voice protocol's mute.set, or a protocol 1.0 mute tile).

        Kept across a device reconnect. When the satellite is offline the paired screens still hear the new bit.
        """
        self._screen_mute[satellite] = on
        log.info("screen mute: %s %s", "muted" if on else "unmuted", satellite)
        sat = self.satellites.get(satellite)
        if sat is None:
            for scr in self.screens.values():
                if scr.satellite == satellite:
                    await scr.send(msg("mute", state=on, device=False, screen=on))
            return
        sat.screen_mute = on
        await self._mute_changed(sat)

    async def screen_connected(self, name: str, link: Any) -> Screen:
        scr = Screen(name=name, satellite=self.cfg.screens.get(name), link=link)
        self.screens[name] = scr
        await self._greet_screen(scr)
        return scr

    async def screen_paired(self, name: str) -> bool:
        """The screen's voice device changed in the config (#222): a linked screen takes the new one now, as if it
        had just linked (a `hello` starts its voice state again), and drops the old one's timers and turn. True if
        it was linked."""
        scr = self.screens.get(name)
        if scr is None:
            return False
        scr.satellite = self.cfg.screens.get(name) or None
        scr.reading = False                   # `close` below takes a held reply down
        await self._greet_screen(scr, again=True)
        return True

    async def _greet_screen(self, scr: Screen, again: bool = False) -> None:
        """What a screen gets when it links: `hello`, then its voice device's state, the rings and the alerts.
        `again`: a screen already linked whose voice device changed; with none now, its timers and turn clear."""
        name, sat_name = scr.name, scr.satellite
        await scr.send(msg("hello", proto=PROTO, server_time=self.services.now()))
        if again:
            await scr.send(msg("close"))      # a reply the old device left held on it goes (its `reading` too)
        if again and not sat_name:
            await scr.send(msg("timers", list=[]))
            await scr.send(msg("state", phase="idle", turn=0))
        if sat_name:
            sat = self.satellites.get(sat_name)
            await scr.send(msg("satellite", online=sat is not None))
            await scr.send(msg("mute", **(self.mute_fields(sat) if sat else
                                           {"state": self._screen_mute.get(sat_name, False), "device": False,
                                            "screen": self._screen_mute.get(sat_name, False)})))
            await scr.send(msg("timers", list=self.timers_payload(sat_name)))
            await scr.send(self.sounds_msg(sat_name))
            d = self.services.sounds.dev(sat_name)
            await scr.send(msg("sound", playing=d.playing, sound=d.sound, volume=d.volume, ends_at=d.ends_at))
            await scr.send(msg("state", phase=sat.turn.phase if sat and sat.turn else "idle", turn=0))
        async with self._rings_lock:  # in order with the broadcasts
            rings = self.rings_payload(sat_name)
            self._rings_sent[scr.name] = rings
            await scr.send(msg("rings", list=rings))
        await self._replay_notices(name, scr)

    def screen_disconnected(self, scr: Screen) -> None:
        if self.screens.get(scr.name) is scr:
            del self.screens[scr.name]

    async def screen_message(self, scr: Screen, m: dict[str, Any]) -> None:
        t = m["t"]
        sat = self.satellites.get(scr.satellite or "")
        if t == "ping":
            await scr.send(msg("pong"))
            return
        if t == "hello":
            # optional for a screen (screens from before versions never send it); a wrong major ends the link
            v = check_proto(m)
            log.info("screen %s: fw %s, protocol %s", scr.name, m.get("fw", "?"),
                     "%d.%d" % v if v else "unversioned")
            scr.proto, scr.fw, scr.board = v, str(m.get("fw") or "")[:100], str(m.get("board") or "")[:40]
            scr.caps = dict(m["caps"]) if isinstance(m.get("caps"), dict) else {}
            return
        if t == "pong":
            return
        if t.startswith("fw.") and self.firmware is not None and self.firmware.on_message("screen", scr.name, m):
            return
        if t == "reading":
            scr.reading = bool(m.get("on"))
            return
        if t == "view" and m.get("name"):
            (scr.views.add if m.get("on") else scr.views.discard)(str(m["name"]))
            return
        if t == "mute.set" and scr.satellite:
            # The screen's mute button (protocol 1.1): mutes its satellite from the server side, whatever the
            # device's own switch says; kept while the device reconnects.
            await self.apply_screen_mute(scr.satellite, bool(m.get("state")))
            return
        if t == "notice.ack" and m.get("id"):
            # Got it on any screen takes the alert down everywhere it was shown (even a display-only screen)
            await self.events.close([str(m["id"])], "acked", by=scr.name)
            return
        if t == "timer.stop" and m.get("ids"):
            # Stop on a screen stops the rings it shows (only its own device's since 2026-12-21; ids it names)
            await self.services.timers.dismiss_ids([str(i) for i in m["ids"]])
            return
        if sat is None:
            await scr.send(msg("satellite", online=False))
            return
        snd = self.services.sounds
        try:
            if t == "tap_listen":
                await self.start_turn(sat, tap=True)
            elif t == "cancel":
                await self.cancel_turn(sat, "cancelled", why="cancelled (screen)")
            elif t == "sound.toggle":
                if snd.dev(sat.name).playing:
                    await snd.stop(sat.name)
                else:
                    await snd.play(sat.name)
            elif t == "sound.play":
                await snd.play(sat.name, m.get("sound"))
            elif t == "sound.stop":
                await snd.stop(sat.name)
            elif t == "sound.volume":
                await snd.volume(sat.name, level=int(m.get("level", 3)))
            elif t == "sound.minutes":
                d = snd.dev(sat.name)
                n = m.get("n")
                if d.playing:
                    await snd.sleep_timer(sat.name, float(n) if n else None)
                else:
                    await snd.play(sat.name, minutes=float(n) if n else None)
            elif t == "timer.cancel":
                await self.services.timers.cancel(str(m.get("id")))
            elif t == "timer.stop":
                await self.services.timers.dismiss(sat.name)
            elif t == "timer.snooze":
                await snooze(self.services.timers, sat.name)
            elif t == "timer.extend":
                await self._extend(sat.name, m)
        except Exception as e:  # noqa: BLE001
            await scr.send(msg("error", message=str(e)))
