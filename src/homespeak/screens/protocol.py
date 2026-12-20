# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Protocol 1.0 on the wire: tilde-separated commands to a custom-firmware screen, and the comma-separated
events it sends back.

Field order follows the MIT firmware (homespeak-hardware `src/core/page_model` and `protocol`): this module
only builds and reads those strings. Protocol 2 (`p2.py`) is the second driver behind `driver_for`; a screen
is never driven by both at once. Nothing here speaks Nextion or Tasmota.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

PROTOCOL_10 = "1.0"
PROTOCOL_2 = "2"

# Firmware constants (page_model.cpp): a nav button and a list item are 6 fields; a thermostat payload is 58.
NAV_FIELDS = 6
ITEM_FIELDS = 6
THERMO_MODE_SLOTS = 8
THERMO_FIELDS = 1 + NAV_FIELDS * 2 + 7 + THERMO_MODE_SLOTS * 4 + 6  # 58
DATA_HEADER_MIN = 1 + NAV_FIELDS * 2 + 8  # firmware rejects a shorter cardData header

COLOR_ON = 65504
COLOR_OFF = 33840
COLOR_TEXT = 65535
BG_DARK = 6371
BG_BLACK = 0

# homespeak-hardware src/core/icons.cpp: a private-use character U+E000+index is drawn as MDI
# U+F0001+index, and only U+E000..U+FDCF counts as an icon (page_model.cpp). The code points below
# are the MDI font shipped with that firmware's preview; the character we send is the private-use one.
_MDI = {
    "chevron-left": 0xF0141, "chevron-right": 0xF0142, "lightbulb": 0xF0335, "light-switch": 0xF097E,
    "toggle-switch": 0xF0521, "blinds": 0xF00AC, "window-shutter": 0xF111C, "arrow-up-bold": 0xF0737,
    "arrow-up": 0xF005D, "stop": 0xF04DB, "arrow-down-bold": 0xF072E, "arrow-down": 0xF0045,
    "thermometer": 0xF050F, "fire": 0xF0238, "snowflake": 0xF0717, "fan": 0xF0210, "power": 0xF0425,
    "water-percent": 0xF058E, "microphone-off": 0xF036D, "gesture-tap-button": 0xF12A8,
    "autorenew": 0xF006A, "home": 0xF02DC,
}
_PUA_FIRST = 0xE000
_PUA_LAST = 0xFDCF


_ALL_MDI: dict[str, int] = {}


def _all_mdi() -> dict[str, int]:
    """Every MDI name the firmware's full icon font has (mdi_codepoints.txt, read once). A 4 MB board's subset
    font may still lack one; it then draws nothing, as before."""
    if not _ALL_MDI:
        from importlib.resources import files
        for line in files(__package__).joinpath("mdi_codepoints.txt").read_text().splitlines():
            if line and not line.startswith("#"):
                name, _, cp = line.partition(" ")
                _ALL_MDI[name] = int(cp, 16)
    return _ALL_MDI


def glyph(name: str) -> str:
    """One icon character for a protocol field, or "" when the name is not one we know."""
    text = (name or "").strip()
    if text.startswith("mdi:"):
        text = text[4:]
    if len(text) == 1 and _PUA_FIRST <= ord(text) <= _PUA_LAST:
        return text
    cp = _MDI.get(text) or _all_mdi().get(text)
    if cp is None:
        return ""
    pua = cp - 0xF0001 + _PUA_FIRST
    if not _PUA_FIRST <= pua <= _PUA_LAST:
        return ""
    return chr(pua)

PAGE_TYPES = ("grid", "entities", "thermo", "data", "doorbell")
WIRE_PAGE = {"grid": "cardGrid", "entities": "cardEntities", "thermo": "cardThermo", "data": "cardData",
             "doorbell": "cardDoorbell"}


def tilde(*fields: str) -> str:
    """One command. `~` is the separator, so it is stripped from values."""
    return "~".join(str(f).replace("~", " ").replace("\x00", "") for f in fields)


def split_tilde(payload: str) -> list[str]:
    return payload.split("~")


def blank_nav() -> list[str]:
    return ["delete", "", "", "", "", ""]


def nav_button(entity: str, icon: str = "") -> list[str]:
    if not entity:
        return blank_nav()
    return ["button", entity, icon, str(COLOR_TEXT), "", ""]


def item_fields(kind: str, entity: str, icon: str, color: int, name: str, value: str) -> list[str]:
    return [kind, entity, icon, str(color), name, value]


def blank_item() -> list[str]:
    return ["delete", "", "", "", "", ""]


@dataclass
class Announcement:
    """What a screen says in `event,startup` after the legacy display-version fields."""
    version: str = ""
    model: str = ""
    device: str = ""
    firmware: str = ""
    screen: str = ""
    board: str = ""
    reset: str = ""
    caps: set[str] = field(default_factory=set)
    raw: str = ""

    @property
    def custom(self) -> bool:
        return bool(self.device)


@dataclass
class PanelEvent:
    kind: str
    entity: str = ""
    action: str = ""
    value: str = ""
    page: str = ""
    announcement: Announcement | None = None
    seq: int | None = None
    raw: str = ""


def parse_announcement(fields: list[str]) -> Announcement:
    """`event,startup,<version>,<model>[,key=value]...`."""
    ann = Announcement(version=fields[2] if len(fields) > 2 else "",
                       model=fields[3] if len(fields) > 3 else "", raw=",".join(fields))
    for part in fields[4:]:
        if "=" not in part:
            continue
        key, _, val = part.partition("=")
        if key == "device":
            ann.device = val
        elif key == "fw":
            ann.firmware = val
        elif key == "screen":
            ann.screen = val
        elif key == "board":
            ann.board = val
        elif key == "reset":
            ann.reset = val
        elif key == "caps":
            ann.caps = {c for c in val.split("+") if c}
    return ann


def parse_event(payload: str) -> PanelEvent | None:
    """A CustomRecv payload, or the event string inside it. Unknown text is None."""
    text = payload.strip()
    if text.startswith("{"):
        try:
            body = json.loads(text)
        except json.JSONDecodeError:
            return None
        if not isinstance(body, dict) or "CustomRecv" not in body:
            return None
        text = str(body["CustomRecv"])
    parts = text.split(",")
    if len(parts) < 2 or parts[0] != "event":
        return None
    kind = parts[1]
    ev = PanelEvent(kind=kind, raw=text)
    if kind == "startup":
        ev.announcement = parse_announcement(parts)
    elif kind == "buttonPress2" and len(parts) >= 4:
        ev.entity, ev.action = parts[2], parts[3]
        ev.value = ",".join(parts[4:]) if len(parts) > 4 else ""
    elif kind == "pageOpenDetail" and len(parts) >= 4:
        ev.page, ev.entity = parts[2], parts[3]
    elif kind == "sleepReached" and len(parts) >= 3:
        ev.page = parts[2]
    elif kind == "frameAck" and len(parts) >= 3:
        try:
            ev.seq = int(parts[2])
        except ValueError:
            return None
    elif kind == "renderCurrentPage":
        pass
    else:
        return None
    return ev


def command_topic(panel: str) -> str:
    return f"cmnd/{panel}/CustomSend"


def result_topic(panel: str) -> str:
    return f"tele/{panel}/RESULT"


def image_topic(panel: str) -> str:
    return f"cmnd/{panel}/Image"


def dimmode(sleep_pct: int, active_pct: int, background: str = "ha-dark") -> str:
    bg = BG_BLACK if background == "black" else BG_DARK
    return tilde("dimmode", str(sleep_pct), str(active_pct), str(bg))


def timeout_cmd(seconds: int) -> str:
    return tilde("timeout", str(max(0, seconds)))


def time_cmd(clock: str, extra: str = "") -> str:
    return tilde("time", clock, extra)


def date_cmd(text: str) -> str:
    return tilde("date", text)


def page_type(wire_page: str) -> str:
    return tilde("pageType", wire_page)


def entity_upd(fields: list[str]) -> str:
    return tilde("entityUpd", *fields)


def section_upd(fields: list[str]) -> str:
    return tilde("sectionUpd", *fields)


def trend_upd(index: int, item: int, lo: str, hi: str, points: list[int | None]) -> str:
    """A sparkline: values 0-255 between lo and hi; None is a gap (an empty value)."""
    csv = ",".join("" if p is None else str(p) for p in points)
    return tilde("trendUpd", str(index), str(item), lo, hi, csv)


def detail_upd(fields: list[str]) -> str:
    return tilde("entityUpdateDetail", *fields)
