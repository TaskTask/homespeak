# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Turn a screen config plus entity states into protocol 1.0 commands.

`render` is the 1.0 driver. Protocol 2 (`p2.py`) translates the same frames and is chosen in `driver_for` for the
whole screen; the two are never mixed in one publish.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
from typing import Any, Callable

from . import protocol as wire
from . import templates as tpl
from .model import local_now, page_group

StateFn = Callable[[str], dict[str, Any] | None]

_ON = {"on", "home", "online", "running", "ok", "open", "playing", "heat", "cool", "heat_cool", "dry", "fan_only"}
_DOWN = {"off", "unavailable", "unknown", "not_home", "offline", "dead"}


@dataclass
class Frame:
    """What to publish for the page on screen right now."""
    page_id: str
    wire_page: str
    messages: list[str]
    entities: set[str] = field(default_factory=set)
    protocol: str = wire.PROTOCOL_10
    note: str = ""


def driver_for(doc: dict[str, Any], linked: bool = False) -> str:
    """Which driver owns the whole screen. Protocol 2 only when the screen's config says `protocol: 2` and the
    screen said its protocol 2 hello on its link (`linked`); otherwise 1.0, whatever caps the firmware announced.
    Caps never select a second protocol on their own, and the two are never published together."""
    if str(doc.get("protocol") or "1.0") == "2" and linked:
        return wire.PROTOCOL_2
    return wire.PROTOCOL_10


def carousel(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [p for p in doc["pages"] if not p.get("hidden") and p["type"] != "doorbell"]


def page_by_id(doc: dict[str, Any], pid: str) -> dict[str, Any] | None:
    return next((p for p in doc["pages"] if p["id"] == pid), None)


def startup_page(doc: dict[str, Any]) -> str:
    if doc["screensaver"]["enabled"]:
        return "screensaver"
    return wake_page(doc)


def wake_page(doc: dict[str, Any]) -> str:
    """The page a tap leaves the screensaver or the doorbell for. Never the screensaver itself."""
    default = doc.get("default_page") or ""
    page = page_by_id(doc, default) if default else None
    if page and page["type"] != "doorbell":
        return page["id"]
    pages = carousel(doc)
    return pages[0]["id"] if pages else ""


def _state(ha: StateFn, entity: str) -> dict[str, Any] | None:
    if not entity or entity == "delete" or entity.startswith("navigate."):
        return None
    return ha(entity)


def _text_of(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\n", " ").strip()


def _number(state: dict[str, Any] | None) -> float | None:
    if not state:
        return None
    raw = state.get("state")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _rounded(state: dict[str, Any] | None, num: float) -> str:
    """A number as Home Assistant's frontend shows it: to the entity's display precision (`display_precision`,
    which the engine adds from the entity registry) when it has one, otherwise with at most three decimals and no
    trailing zeros (`497.00` is `497`, `65.138` stays)."""
    if num != num or num in (float("inf"), float("-inf")):
        return str(num)
    dp = (state or {}).get("display_precision")
    if isinstance(dp, int) and not isinstance(dp, bool) and 0 <= dp <= 10:
        text = f"{num:.{dp}f}"
    else:
        text = f"{num:.3f}".rstrip("0").rstrip(".")
    return text[1:] if text.startswith("-") and float(text) == 0 else text  # no "-0"


def _shown(state: dict[str, Any] | None) -> str:
    """A sensor's state text: a number as Home Assistant shows it (`_rounded`), anything else as it is."""
    raw = str((state or {}).get("state") or "")
    num = _number(state)
    return raw if num is None or num != num or num in (float("inf"), float("-inf")) else _rounded(state, num)


def _level(value: float | None, thresholds: dict[str, Any] | None) -> int:
    if value is None or not thresholds:
        return -1
    below = bool(thresholds.get("below"))
    order = (("critical", 3), ("serious", 2), ("warning", 1))
    matched = 0
    for name, lvl in order:
        if name not in thresholds:
            continue
        try:
            bound = float(thresholds[name])
        except (TypeError, ValueError):
            continue
        if (value <= bound) if below else (value >= bound):
            return lvl
    return matched


def _status_word(state: dict[str, Any] | None, explicit: str | None = None) -> str:
    if explicit in ("up", "warn", "down", "unknown"):
        return explicit
    if not state:
        return "unknown"
    raw = str(state.get("state") or "")
    attrs = state.get("attributes") or {}
    if attrs.get("device_class") == "problem":
        return "down" if raw == "on" else "up"
    if raw in _ON:
        return "up"
    if raw in _DOWN:
        return "down"
    return "unknown"


def _on(state: dict[str, Any] | None) -> bool:
    return bool(state) and str(state.get("state") or "") == "on"


def _display(state: dict[str, Any] | None, kind: str) -> tuple[str, int, bool]:
    """Value text, RGB565 colour, and whether the entity is on.

    cardEntities reads a light or switch as the character ``1`` or ``0`` (card_list.cpp). A cover's value
    on that page is six ``|`` fields, built by `_shutter_value`, not this text.
    """
    if not state:
        return "—", wire.COLOR_OFF, False
    raw = str(state.get("state") or "")
    attrs = state.get("attributes") or {}
    on = raw == "on"
    if kind in ("light", "switch", "fan"):
        return ("1" if on else "0"), (wire.COLOR_ON if on else wire.COLOR_OFF), on
    if kind == "shutter":
        pos = attrs.get("current_position")
        if raw == "open":
            text = "Open" if pos is None else f"{pos}%"
            return text, wire.COLOR_ON, True
        if raw == "opening":
            return "Opening", wire.COLOR_ON, True
        if raw == "closing":
            return "Closing", wire.COLOR_ON, True
        return ("Closed" if raw == "closed" else raw or "—"), wire.COLOR_OFF, raw not in ("closed", "off")
    if kind == "sensor":
        unit = attrs.get("unit_of_measurement") or ""
        text = _shown(state) if raw not in ("unknown", "unavailable") else "—"
        return (f"{text} {unit}".strip() if unit and text != "—" else text), wire.COLOR_TEXT, False
    return (raw or "—"), wire.COLOR_TEXT, on


# Home Assistant's own words and icons for a binary sensor's device class: (on text, off text, on icon, off icon).
_BINARY = {
    "door": ("Open", "Closed", "door-open", "door-closed"),
    "window": ("Open", "Closed", "window-open", "window-closed"),
    "garage_door": ("Open", "Closed", "garage-open", "garage"),
    "opening": ("Open", "Closed", "square-outline", "square"),
    "motion": ("Detected", "Clear", "motion-sensor", "motion-sensor-off"),
    "occupancy": ("Detected", "Clear", "home", "home-outline"),
    "presence": ("Home", "Away", "home", "home-outline"),
    "moisture": ("Wet", "Dry", "water", "water-off"),
    "smoke": ("Detected", "Clear", "smoke-detector-variant-alert", "smoke-detector-variant"),
    "lock": ("Unlocked", "Locked", "lock-open", "lock"),
}


def _binary(state: dict[str, Any] | None) -> tuple[str, str, bool]:
    """A binary sensor's text, default icon name and on flag, as Home Assistant shows it."""
    raw = str((state or {}).get("state") or "")
    if raw not in ("on", "off"):
        return ("—" if raw in ("", "unknown", "unavailable") else raw), "", False
    cls = str(((state or {}).get("attributes") or {}).get("device_class") or "")
    on_text, off_text, on_icon, off_icon = _BINARY.get(cls, ("On", "Off", "", ""))
    on = raw == "on"
    return (on_text if on else off_text), (on_icon if on else off_icon), on


def _kind_for(entity: str, action: str | None) -> str:
    if action == "mute" or entity.startswith("navigate."):
        return "button"
    domain = entity.split(".", 1)[0]
    return {"light": "light", "switch": "switch", "input_boolean": "switch", "cover": "shutter", "fan": "fan",
            "button": "button", "script": "button", "scene": "button", "input_button": "button"}.get(domain, "text")


_DEFAULT_ICON = {"light": "lightbulb", "switch": "light-switch", "fan": "fan", "shutter": "blinds",
                  "button": "gesture-tap-button"}


def _icon_for(kind: str, item: dict[str, Any]) -> str:
    chosen = wire.glyph(str(item.get("icon") or ""))
    if chosen:
        return chosen
    if item.get("action") == "mute":
        return wire.glyph("microphone-off")
    return wire.glyph(_DEFAULT_ICON.get(kind, ""))


def _cover_flag(features: int, bit: int) -> str:
    # Unknown features (0): offer the control. HA CoverEntityFeature OPEN 1, CLOSE 2, STOP 8.
    return "enable" if not features or features & bit else "disable"


def _shutter_value(state: dict[str, Any] | None) -> str:
    """cardEntities splits a cover value on ``|`` into icon, icon, icon, enable, enable, enable."""
    attrs = (state or {}).get("attributes") or {}
    try:
        features = int(attrs.get("supported_features") or 0)
    except (TypeError, ValueError):
        features = 0
    return "|".join([wire.glyph("arrow-up-bold"), wire.glyph("stop"), wire.glyph("arrow-down-bold"),
                     _cover_flag(features, 1), _cover_flag(features, 8), _cover_flag(features, 2)])


def _own_nav(doc: dict[str, Any], page: dict[str, Any]) -> list[str]:
    """A page's `nav` button, or a blank one when it has none or its target is not a page of this screen."""
    nav = page.get("nav") or {}
    entity = str(nav.get("entity") or "")
    target = entity.split(".", 1)[1] if entity.startswith("navigate.") else ""
    if not target or target == page["id"] or not page_by_id(doc, target):
        return wire.blank_nav()
    icon = wire.glyph(nav.get("icon") or "arrow-right-bold") or wire.glyph("arrow-right-bold")
    return wire.nav_button(entity, icon)


def _nav_pair(doc: dict[str, Any], page: dict[str, Any]) -> list[str]:
    if page.get("hidden"):
        # A hidden page is opened from another one: its left button goes back up to the home page, and its right
        # one is the page's own `nav` button when it has one (a thermostat page; the add-on's navItem2).
        home = wake_page(doc)
        if not home or home == page["id"]:
            up = wire.blank_nav()
        else:
            icon = wire.glyph(page.get("up_icon") or "arrow-up-bold") or wire.glyph("arrow-up-bold")
            up = wire.nav_button(f"navigate.{home}", icon)
        group = page_group(doc, page["id"])
        if group:
            # A page group (a loop): the right button is the next page of the group, the last back to the first.
            nxt = group[(group.index(page["id"]) + 1) % len(group)]
            return up + wire.nav_button(f"navigate.{nxt}", wire.glyph("arrow-right-bold"))
        return up + _own_nav(doc, page)
    pages = carousel(doc)
    ids = [p["id"] for p in pages]
    if page["id"] not in ids or len(ids) < 2:
        return wire.blank_nav() + wire.blank_nav()
    i = ids.index(page["id"])
    prev_id = ids[(i - 1) % len(ids)]
    next_id = ids[(i + 1) % len(ids)]
    return (wire.nav_button(f"navigate.{prev_id}", wire.glyph("chevron-left"))
            + wire.nav_button(f"navigate.{next_id}", wire.glyph("chevron-right")))


# The split home (`home_layout: split`): the firmware draws a cardGrid with no prev/next buttons, up to this many
# sensors (text items) as chips and the rest as tiles, as the home page (nightstand-screen src/ui/card_list.cpp).
SPLIT_HOME_CHIPS, SPLIT_HOME_TILES = 4, 6


def _split_home_fits(nav: list[str], kinds: list[str]) -> bool:
    """A grid page the firmware draws as the split home: no prev/next buttons, and few enough chips and tiles."""
    if nav != wire.blank_nav() + wire.blank_nav():
        return False
    chips = sum(1 for k in kinds if k == "text")
    tiles = sum(1 for k in kinds if k not in ("text", "delete"))
    return 0 < chips + tiles and chips <= SPLIT_HOME_CHIPS and tiles <= SPLIT_HOME_TILES


def _list_messages(doc: dict[str, Any], page: dict[str, Any], ha: StateFn,
                   split_home: bool = False) -> tuple[list[str], set[str]]:
    entities: set[str] = set()
    nav = _nav_pair(doc, page)
    fields = [page["title"], *nav]
    listing = page["type"] == "entities"
    for it in page["items"]:
        entity = it["entity"]
        if entity == "delete":
            fields += wire.blank_item()
            continue
        kind = _kind_for(entity, it.get("action"))
        icon = _icon_for(kind, it)
        if kind == "button":
            if entity.startswith("navigate."):
                target = page_by_id(doc, entity.split(".", 1)[1])
                fallback_name = (target or {}).get("title") or entity.split(".", 1)[1]
                btn_text = it.get("name") or "Open"
            elif it.get("action") == "mute":
                fallback_name = "Mute"
                btn_text = it.get("name") or "Mute"
            else:
                st = _state(ha, entity)
                fallback_name = (st or {}).get("attributes", {}).get("friendly_name") or entity.split(".", 1)[-1]
                btn_text = it.get("name") or "Press"
            name = it.get("name") or fallback_name
            fields += wire.item_fields("button", entity, icon, wire.COLOR_TEXT, name, btn_text)
            continue
        st = _state(ha, entity)
        entities.add(entity)
        value, color, _on_flag = _display(st, kind if kind != "text" else "sensor")
        if entity.startswith("binary_sensor."):
            value, default_icon, on = _binary(st)
            color = wire.COLOR_ON if on else wire.COLOR_TEXT
            if not it.get("icon") and default_icon:
                icon = wire.glyph(default_icon)
        name = it.get("name") or (st or {}).get("attributes", {}).get("friendly_name") or entity.split(".", 1)[-1]
        if kind == "shutter" and listing:
            value = _shutter_value(st)
        elif kind == "text" and not listing and not icon:
            # cardGrid draws the icon field, never the value, so a sensor's reading goes there as text.
            icon = value
        fields += wire.item_fields(kind, entity, icon, color, name, value)
    wire_name = wire.WIRE_PAGE[page["type"]]
    if page["type"] == "grid" and len(page["items"]) > 6:
        # More than 6 items is a cardGrid2, except a split home of up to 4 chips and 6 tiles: the firmware takes
        # only a cardGrid as its home page.
        kinds = fields[13::6]
        if not (split_home and _split_home_fits(nav, kinds)):
            wire_name = "cardGrid2"
    return [wire.page_type(wire_name), wire.entity_upd(fields)], entities


_MODE_ICON = {"off": "power", "heat": "fire", "cool": "snowflake", "heat_cool": "thermometer",
               "auto": "thermometer", "dry": "water-percent", "fan_only": "fan"}


def _fahrenheit(attrs: dict[str, Any], unit_system: str | None) -> bool:
    """``°F`` does not start with F. Home Assistant also keeps the unit on the config, not the entity."""
    raw = str(attrs.get("temperature_unit") or attrs.get("unit_of_measurement") or "")
    norm = raw.replace("°", "").replace("º", "").strip().upper()
    if norm.startswith("F"):
        return True
    if norm.startswith("C"):
        return False
    system = str(unit_system or "").replace("°", "").replace("º", "").strip().upper()
    return system.startswith("F") or system in ("US_CUSTOMARY", "IMPERIAL")


def _thermo_messages(doc: dict[str, Any], page: dict[str, Any], ha: StateFn,
                     unit_system: str | None = None) -> tuple[list[str], set[str]]:
    entity = page["entity"]
    st = _state(ha, entity) or {"state": "unknown", "attributes": {}}
    attrs = st.get("attributes") or {}
    unit = "°F" if _fahrenheit(attrs, unit_system) else "°C"
    current = attrs.get("current_temperature")
    current_txt = f"{current} {unit}" if current is not None else "—"
    target = attrs.get("temperature")
    target10 = int(round(float(target) * 10)) if target is not None else 0
    low = attrs.get("target_temp_low")
    high = attrs.get("target_temp_high")
    target2 = int(round(float(low) * 10)) if low is not None else -1
    if high is not None and low is not None:
        target10 = int(round(float(high) * 10))
    action = str(attrs.get("hvac_action") or st.get("state") or "")
    state_txt = "Off" if st.get("state") == "off" else action.replace("_", " ").title()
    tmin = attrs.get("min_temp", 50 if unit == "°F" else 10)
    tmax = attrs.get("max_temp", 90 if unit == "°F" else 30)
    step = attrs.get("target_temp_step", 1)
    modes = page.get("modes") or list(attrs.get("hvac_modes") or [])
    active = str(st.get("state") or "")
    mode_fields: list[str] = []
    for i in range(wire.THERMO_MODE_SLOTS):
        if i < len(modes):
            mode = str(modes[i])
            mode_fields += [wire.glyph(_MODE_ICON.get(mode, "thermometer")),
                            str(wire.COLOR_ON if mode == active else wire.COLOR_OFF),
                            "1" if mode == active else "0", mode]
        else:
            mode_fields += ["", "", "", ""]
    fields = [page["title"], *_nav_pair(doc, page), entity, current_txt, str(target10), state_txt,
              str(int(round(float(tmin) * 10))), str(int(round(float(tmax) * 10))),
              str(int(round(float(step) * 10)) or 5), *mode_fields, "Now", "State", state_txt, "",
              str(target2), "1"]
    if len(fields) != wire.THERMO_FIELDS:
        raise RuntimeError(f"thermostat payload is {len(fields)} fields, the firmware wants {wire.THERMO_FIELDS}")
    return [wire.page_type("cardThermo"), wire.entity_upd(fields)], {entity}


SeriesFn = Callable[[str, int, int], "list[float | None] | None"]
DomainFn = Callable[[str], list[str]]


def template_entities(text: str) -> set[str]:
    """Entity ids a template names (`states('x')`, `is_state('x', ...)`, `states.domain.object`)."""
    return tpl.refs(text)[0]


@dataclass
class _Data:
    """What one data-page render reads: states, a domain's entity ids (for `states.switch` in a template),
    recorder series (sparklines), and the time. `seen` collects every entity read."""
    ha: StateFn
    now: datetime
    tz: Any
    domain: DomainFn | None = None
    series: SeriesFn | None = None
    seen: set[str] = field(default_factory=set)

    def view(self) -> tpl.View:
        return tpl.View(self.ha, self.domain, self.now, self.tz, self.seen)

    def text(self, value: Any) -> str:
        return tpl.render_text(value, self.view())

    def truthy(self, value: Any) -> bool:
        return tpl.truthy(value, self.view())

    def state(self, entity: str) -> dict[str, Any] | None:
        if entity:
            self.seen.add(entity)
        return _state(self.ha, entity)


_DATA_WORDS = ("up", "warn", "down", "unknown")
_SEVERITY = {"critical": 3, "serious": 2, "warning": 1, "note": 0}
_STAT_NAMES = {"peak": "peak", "max": "max", "min": "min", "avg": "avg"}


def window_seconds(value: Any, default: int = 86400) -> int:
    """`90m`, `24h`, `7d` (or `true`: a day) as seconds."""
    if value is True or value in (None, ""):
        return default
    m = re.fullmatch(r"\s*(\d+)\s*([mhd])\s*", str(value))
    if not m:
        return default
    return int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]


def _window_label(seconds: int) -> str:
    if seconds % 86400 == 0 and seconds >= 2 * 86400:
        return f"-{seconds // 86400}d"
    if seconds % 3600 == 0:
        return f"-{seconds // 3600}h"
    return f"-{seconds // 60}m"


def _precise(state: dict[str, Any] | None, num: float, precision: Any) -> str:
    """A number to the item's `precision` when it sets one, else as Home Assistant shows it."""
    if isinstance(precision, int) and not isinstance(precision, bool) and 0 <= precision <= 6:
        text = f"{num:.{precision}f}"
        return text[1:] if text.startswith("-") and float(text) == 0 else text
    return _rounded(state, num)


def _value_text(state: dict[str, Any] | None, precision: Any) -> str:
    """A tile's or gauge's value: the number to its precision, other states as they are, nothing when absent."""
    if not state:
        return ""
    num = _number(state)
    if num is None or num != num:
        raw = str(state.get("state") or "")
        return "—" if raw in ("unknown", "unavailable") else raw
    return _precise(state, num, precision)


def _unit(row: dict[str, Any], state: dict[str, Any] | None, d: _Data) -> str:
    if "unit" in row:                       # `unit: ''` means none, even when the entity has one
        return d.text(row.get("unit"))
    return str(((state or {}).get("attributes") or {}).get("unit_of_measurement") or "")


def _since(state: dict[str, Any] | None, now: datetime) -> str:
    """How long an entity has been in its state: `12 min`, `9 h`, `3 d`; "" when Home Assistant didn't say."""
    raw = (state or {}).get("last_changed")
    if not raw:
        return ""
    try:
        when = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    secs = max(0, int((now - when).total_seconds()))
    if secs < 3600:
        return f"{max(1, secs // 60)} min"
    if secs < 86400:
        return f"{secs // 3600} h"
    return f"{secs // 86400} d"


def _rule_active(row: dict[str, Any], d: _Data) -> bool:
    """An alert rule is on when its `when:` template is true, or else when its entity is in `state` (default on)."""
    entity = str(row.get("entity") or "")
    st = d.state(entity)
    if row.get("when") not in (None, ""):
        return d.truthy(row.get("when"))
    return bool(st) and str(st.get("state")) == str(row.get("state") if row.get("state") is not None else "on")


def _short(num: float) -> str:
    """A sparkline bound: about three significant figures (`440`, `24.4`, `0.24`)."""
    if abs(num) >= 100:
        return str(int(round(num)))
    text = f"{num:.3g}"
    return text if "e" not in text else f"{num:.4f}".rstrip("0").rstrip(".")


def _scaled(values: list[float | None], lo: float, hi: float) -> list[int | None]:
    span = hi - lo
    out: list[int | None] = []
    for v in values:
        if v is None:
            out.append(None)
        elif span <= 0:
            out.append(128)
        else:
            out.append(max(0, min(255, round((v - lo) / span * 255))))
    return out


def _series_of(d: _Data, entity: str, window: Any, points: Any) -> list[float | None] | None:
    if d.series is None or not entity:
        return None
    try:
        n = max(2, min(96, int(points or 48)))
    except (TypeError, ValueError):
        n = 48
    values = d.series(entity, window_seconds(window), n)
    return values if values and any(v is not None for v in values) else None


def _section_fields(sec: dict[str, Any], d: _Data) -> list[str]:
    kind = sec["type"]
    rows = [row for row in (sec.get("entities") or []) if isinstance(row, dict)]
    items: list[str] = []
    summary = d.text(sec.get("summary")) if "summary" in sec else ""
    n = 0
    if kind == "stats":
        for row in rows:
            entity = str(row.get("entity") or "")
            st = d.state(entity)
            num = _number(st)
            value = d.text(row.get("value")) if "value" in row else _value_text(st, row.get("precision"))
            lvl = row.get("level")
            level = int(lvl) if isinstance(lvl, int) else _level(num, row.get("thresholds"))
            items += [entity, wire.glyph(str(row.get("icon") or "")), d.text(row.get("name")) or entity, value,
                      _unit(row, st, d), d.text(row.get("sub")), "" if level < 0 else str(level),
                      "1" if row.get("trend") else "0"]
            n += 1
    elif kind == "status":
        lines = []
        for row in rows:
            entity = str(row.get("entity") or "")
            st = d.state(entity)
            explicit = d.text(row.get("state")) if row.get("state") not in (None, "") else ""
            word = _status_word(st, explicit if explicit in _DATA_WORDS else None)
            if word == "up" and row.get("warning") not in (None, "") and d.truthy(row.get("warning")):
                word = "warn"
            if "detail" in row:
                detail = d.text(row.get("detail"))
            else:
                since = _since(st, d.now)
                detail = "" if not since else (f"up {since}" if word == "up" else f"for {since}")
            lines.append((word, [entity, word, d.text(row.get("name")) or entity, detail]))
        for _word, fields in lines:
            items += fields
        n = len(lines)
        if "summary" not in sec and lines:
            summary = f"{sum(1 for w, _ in lines if w == 'up')} of {len(lines)} up"
    elif kind == "gauge":
        for row in rows:
            entity = str(row.get("entity") or "")
            st = d.state(entity)
            num = _number(st)
            lo = _float(row.get("min", 0), 0)
            hi = _float(row.get("max", 100), 100)
            span = hi - lo or 1
            permille = -1 if num is None else max(0, min(1000, round((num - lo) / span * 1000)))
            level = _level(num, row.get("thresholds"))
            value = d.text(row.get("value")) if "value" in row else _value_text(st, row.get("precision"))
            items += [entity, d.text(row.get("name")) or entity, value, _unit(row, st, d), d.text(row.get("sub")),
                      str(permille), "" if level < 0 else str(level)]
            n += 1
    elif kind == "alerts":
        active = []
        for row in sec.get("rules") or []:
            if not isinstance(row, dict) or not _rule_active(row, d):
                continue
            entity = str(row.get("entity") or "")
            sev = str(row.get("severity") or "warning")
            sub = d.text(row.get("sub")) if "sub" in row else _since(d.state(entity), d.now)
            active.append((_SEVERITY.get(sev, 1), [entity, sev, d.text(row.get("title")) or entity, sub]))
        active.sort(key=lambda a: -a[0])
        for _rank, fields in active:
            items += fields
        for line in sec.get("footer") or []:
            text = d.text(line)
            if text:
                items += ["", "note", text, ""]
        n = len(items) // 4
    elif kind == "trend":
        entity = str(sec.get("entity") or "")
        st = d.state(entity)
        num = _number(st)
        precision = sec.get("precision")
        values = [v for v in (_series_of(d, entity, sec.get("window"), sec.get("points")) or []) if v is not None]
        stats = []
        for key in (sec.get("stat1") or "peak", sec.get("stat2") or "avg"):
            name = _STAT_NAMES.get(str(key))
            if not name or not values:
                stats.append("")
                continue
            v = {"peak": max, "max": max, "min": min}.get(name, lambda xs: sum(xs) / len(xs))(values)
            stats.append(f"{name} {_precise(st, v, precision)}")
        level = _level(num, sec.get("thresholds"))
        items += [entity, wire.glyph(str(sec.get("icon") or "")), d.text(sec.get("name")) or entity,
                  _value_text(st, precision), _unit(sec, st, d), stats[0], stats[1], "" if level < 0 else str(level)]
        if "summary" not in sec:
            summary = _window_label(window_seconds(sec.get("window")))
        n = 1
    title = d.text(sec.get("title"))
    columns = sec.get("columns") or 0
    try:
        columns = int(columns)
    except (TypeError, ValueError):
        columns = 0
    return [kind, title, summary, str(columns), str(n), *items]


def _float(value: Any, default: float) -> float:
    if isinstance(value, bool) or value in (None, ""):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _problem_badge(doc: dict[str, Any], d: _Data) -> tuple[int, int, str]:
    """Problems now across the screen's data pages (alert rules that are on; footer notes don't count), the worst
    level, and the page that lists them."""
    count = 0
    worst = 0
    target = ""
    for page in doc["pages"]:
        if page["type"] != "data":
            continue
        for sec in page["sections"]:
            if sec["type"] != "alerts":
                continue
            target = target or f"navigate.{page['id']}"
            for row in sec.get("rules") or []:
                if isinstance(row, dict) and _rule_active(row, d):
                    count += 1
                    worst = max(worst, _SEVERITY.get(str(row.get("severity") or "warning"), 1))
    return count, worst, target


def _data_messages(doc: dict[str, Any], page: dict[str, Any], d: _Data) -> tuple[list[str], set[str]]:
    count, worst, target = _problem_badge(doc, d)
    data_pages = [p for p in carousel(doc) if p["type"] == "data"]
    index = next((i for i, p in enumerate(data_pages) if p["id"] == page["id"]), None)
    if index is None:
        # Not in the carousel (hidden, opened from a button): no page dots; its back button is the nav pair's.
        index, data_pages = 0, []
    types = [s["type"] for s in page["sections"]]
    header = [page["title"], *_nav_pair(doc, page), page["layout"], str(index), str(len(data_pages)),
              str(count), str(worst), target, str(len(types)), *types]
    if len(header) < wire.DATA_HEADER_MIN:
        header.append("")
    messages = [wire.page_type("cardData"), wire.entity_upd(header)]
    for i, sec in enumerate(page["sections"]):
        body = _section_fields(sec, d)
        messages.append(wire.section_upd([str(i), *body]))
        if sec["type"] == "trend":
            messages.append(_trend_line(i, 0, str(sec.get("entity") or ""), d, sec.get("window"), sec.get("points"),
                                        sec.get("floor")))
        elif sec["type"] == "stats":
            rows = [row for row in (sec.get("entities") or []) if isinstance(row, dict)]
            for idx, row in enumerate(rows):
                if row.get("trend"):
                    messages.append(_trend_line(i, idx, str(row.get("entity") or ""), d, row.get("trend"),
                                                row.get("points"), row.get("floor")))
    return messages, set(d.seen)


def _trend_line(index: int, item: int, entity: str, d: _Data, window: Any = None, points: Any = None,
                floor: Any = None) -> str:
    """A sparkline from the recorder (`series`), scaled to 0-255 between its low and high (`floor` pins the low);
    a gap where there was no data. Without history yet it is the current value held flat, so the tile still draws."""
    values = _series_of(d, entity, window, points)
    if values is None:
        num = _number(_state(d.ha, entity))
        flat = [128 if num is None else 200] * 8
        return wire.trend_upd(index, item, "0", "100" if num is None else f"{num:g}", flat)
    known = [v for v in values if v is not None]
    lo, hi = min(known), max(known)
    if isinstance(floor, (int, float)) and not isinstance(floor, bool):
        lo = min(lo, float(floor))
    return wire.trend_upd(index, item, _short(lo), _short(hi), _scaled(values, lo, hi))


def _doorbell_messages(page: dict[str, Any]) -> tuple[list[str], set[str]]:
    fields = [page["title"], *wire.blank_nav(), *wire.blank_nav(), str(page["timeout"])]
    return [wire.page_type("cardDoorbell"), wire.entity_upd(fields)], {page["doorbell"], page["camera"]}


PICTURE_PAGE = "__picture"     # a pop-up picture (a route map, #30): not a page in the screen's file


def picture_frame(doc: dict[str, Any], ha: StateFn, caption: str, timeout_s: int,
                  now: datetime | None = None) -> Frame:
    """A pop-up picture on the doorbell layout: full screen, a small caption, closed by a tap or after timeout_s
    (the firmware's own timer, then bExit), so no firmware change was needed. The JPEG goes as a frame after it."""
    moment = now or datetime.now(timezone.utc)
    fields = [caption, *wire.blank_nav(), *wire.blank_nav(), str(timeout_s)]
    chrome_entities = {doc[k] for k in ("sleep_brightness", "screen_brightness") if isinstance(doc.get(k), str)}
    return Frame(PICTURE_PAGE, "cardDoorbell",
                 [*chrome(doc, ha, moment), wire.page_type("cardDoorbell"), wire.entity_upd(fields)], chrome_entities)


def _saver_messages(doc: dict[str, Any], ha: StateFn, now: datetime) -> tuple[list[str], set[str]]:
    # The clock is chrome()'s time~ and date~. Sending them again here drew the screensaver twice.
    del doc, ha, now
    return [wire.page_type("screensaver")], set()


_LDML = (("EEEE", "%A"), ("EEE", "%a"), ("MMMM", "%B"), ("MMM", "%b"), ("MM", "%m"), ("M", "%-m"),
         ("yyyy", "%Y"), ("yy", "%y"), ("dd", "%d"), ("d", "%-d"), ("HH", "%H"), ("H", "%-H"),
         ("hh", "%I"), ("h", "%-I"), ("mm", "%M"), ("ss", "%S"), ("a", "%p"))


def strftime_pattern(fmt: str) -> str:
    """A strftime format as it is, or a date pattern in the add-on's style (`EEEE, MMM dd`, Unicode LDML) turned
    into one. Letters outside the pattern table and anything in single quotes are kept as text."""
    if "%" in fmt:
        return fmt
    out, i = [], 0
    while i < len(fmt):
        if fmt[i] == "'":
            end = fmt.find("'", i + 1)
            end = len(fmt) if end < 0 else end
            out.append(fmt[i + 1:end] or "'")
            i = end + 1
            continue
        for pat, rep in _LDML:
            if fmt.startswith(pat, i):
                out.append(rep)
                i += len(pat)
                break
        else:
            out.append(fmt[i])
            i += 1
    return "".join(out)


def chrome(doc: dict[str, Any], ha: StateFn, now: datetime) -> list[str]:
    """Brightness, sleep timeout and the clock. Sent with every page and again when they change."""
    local = local_now(doc, now)
    sleep = _resolve_brightness(doc["sleep_brightness"], ha, local)
    active = _resolve_brightness(doc["screen_brightness"], ha, local)
    try:
        clock = local.strftime(strftime_pattern(doc["time_format"]))
    except ValueError:
        clock = local.strftime("%H:%M")
    try:
        date = local.strftime(strftime_pattern(doc["date_format"]))
    except ValueError:
        date = local.strftime("%a %-d %b")
    return [wire.dimmode(sleep, active, doc["background"]), wire.timeout_cmd(doc["sleep_timeout"]),
            wire.time_cmd(clock), wire.date_cmd(date)]


def _resolve_brightness(spec: Any, ha: StateFn, now: datetime) -> int:
    if isinstance(spec, int):
        return spec
    if isinstance(spec, str):
        st = _state(ha, spec)
        try:
            return max(0, min(100, int(float((st or {}).get("state")))))
        except (TypeError, ValueError):
            return 10
    minutes = now.hour * 60 + now.minute
    points: list[tuple[int, int]] = []
    for row in spec:
        if not isinstance(row, dict):
            continue
        t = str(row.get("time") or "")
        if not t[:1].isdigit():
            continue  # sunrise and sunset need the sun entity; a later pass can fill them
        parts = t.split(":")
        try:
            at = int(parts[0]) * 60 + int(parts[1])
            points.append((at, int(row["value"])))
        except (ValueError, TypeError, IndexError):
            continue
    points.sort()
    chosen = None
    for at, value in points:
        if at <= minutes:
            chosen = value
    if chosen is not None:
        return chosen
    # Before the earliest entry, the previous day's last wall-clock entry is in effect.
    return points[-1][1] if points else 10


def render(doc: dict[str, Any], page_id: str, ha: StateFn, now: datetime | None = None,
           *, unit_system: str | None = None, domain: DomainFn | None = None,
           series: SeriesFn | None = None, split_home: bool | None = None) -> Frame:
    """The commands for one page. `page_id` `screensaver` is the clock page.

    `now` defaults to UTC. `local_now` then moves it into the screen's time zone. A naive local clock
    tagged as UTC would shift the preview by the machine's offset. A data page's templates may also read a whole
    domain (`domain`: its entity ids) and its sparklines the recorder (`series`: values for an entity, a window in
    seconds and a number of points). `split_home`: the screen draws the split home (`home_layout: split` on firmware
    that takes it); by default, what the screen's file says.
    """
    moment = now or datetime.now(timezone.utc)
    note = ""
    chrome_entities = {doc[k] for k in ("sleep_brightness", "screen_brightness") if isinstance(doc.get(k), str)}
    if page_id == "screensaver":
        messages, entities = _saver_messages(doc, ha, moment)
        return Frame("screensaver", "screensaver", [*chrome(doc, ha, moment), *messages],
                     entities | chrome_entities, note=note)
    page = page_by_id(doc, page_id)
    if page is None:
        raise KeyError(page_id)
    if page["type"] in ("grid", "entities"):
        if split_home is None:
            split_home = doc.get("home_layout") == "split"
        messages, entities = _list_messages(doc, page, ha, split_home)
        wire_page = messages[0].split("~", 1)[1]
    elif page["type"] == "thermo":
        messages, entities = _thermo_messages(doc, page, ha, unit_system)
        wire_page = "cardThermo"
    elif page["type"] == "data":
        local = local_now(doc, moment)
        messages, entities = _data_messages(doc, page, _Data(ha, local, local.tzinfo, domain, series))
        wire_page = "cardData"
    else:
        messages, entities = _doorbell_messages(page)
        wire_page = "cardDoorbell"
    return Frame(page["id"], wire_page, [*chrome(doc, ha, moment), *messages], entities | chrome_entities, note=note)


def light_detail(entity: str, ha: StateFn) -> list[str]:
    st = _state(ha, entity) or {"state": "off", "attributes": {}}
    attrs = st.get("attributes") or {}
    on = "1" if st.get("state") == "on" else "0"
    bri = attrs.get("brightness")
    bri_field = "disable" if bri is None else str(round(int(bri) * 100 / 255))
    return [entity, "", str(wire.COLOR_ON if on == "1" else wire.COLOR_OFF), on, bri_field, "disable",
            "disable", "Color", "Temperature", "Brightness", "disable"]


def shutter_detail(entity: str, ha: StateFn) -> list[str]:
    st = _state(ha, entity) or {"state": "unknown", "attributes": {}}
    attrs = st.get("attributes") or {}
    pos = attrs.get("current_position")
    pos_field = "disable" if pos is None else str(int(pos))
    text = "—" if pos is None else f"{int(pos)}%"
    features = int(attrs.get("supported_features") or 0)
    # HA CoverEntityFeature: OPEN 1, CLOSE 2, STOP 8, SET_POSITION 4. Unknown features: offer all three.
    def en(bit: int) -> str:
        return "enable" if not features or features & bit else "disable"
    stop = "enable" if not features or features & 8 else "disable"
    up, halt, down = wire.glyph("arrow-up-bold"), wire.glyph("stop"), wire.glyph("arrow-down-bold")
    return [entity, pos_field, text, "Position", wire.glyph("blinds"), up, halt, down, en(1), stop,
            en(2), "", "", "", "", "disable", "disable", "disable", "disable"]


def in_quiet_hours(page: dict[str, Any], now: datetime) -> bool:
    if page.get("popup") != "quietHours":
        return False
    start = _minutes(page["quiet_start"])
    end = _minutes(page["quiet_end"])
    cur = now.hour * 60 + now.minute
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def _minutes(text: str) -> int:
    hour, minute = (int(p) for p in text.split(":"))
    return hour * 60 + minute
