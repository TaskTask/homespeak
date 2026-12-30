# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""What each device can do, in one answer (docs/plans/2026-12-23-device-capabilities.md, D124).

Devices already say a lot about themselves, in four formats: the voice `hello`'s `caps{}` (protocol 1.x), the screen
1.0 `event,startup` (`screen=WxH`, `caps=cardData+touch+...`), the screen protocol 2 hello (`[32, proto, fw, board, w,
h, caps, hashes]`) and, for the role, `devices.yaml`'s `capabilities:`. `resolve()` turns them, the board and what is
known about each board into one entry per capability:

    {"state": "yes" | "no" | "unknown", "value": ..., "source": "declared" | "inferred" | "role" | "off",
     "why": "" | "hardware" | "firmware" | "off", "from": "<where it came from, in words>"}

Two kinds of capability. A **feature** needs messages of the protocol (music, the photo page, alerts on the ring): a
connected device that doesn't say it can't do it, since its firmware has no way to. A **hardware** fact (a light
sensor, the screen's size, touch) can be missing from an older hello, so the board table fills it in, and failing
that it is unknown. A declared value always wins over the table. `off:` on the device (D41's per-device off switch)
only turns things off.

`resolve()` is a pure function, so the page, the voice agent and the tests share one answer. `Seen` remembers what
each device last said (data/devices/caps.json, runtime data, never config), so an offline device keeps its answer.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

YES, NO, UNKNOWN = "yes", "no", "unknown"


@dataclass(frozen=True)
class Cap:
    name: str
    label: str           # for the device page's "What it can do"
    kind: str            # "feature" (absent from a connected device's hello means no) or "hardware"
    side: str            # "voice", "screen" or "device"
    note: str = ""       # what it gates, for the page's hover text


REGISTRY: tuple[Cap, ...] = (
    Cap("voice", "Voice", "feature", "device", "Talks to an agent"),
    Cap("display", "Shows Homespeak's screen", "feature", "device", "Screen pages, replies and timers"),
    Cap("mic", "Microphone", "hardware", "voice"),
    Cap("speaker", "Speaker", "hardware", "voice"),
    Cap("aec", "Echo cancelling", "hardware", "voice"),
    Cap("media", "Plays music", "feature", "voice", "Music, and \"play music on\" this device"),
    Cap("notices", "Alerts on its light ring", "feature", "voice", "Urgent alerts and the doorbell glow on the ring"),
    Cap("sounds.generated", "Makes sleep sounds itself", "feature", "voice", "White, pink and brown noise"),
    Cap("timers.show", "Shows timers", "feature", "device", "Countdowns on the device"),
    Cap("screen.size", "Screen size", "hardware", "screen", "The page editor's canvas"),
    Cap("screen.touch", "Touchscreen", "hardware", "screen", "Buttons on its pages"),
    Cap("screen.backlight", "Dimmable backlight", "hardware", "screen", "Brightness levels"),
    Cap("sensor.light", "Light sensor", "hardware", "screen", "Brightness that follows the room's light"),
    Cap("screen.icons", "Icon font", "hardware", "screen", "Which icons it can draw"),
    Cap("screen.p2", "Homespeak screen link (protocol 2)", "feature", "screen"),
    Cap("screen.layout", "Density and split clock", "feature", "screen", "Comfortable or compact tiles, split home"),
    Cap("screen.photo", "Photo screensaver", "feature", "screen", "Family photos while idle"),
    Cap("screen.cache", "Photos on an SD card", "feature", "screen", "Photos kept on its card"),
    Cap("screen.doorbell", "Doorbell page", "feature", "screen", "The doorbell camera page"),
    Cap("screen.data", "Dashboard pages", "feature", "screen", "Dashboard (data) pages"),
    Cap("screen.swipe", "Swipe between pages", "feature", "screen", "Page groups"),
    Cap("ota", "Firmware updates", "hardware", "device", "How it gets new firmware"),
)
BY_NAME = {c.name: c for c in REGISTRY}

# The voice hello's caps{} keys, with the protocol minor each came in (protocol.md, Versions).
VOICE_KEYS = {"speaker": "speaker", "aec": "aec", "display": "display", "notices": "notices", "media": "media",
              "sounds.generated": "generated"}
# Screen hello caps names (1.0 startup and protocol 2), as homespeak-hardware sends them.
SCREEN_KEYS = {"screen.touch": "touch", "sensor.light": "lux", "screen.p2": "p2", "screen.layout": "layout",
               "screen.photo": "photo", "screen.cache": "cache", "screen.doorbell": "doorbell",
               "screen.data": "cardData", "screen.swipe": "swipe", "screen.backlight": "backlight-pwm"}
# Only a protocol 2 hello carries these; a screen heard only on 1.0 may still have them (unknown), unless it
# can't speak 2 at all (no `p2` in its 1.0 caps).
P2_ONLY = ("screen.layout", "screen.photo", "screen.cache")
# Names that came later (phase 4, with `ota`): from a screen that says none of them, absent is unknown (its build
# predates them); from one that says any, the build knows them all, so absent is a real no (#159).
NOT_YET_SENT = ("screen.swipe", "screen.backlight")
LATER_NAMES = ("swipe", "backlight-pwm", "ota")

# What is known about each board, for what its hello doesn't say (or before it ever connects).
BOARDS: dict[str, dict[str, Any]] = {
    "sunton-4.3": {"screen.size": {"w": 800, "h": 480}, "screen.touch": True, "screen.backlight": "pwm",
                   "screen.icons": "full", "ota": "homespeak"},
    "waveshare-7b": {"screen.size": {"w": 1024, "h": 600}, "screen.touch": True, "screen.backlight": "pwm",
                     "screen.icons": "full", "ota": "homespeak"},
    # The CrowPanel's backlight is on or off (homespeak-hardware board/backlight.cpp): no PWM in its builds.
    "crowpanel-7": {"screen.size": {"w": 800, "h": 480}, "screen.touch": True, "screen.backlight": False,
                    "screen.icons": "subset", "screen.cache": False, "ota": "homespeak"},
    # The Raspberry Pi screen app (homespeak-hardware src/linux, item 279): the 7B's geometry on an HDMI panel whose
    # brightness is its own dial (no software backlight), no light sensor, its photo cache on the Pi's disk.
    "rpi-hdmi-1024x600": {"screen.size": {"w": 1024, "h": 600}, "screen.touch": True, "screen.backlight": False,
                          "sensor.light": False, "screen.icons": "full", "ota": "homespeak"},
    "satellite1": {"mic": True, "speaker": True, "aec": True, "ota": "homespeak"},
    "voice-pe": {"mic": True, "speaker": True, "aec": True, "ota": "homespeak"},
    "voice-pe-8mb": {"mic": True, "speaker": True, "aec": True, "ota": "homespeak"},
    "mac": {"mic": True, "speaker": True, "screen.touch": False, "screen.backlight": False, "sensor.light": False,
            "ota": "app"},
}
BOARD_LABELS = {"sunton-4.3": "Sunton 4.3\"", "waveshare-7b": "Waveshare 7B", "crowpanel-7": "CrowPanel 7.0",
                "rpi-hdmi-1024x600": "Raspberry Pi screen",
                "satellite1": "Satellite1", "voice-pe": "Voice PE", "voice-pe-8mb": "Voice PE", "mac": "the Mac app"}


def _entry(state: str, value: Any, source: str, why: str = "", frm: str = "") -> dict[str, Any]:
    return {"state": state, "value": value, "source": source, "why": why, "from": frm}


def _yes(value: Any, source: str, frm: str) -> dict[str, Any]:
    return _entry(YES, value, source, "", frm)


def _no(source: str, why: str, frm: str) -> dict[str, Any]:
    return _entry(NO, False, source, why, frm)


def _unknown() -> dict[str, Any]:
    return _entry(UNKNOWN, None, "inferred", "", "")


def _size(text: Any) -> dict[str, int] | None:
    """`800x480` (1.0 startup) or (w, h) (protocol 2 hello) as {w, h}; None when it isn't one."""
    if isinstance(text, (list, tuple)) and len(text) == 2:
        w, h = text
        if not all(isinstance(x, int) and not isinstance(x, bool) for x in (w, h)):
            return None                 # a hello's numbers: only whole ones (never a float, inf or a bool)
    else:
        w, _, h = str(text or "").partition("x")
        if not (w.isdigit() and h.isdigit() and len(w) <= 5 and len(h) <= 5):
            return None
        w, h = int(w), int(h)
    return {"w": w, "h": h} if 0 < w <= 8192 and 0 < h <= 8192 else None


def voice_board(voice: dict[str, Any]) -> str:
    """The voice device's board: its hello's `board` (1.3), else `mac` for the Mac app (`fw` mac-...)."""
    board = str(voice.get("board") or "")
    if not board and str(voice.get("fw") or "").startswith("mac-"):
        return "mac"
    return board


def _by_board(entry: dict[str, Any] | None, name: str, board: str) -> dict[str, Any] | None:
    """The board table's value for `name`, when there is no answer yet."""
    if entry is not None and entry["state"] != UNKNOWN:
        return entry
    known = BOARDS.get(board) or {}
    if name not in known:
        return entry
    v = known[name]
    frm = f"from its board ({BOARD_LABELS.get(board, board)})"
    return _yes(v, "inferred", frm) if v else _no("inferred", "hardware", frm)


def resolve(*, voice_role: bool, display_role: bool, voice: dict[str, Any] | None = None,
            screen: dict[str, Any] | None = None, screen_board: str = "", off: list[str] | None = None,
            ) -> dict[str, dict[str, Any]]:
    """One answer per capability (REGISTRY's order).

    `voice`: the voice link's live state, `{connected, proto: "1.9", caps: {...}, board, fw}`; None or not
    connected: nothing declared. `screen`: the screen's, `{online, via: "1.0" | "2", caps: [...], size: "WxH",
    board}`, its last announcement (online or not, the screens engine keeps it). `screen_board`: the board in the
    screen's file, for a screen that never said its own. `off`: capability names the owner switched off."""
    voice = voice or {}
    screen = screen or {}
    out: dict[str, dict[str, Any]] = {}
    # Linked and its hello heard (`proto` comes with the caps; a voice engine from before caps sends neither).
    vlive = bool(voice.get("connected")) and isinstance(voice.get("caps"), dict) and bool(voice.get("proto"))
    vcaps: dict[str, Any] = voice.get("caps") if vlive else {}
    vfrm = f"its hello (protocol {voice.get('proto') or '1.0'})"
    vboard = voice_board(voice)
    scaps = {str(c) for c in (screen.get("caps") or [])}
    sheard = bool(screen.get("via"))           # an announcement came, now or earlier
    sp2 = screen.get("via") == "2"
    sfrm = "the screen's hello" + (" (protocol 2)" if sp2 else " (1.0)")
    sboard = str(screen.get("board") or "") or screen_board

    for cap in REGISTRY:
        n = cap.name
        e: dict[str, Any] | None = None
        if n == "voice":
            e = _yes(True, "role", "devices.yaml") if voice_role else _no("role", "hardware", "devices.yaml")
        elif n == "display":
            if display_role:
                e = _yes(True, "role", "devices.yaml")
            elif vlive and vcaps.get("display"):
                e = _yes(True, "declared", vfrm)
            else:
                e = _no("role", "hardware", "devices.yaml")
        elif n == "timers.show":
            if vlive and "timers" in vcaps:          # 1.11: it says whether it shows countdowns
                e = _yes(True, "declared", vfrm) if vcaps["timers"] is True else _no("declared", "hardware", vfrm)
            else:
                e = (_yes(True, "role", "it shows Homespeak's screen")
                     if display_role or (vlive and vcaps.get("display")) else _no("role", "hardware", "no screen"))
        elif cap.side == "voice":
            if not voice_role:
                e = _no("role", "hardware", "not a voice device")
            elif n == "mic" and vlive:
                e = _yes(True, "declared", "its voice link")
            elif vlive and VOICE_KEYS.get(n) in vcaps:
                v = vcaps[VOICE_KEYS[n]]
                if n == "sounds.generated":
                    v = [str(x) for x in v] if isinstance(v, list) else []
                ok = bool(v) and (n != "media" or isinstance(v, dict))
                e = _yes(v if n in ("media", "sounds.generated") else True, "declared", vfrm) if ok \
                    else _no("declared", "hardware" if cap.kind == "hardware" else "firmware", vfrm)
            elif vlive and cap.kind == "feature":
                e = _no("declared", "firmware", vfrm)
            e = _by_board(e, n, vboard)
        elif cap.side == "screen":
            mac_screen = not display_role and vlive and bool(vcaps.get("display"))
            if not display_role and not mac_screen:
                e = _no("role", "hardware", "no screen")
            elif mac_screen:
                # The device's own window or panel shows Homespeak's screen (the Mac app; a Pi with voice): protocol
                # 1.11's caps.screen{w, h, touch} says its size and touch, the board table the rest.
                vs = vcaps.get("screen") if isinstance(vcaps.get("screen"), dict) else {}
                if n == "screen.size" and _size((vs.get("w"), vs.get("h"))):
                    e = _yes(_size((vs.get("w"), vs.get("h"))), "declared", vfrm)
                elif n == "screen.touch" and isinstance(vs.get("touch"), bool):
                    e = _yes(True, "declared", vfrm) if vs["touch"] else _no("declared", "hardware", vfrm)
                else:
                    e = _by_board(None, n, vboard)
                if e is None and cap.kind == "feature":
                    e = _no("declared", "firmware", "it shows Homespeak's screen in its own window")
            elif n == "screen.size":
                sz = _size(screen.get("size"))
                e = _yes(sz, "declared", sfrm) if sz else None
            elif n == "screen.icons":
                e = None
            elif n == "screen.p2" and sp2:
                e = _yes(True, "declared", sfrm)    # the protocol 2 hello's caps leave p2 out: it is the hello
            elif sheard and SCREEN_KEYS.get(n) in scaps:
                e = _yes(True, "declared", sfrm)
            elif sheard and n in NOT_YET_SENT:
                if not any(x in scaps for x in LATER_NAMES):
                    e = None
                elif n == "screen.backlight":
                    e = _no("declared", "hardware", sfrm)    # it would say backlight-pwm: on or off only
                else:
                    e = _no("declared", "firmware", sfrm)
            elif sheard and n in P2_ONLY and not sp2:
                e = None if "p2" in scaps else _no("declared", "firmware", sfrm)
            elif sheard and cap.kind == "feature":
                e = _no("declared", "firmware", sfrm)
            elif sheard and n == "sensor.light":
                e = _no("declared", "hardware", sfrm)   # the firmware looks for the sensor at boot and says lux
            if not mac_screen:
                e = _by_board(e, n, sboard)
        elif n == "ota":
            # Declared: protocol 1.11's caps.ota (`homespeak`, `app`, `esphome-usb`), or `ota` in a screen's
            # protocol 2 caps (it takes fw.offer). Else the board's.
            if vlive and isinstance(vcaps.get("ota"), str) and vcaps["ota"]:
                e = _yes(vcaps["ota"], "declared", vfrm) if vcaps["ota"] != "none" else _no("declared", "hardware", vfrm)
            elif display_role and "ota" in scaps:
                e = _yes("homespeak", "declared", sfrm)
            else:
                board = sboard if display_role and sboard else vboard
                e = _by_board(None, n, board) or _by_board(None, n, vboard)
        out[n] = e or _unknown()

    for n in off or []:
        if n in out and out[n]["state"] == YES:
            out[n] = {**_no("off", "off", "switched off for this device"), "value": out[n]["value"]}
    return {n: {**e, "label": BY_NAME[n].label, "note": BY_NAME[n].note} for n, e in out.items()}


def can(caps: dict[str, dict[str, Any]], name: str) -> str:
    """yes, no or unknown for one capability (unknown for a name this server doesn't know)."""
    return (caps.get(name) or {}).get("state", UNKNOWN)


def registry() -> list[dict[str, str]]:
    """For the page: each capability's name, label and what it gates."""
    return [{"name": c.name, "label": c.label, "side": c.side, "note": c.note} for c in REGISTRY]


VOICE_FIELDS = ("proto", "caps", "board", "fw")
SCREEN_FIELDS = ("via", "caps", "size", "board")


class Seen:
    """What each device last said about itself: `{device: {"voice": {proto, caps, board, fw}, "screen": {via, caps,
    size, board}, "at": epoch s}}`, in `root/caps.json` (None: in memory only). Written only when it changes."""

    def __init__(self, root: Path | None, clock: Callable[[], float] = time.time):
        self.root = root
        self.clock = clock
        self.seen: dict[str, dict[str, Any]] = {}
        p = self._path()
        if p and p.exists():
            try:
                doc = json.loads(p.read_text())
                self.seen = doc if isinstance(doc, dict) else {}
            except (OSError, ValueError) as e:
                log.warning("capabilities: %s unreadable (%s); starting empty", p, e)

    def _path(self) -> Path | None:
        return self.root / "caps.json" if self.root else None

    def note(self, device: str, voice: dict[str, Any] | None, screen: dict[str, Any] | None) -> dict[str, Any]:
        """Remember what a live device says (voice: a linked device's hello; screen: its last report), and return
        the record: the live parts, and the remembered ones for a part that isn't live."""
        old = self.seen.get(device) or {}
        rec = dict(old)
        if voice:
            rec["voice"] = {k: voice.get(k) for k in VOICE_FIELDS}
        if screen:
            rec["screen"] = {k: screen.get(k) for k in SCREEN_FIELDS}
        if {k: rec.get(k) for k in ("voice", "screen")} != {k: old.get(k) for k in ("voice", "screen")}:
            rec["at"] = self.clock()
            if old:
                log.info("capabilities: %s said something new about itself", device)
            self.seen[device] = rec
            self._save()
        return rec

    def _save(self) -> None:
        p = self._path()
        if not p:
            return
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.seen, indent=1, sort_keys=True))
            os.replace(tmp, p)
        except OSError as e:
            log.warning("capabilities: could not write %s: %s", p, e)
