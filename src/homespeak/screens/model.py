# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A screen's config: `screens/<name>.yaml`. The voice engine does not read these files.

The shape is Homespeak's own. The importer fills it from an add-on's `panels.yaml`; the page and the
agent API write it back through the config store, which checks it with `validate` before anything is saved.
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
TOPIC = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
ENTITY = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
NAV_ENTITY = re.compile(r"^navigate\.[a-z0-9][a-z0-9_-]{0,63}$")
CLOCK = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")
CLOCK_HMS = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d:[0-5]\d$")
PAGE_TYPES = ("grid", "entities", "thermo", "data", "doorbell")
DATA_LAYOUTS = ("full", "top-bottom", "columns", "columns-60", "grid")
POPUPS = ("always", "never", "quietHours")
# How big the home, grid and entities tiles are drawn (comfortable: the 4.3"'s physical size; compact fits more), and
# the home page's layout (classic: the clock over a row of buttons; split: the clock and sensors left, tiles right).
# Protocol 2 screen keys 5 and 6, to firmware whose hello caps say `layout` (docs/screens.md).
DENSITIES = ("comfortable", "compact")
HOME_LAYOUTS = ("classic", "split")
SECTION_TYPES = ("stats", "status", "gauge", "trend", "alerts")
# The fields each page type keeps, besides id, type, title, hidden and up_icon. A save (`strict`) refuses a page
# that carries another type's fields, e.g. items left on a thermostat page after its type was changed.
PAGE_FIELDS = {
    "grid": ("items",),
    "entities": ("items",),
    "thermo": ("entity", "modes", "nav"),
    "doorbell": ("doorbell", "camera", "timeout", "popup", "quiet_start", "quiet_end"),
    "data": ("layout", "sections"),
}
_ALL_PAGE_FIELDS = {f for fields in PAGE_FIELDS.values() for f in fields}
HEADER = ("# Homespeak screen (phase 2). Custom firmware only; NSPanel / Tasmota stays on the add-on.\n"
          "# Edited from the web page or the agent API. Hand edits are fine; the screen engine reloads them.\n")


class ScreenError(ValueError):
    pass


def _name(name: Any, what: str) -> str:
    if not isinstance(name, str) or not NAME.match(name):
        raise ScreenError(f"{what} must be lowercase letters, digits, - and _ (up to 64 characters)")
    return name


def _int(value: Any, what: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ScreenError(f"{what} must be a whole number from {lo} to {hi}")
    if not lo <= value <= hi:
        raise ScreenError(f"{what} must be from {lo} to {hi}, not {value}")
    return value


def _from_minutes(total: int, what: str) -> str:
    """YAML 1.1 reads an unquoted `22:00` as 1320 minutes and `22:00:00` as seconds."""
    if total < 0:
        raise ScreenError(f"{what} must be HH:MM (24-hour), not {total}")
    if total >= 24 * 60:
        total //= 60
    hour, minute = divmod(total, 60)
    if hour > 23:
        raise ScreenError(f"{what} must be HH:MM (24-hour), not {total}")
    return f"{hour:02d}:{minute:02d}"


def _clock(value: Any, what: str) -> str:
    if isinstance(value, bool):
        raise ScreenError(f"{what} must be HH:MM (24-hour), not {value!r}")
    if isinstance(value, int):
        return _from_minutes(value, what)
    text = str(value or "").strip()
    if CLOCK_HMS.match(text):
        hour, minute, _second = text.split(":")
        text = f"{int(hour):02d}:{minute}"
    if not CLOCK.match(text):
        raise ScreenError(f"{what} must be HH:MM (24-hour), not {value!r}")
    hour, minute = text.split(":")
    return f"{int(hour):02d}:{minute}"


def _entity(value: Any, what: str, allow_nav: bool = False) -> str:
    text = str(value or "").strip()
    if text == "delete":
        return text
    if ENTITY.match(text) or (allow_nav and NAV_ENTITY.match(text)):
        return text
    raise ScreenError(f"{what} must be a Home Assistant entity id (domain.object), not {value!r}")


def _brightness(value: Any, what: str) -> Any:
    if isinstance(value, bool):
        raise ScreenError(f"{what} must be a percentage, an entity id, or a daily schedule")
    if isinstance(value, int):
        return _int(value, what, 0, 100)
    if isinstance(value, str) and ENTITY.match(value.strip()):
        return value.strip()
    if isinstance(value, list):
        out = []
        seen = set()
        for i, row in enumerate(value):
            if not isinstance(row, dict) or "time" not in row or "value" not in row:
                raise ScreenError(f"{what}[{i}] needs time and value")
            t = str(row["time"]).strip()
            if t not in ("sunrise", "sunset"):
                t = _clock(row["time"], f"{what}[{i}].time")
            if t in seen:
                raise ScreenError(f"{what} has two entries at {t}")
            seen.add(t)
            out.append({"time": t, "value": _int(row["value"], f"{what}[{i}].value", 0, 100)})
        if not out:
            raise ScreenError(f"{what} schedule is empty")
        return out
    raise ScreenError(f"{what} must be a percentage, an entity id, or a daily schedule")


SAVER_KINDS = ("clock", "photos")
PHOTO_OVERLAY = ("time", "date", "weather", "photo_date", "place")
PHOTO_TRANSITIONS = ("dip", "cut", "fade")


def _photos(raw: Any) -> dict[str, Any]:
    """`screensaver.photos`: when the photos start and change, the hours they show in, and what is on them."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ScreenError("screensaver.photos must be a mapping")
    hours = raw.get("hours") or {}
    if not isinstance(hours, dict):
        raise ScreenError("screensaver.photos.hours needs start and end")
    overlay = raw.get("overlay")
    if overlay is None:
        overlay = list(PHOTO_OVERLAY)
    if not isinstance(overlay, list) or any(o not in PHOTO_OVERLAY for o in overlay):
        raise ScreenError(f"screensaver.photos.overlay must list some of {', '.join(PHOTO_OVERLAY)}")
    transition = str(raw.get("transition") or "dip")
    if transition not in PHOTO_TRANSITIONS:
        raise ScreenError("screensaver.photos.transition must be dip, cut or fade")
    weather = str(raw.get("weather") or "")
    if weather and not (ENTITY.match(weather) and weather.startswith("weather.")):
        raise ScreenError("screensaver.photos.weather must be a weather.* entity")
    return {
        "after": _int(120 if raw.get("after") is None else raw.get("after"), "screensaver.photos.after", 0, 86400),
        "every": _int(60 if raw.get("every") is None else raw.get("every"), "screensaver.photos.every", 15, 86400),
        "hours": {"start": _clock(hours.get("start", "07:00"), "screensaver.photos.hours.start"),
                  "end": _clock(hours.get("end", "22:00"), "screensaver.photos.hours.end")},
        "overlay": [o for o in PHOTO_OVERLAY if o in overlay],
        "transition": transition,
        "weather": weather,
    }


def _saver(saver: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"enabled": bool(saver.get("enabled", True))}
    kind = str(saver.get("kind") or "clock")
    if kind not in SAVER_KINDS:
        raise ScreenError("screensaver.kind must be clock or photos")
    if kind == "photos" or saver.get("photos") is not None:
        out["kind"] = kind
        out["photos"] = _photos(saver.get("photos"))
    return out


def _item(raw: Any, where: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ScreenError(f"{where} must be a mapping")
    entity = _entity(raw.get("entity"), f"{where}.entity", allow_nav=True)
    item: dict[str, Any] = {"entity": entity}
    if entity == "delete":
        return item
    for key in ("name", "icon", "action"):
        if raw.get(key) not in (None, ""):
            item[key] = str(raw[key]).strip()
    if item.get("action") not in (None, "mute"):
        raise ScreenError(f"{where}.action must be mute when set")
    return item


def _nav(raw: Any, where: str) -> dict[str, Any] | None:
    """A thermostat page's own button to another page, as a grid tile links one: `entity: navigate.<page id>`, with
    an optional icon and name. The screen draws it as the right-hand button of a hidden page (the add-on's navItem2)."""
    if raw in (None, "", {}):
        return None
    if not isinstance(raw, dict):
        raise ScreenError(f"{where} must be a mapping with entity: navigate.<page id>")
    entity = str(raw.get("entity") or "").strip()
    if not NAV_ENTITY.match(entity):
        raise ScreenError(f"{where}.entity must be navigate.<page id>, not {entity!r}")
    nav: dict[str, Any] = {"entity": entity}
    for key in ("name", "icon"):
        if raw.get(key) not in (None, ""):
            nav[key] = str(raw[key]).strip()
    return nav


def _number(value: Any, what: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ScreenError(f"{what} must be a number, not {value!r}")
    return value


def _section(raw: Any, where: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ScreenError(f"{where} must be a mapping")
    kind = str(raw.get("type") or "")
    if kind not in SECTION_TYPES:
        raise ScreenError(f"{where}.type must be one of {', '.join(SECTION_TYPES)}, not {kind!r}")
    out = dict(raw)
    out["type"] = kind
    # rows always show in the saved order, as the designer lists them: an old `sort: problems_first` is dropped
    out.pop("sort", None)
    if out.get("columns") not in (None, ""):
        out["columns"] = _int(out["columns"], f"{where}.columns", 0, 12)
    for key in ("entities", "rules"):
        rows = out.get(key)
        if rows is None:
            continue
        if not isinstance(rows, list):
            raise ScreenError(f"{where}.{key} must be a list")
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ScreenError(f"{where}.{key}[{i}] must be a mapping")
            for numkey in ("min", "max"):
                if row.get(numkey) not in (None, ""):
                    _number(row[numkey], f"{where}.{key}[{i}].{numkey}")
            if row.get("level") not in (None, ""):
                _int(row["level"], f"{where}.{key}[{i}].level", 0, 3)
            if "thresholds" in row and row["thresholds"] is not None and not isinstance(row["thresholds"], dict):
                raise ScreenError(f"{where}.{key}[{i}].thresholds must be a mapping")
    if kind == "trend" and out.get("entity"):
        out["entity"] = _entity(out["entity"], f"{where}.entity")
    footer = out.get("footer")
    if footer is not None and (not isinstance(footer, list) or any(not isinstance(line, str) for line in footer)):
        raise ScreenError(f"{where}.footer must be a list of strings")
    return out


def _page(raw: Any, where: str, strict: bool = False) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ScreenError(f"{where} must be a mapping")
    kind = str(raw.get("type") or "")
    if kind not in PAGE_TYPES:
        raise ScreenError(
            f"{where}.type must be one of {', '.join(PAGE_TYPES)} (custom-firmware pages), not {kind!r}")
    pid = _name(str(raw.get("id") or ""), f"{where}.id")
    if strict:
        foreign = sorted(k for k in raw if k in _ALL_PAGE_FIELDS and k not in PAGE_FIELDS[kind]
                         and raw[k] not in (None, "", [], {}))
        if foreign:
            raise ScreenError(f"{where} ({pid}) is a {kind} page, which has no {', '.join(foreign)}: "
                              "change the page's type on the page, or remove them")
    page: dict[str, Any] = {"id": pid, "type": kind, "title": str(raw.get("title") or pid),
                            "hidden": bool(raw.get("hidden"))}
    if raw.get("up_icon"):
        # A hidden page's button back to the home page (the add-on's navItem1 icon); default arrow-up-bold.
        page["up_icon"] = str(raw["up_icon"])
    if kind in ("grid", "entities"):
        items = raw.get("items")
        if not isinstance(items, list) or not items:
            raise ScreenError(f"{where} needs at least one item")
        page["items"] = [_item(it, f"{where}.items[{i}]") for i, it in enumerate(items)]
    elif kind == "thermo":
        page["entity"] = _entity(raw.get("entity"), f"{where}.entity")
        if not page["entity"].startswith("climate."):
            raise ScreenError(f"{where}.entity must be a climate entity")
        raw_modes = raw.get("modes")
        if raw_modes is not None and not isinstance(raw_modes, list):
            raise ScreenError(f"{where}.modes must be a list of mode names")
        # YAML 1.1 reads a bare `off` as false: that is the mode off
        page["modes"] = ["off" if m is False else str(m) for m in (raw_modes or [])]
        nav = _nav(raw.get("nav"), f"{where}.nav")
        if nav:
            page["nav"] = nav
    elif kind == "doorbell":
        page["doorbell"] = _entity(raw.get("doorbell"), f"{where}.doorbell")
        page["camera"] = _entity(raw.get("camera"), f"{where}.camera")
        if not page["camera"].startswith("camera."):
            raise ScreenError(f"{where}.camera must be a camera entity")
        if page["doorbell"].split(".", 1)[0] not in ("binary_sensor", "event"):
            raise ScreenError(f"{where}.doorbell must be a binary_sensor or an event entity")
        page["timeout"] = _int(30 if raw.get("timeout") is None else raw.get("timeout"), f"{where}.timeout", 0, 600)
        popup = str(raw.get("popup") or "always")
        if popup not in POPUPS:
            raise ScreenError(f"{where}.popup must be one of {', '.join(POPUPS)}")
        page["popup"] = popup
        if popup == "quietHours":
            page["quiet_start"] = _clock(raw.get("quiet_start"), f"{where}.quiet_start")
            page["quiet_end"] = _clock(raw.get("quiet_end"), f"{where}.quiet_end")
            if page["quiet_start"] == page["quiet_end"]:
                raise ScreenError(f"{where} quiet hours need a start and an end that differ")
    else:
        layout = str(raw.get("layout") or "full")
        if layout not in DATA_LAYOUTS:
            raise ScreenError(f"{where}.layout must be one of {', '.join(DATA_LAYOUTS)}")
        sections = raw.get("sections")
        if not isinstance(sections, list) or not sections or len(sections) > 4:
            raise ScreenError(f"{where} needs 1 to 4 sections")
        page["layout"] = layout
        page["sections"] = [_section(s, f"{where}.sections[{i}]") for i, s in enumerate(sections)]
    return page


def _page_groups(raw: Any, pages: list[dict[str, Any]], strict: bool) -> list[list[str]]:
    """Loops of hidden pages (`page_groups: [[climate, floors], ...]`): on each, the right button goes to the next
    page of its group (the last back to the first) and a swipe either way moves through it; the left button stays
    the way home. A save refuses a page that is not hidden or not on the screen, a page in two groups, or a group
    of fewer than two; a file on disk loads with those left out, so a hand edit never stops a screen."""
    if raw in (None, "", []):
        return []
    if not isinstance(raw, list):
        raise ScreenError("page_groups must be a list of lists of page ids")
    by_id = {p["id"]: p for p in pages}
    seen: set[str] = set()
    out: list[list[str]] = []
    for i, group in enumerate(raw):
        if not isinstance(group, list):
            raise ScreenError(f"page_groups[{i}] must be a list of page ids")
        kept: list[str] = []
        for pid in group:
            pid = str(pid or "")
            page = by_id.get(pid)
            problem = ("is not a page of this screen" if page is None
                       else "is a doorbell page" if page["type"] == "doorbell"
                       else "is not hidden (pages you swipe to are already a loop)" if not page["hidden"]
                       else "is in another page group" if pid in seen or pid in kept
                       else "")
            if problem:
                if strict:
                    raise ScreenError(f"page_groups[{i}]: {pid!r} {problem}")
                continue
            kept.append(pid)
        if len(kept) < 2:
            if strict:
                raise ScreenError(f"page_groups[{i}] needs at least two pages")
            continue
        seen.update(kept)
        out.append(kept)
    if strict:
        for pid in seen:
            if by_id[pid].get("nav"):
                raise ScreenError(f"{pid} is in a page group, which sets its right button: remove its nav")
    return out


def page_group(doc: dict[str, Any], page_id: str) -> list[str] | None:
    """The page group `page_id` is in, or None."""
    return next((g for g in doc.get("page_groups") or [] if page_id in g), None)


LEGACY_PANEL = re.compile(r"[a-z0-9_]{1,64}")


def validate(name: str, doc: dict[str, Any], strict: bool = False) -> dict[str, Any]:
    """Normalize a screen document or raise ScreenError with a message that names the field.

    `strict` is for a save or a draft from the page: it also refuses a page in a shape its type does not allow
    (another type's fields on it). Files already on disk load without it, so an old hand edit never stops a screen.
    """
    if not isinstance(doc, dict):
        raise ScreenError("a screen config is a mapping")
    name = _name(name, "screen name")
    topic = str(doc.get("topic") or name)
    if not TOPIC.match(topic):
        raise ScreenError(f"topic must be the panel's MQTT name (letters, digits, - and _), not {topic!r}")
    tz = str(doc.get("time_zone") or "UTC")
    try:
        ZoneInfo(tz)
    except ZoneInfoNotFoundError:
        raise ScreenError(f"time_zone {tz!r} is not a known zone") from None
    protocol = str(doc.get("protocol") or "1.0")
    if protocol not in ("1.0", "2"):
        raise ScreenError("protocol must be 1.0 or 2")
    pages_in = doc.get("pages")
    if pages_in is None:
        pages_in = []
    if not isinstance(pages_in, list):
        raise ScreenError("pages must be a list")
    pages = [_page(p, f"pages[{i}]", strict) for i, p in enumerate(pages_in)]
    ids = [p["id"] for p in pages]
    if len(ids) != len(set(ids)):
        raise ScreenError("two pages share an id")
    default = str(doc.get("default_page") or "")
    if default:
        _name(default, "default_page")
        match = next((p for p in pages if p["id"] == default), None)
        if match is None:
            raise ScreenError(f"default_page {default!r} is not a page of this screen")
        if match["type"] == "doorbell":
            raise ScreenError("the doorbell page is never the default page")
    saver = doc.get("screensaver")
    if saver is None:
        saver = {}
    if not isinstance(saver, dict):
        raise ScreenError("screensaver must be a mapping")
    board = str(doc.get("board") or "")
    if board and board not in BOARDS:
        raise ScreenError("board must be one of " + ", ".join(BOARDS))
    if strict:
        _check_templates(pages)
        if board in SUBSET_BOARDS:
            _check_subset_icons(pages, board)
    paired = str(doc.get("paired_voice") or "")
    if paired:
        _name(paired, "paired_voice")
    background = str(doc.get("background") or "ha-dark")
    if background not in ("ha-dark", "black"):
        raise ScreenError("background must be ha-dark or black")
    density = str(doc.get("density") or "comfortable")
    if density not in DENSITIES:
        raise ScreenError("density must be comfortable or compact")
    home_layout = str(doc.get("home_layout") or "classic")
    if home_layout not in HOME_LAYOUTS:
        raise ScreenError("home_layout must be classic or split")
    groups = _page_groups(doc.get("page_groups"), pages, strict)
    legacy = str(doc.get("ha_legacy_panel") or "")
    if legacy and not LEGACY_PANEL.fullmatch(legacy):
        raise ScreenError("ha_legacy_panel is the panel's old MQTT name as Home Assistant has it (a-z, 0-9 and _), "
                          f"not {legacy!r}")
    # `rotation:` from before 2026-12-18 is ignored and dropped on the next save: nothing ever sent it to a screen
    # and the firmware has no rotation (docs/ux/2026-12-18-ux-pass.md).
    out = {
        "enabled": bool(doc.get("enabled")),
        "topic": topic,
        "locale": str(doc.get("locale") or "en"),
        "time_zone": tz,
        "time_format": str(doc.get("time_format") or "%H:%M"),
        "date_format": str(doc.get("date_format") or "%a %-d %b"),
        "sleep_timeout": _int(20 if doc.get("sleep_timeout") is None else doc.get("sleep_timeout"),
                              "sleep_timeout", 0, 86400),
        "sleep_brightness": _brightness(doc.get("sleep_brightness", 10), "sleep_brightness"),
        "screen_brightness": _brightness(doc.get("screen_brightness", 100), "screen_brightness"),
        "background": background,
        "density": density,
        "home_layout": home_layout,
        "default_page": default,
        "board": board,
        "host": str(doc.get("host") or ""),
        "paired_voice": paired,
        "protocol": protocol,
        "screensaver": _saver(saver),
        "pages": pages,
    }
    if groups:
        out["page_groups"] = groups
    from ..events.quiet import QuietError, parse as parse_quiet
    try:
        quiet = parse_quiet(doc.get("alert_quiet"))
    except QuietError as e:
        raise ScreenError(str(e)) from None
    if quiet:
        # No banner on this screen in these hours, house time (events/quiet.py, D135); kept only when set.
        out["alert_quiet"] = quiet
    greeting = doc.get("greeting", True)
    if not isinstance(greeting, bool):
        raise ScreenError("greeting is true or false")
    if not greeting:
        # No "Good morning" banner when the room comes alive (screens/greeting.py, #20); kept only when off.
        out["greeting"] = False
    if legacy:
        # The panel name protocol 1.0 firmware used for its own HA discovery: its old entities are taken over
        # (screens/ha_mqtt.py, D127).
        out["ha_legacy_panel"] = legacy
    return out


# The boards a screen file may name: the ESP32 screens, and the Raspberry Pi screen app (homespeak-hardware src/linux,
# item 279), a Pi on a 1024x600 HDMI touch panel.
BOARDS = ("sunton-4.3", "crowpanel-7", "waveshare-7b", "rpi-hdmi-1024x600")

# A board whose firmware embeds a subset of the icon font (4 MB flash): it draws nothing for any other icon.
SUBSET_BOARDS = {"crowpanel-7": "the CrowPanel 7.0"}
_SUBSET: set[str] = set()


def subset_icons() -> set[str]:
    """The MDI names in the CrowPanel 7.0's subset font (mdi_subset_crowpanel.txt, vendored from homespeak-hardware)."""
    if not _SUBSET:
        from importlib.resources import files
        for line in files(__package__).joinpath("mdi_subset_crowpanel.txt").read_text().splitlines():
            if not line.startswith("#"):
                _SUBSET.update(line.split())
    return _SUBSET


def _icons(pages: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """(where, icon) for every icon a screen's pages name."""
    out: list[tuple[str, str]] = []
    for i, page in enumerate(pages):
        where = f"pages[{i}] ({page['id']})"
        if page.get("up_icon"):
            out.append((f"{where}.up_icon", str(page["up_icon"])))
        if isinstance(page.get("nav"), dict) and page["nav"].get("icon"):
            out.append((f"{where}.nav", str(page["nav"]["icon"])))
        for j, item in enumerate(page.get("items") or []):
            if item.get("icon"):
                out.append((f"{where}.items[{j}]", str(item["icon"])))
        for j, sec in enumerate(page.get("sections") or []):
            if sec.get("icon"):
                out.append((f"{where}.sections[{j}]", str(sec["icon"])))
            for k, row in enumerate(sec.get("entities") or []):
                if isinstance(row, dict) and row.get("icon"):
                    out.append((f"{where}.sections[{j}].entities[{k}]", str(row["icon"])))
    return out


def _check_subset_icons(pages: list[dict[str, Any]], board: str) -> None:
    have = subset_icons()
    missing = [(where, icon) for where, icon in _icons(pages)
               if icon.removeprefix("mdi:") not in have and not icon.startswith("{")]
    if missing:
        where, icon = missing[0]
        more = f" (and {len(missing) - 1} more)" if len(missing) > 1 else ""
        raise ScreenError(f"{where}: {icon} is not in {SUBSET_BOARDS[board]}'s icon font, so the screen would draw "
                          f"nothing there{more}; pick another icon")


def _check_templates(pages: list[dict[str, Any]]) -> None:
    """A data page's templates must at least compile (screens/templates.py)."""
    from .templates import check

    def visit(value: Any, where: str) -> None:
        if isinstance(value, str):
            err = check(value)
            if err:
                raise ScreenError(f"{where}: template error: {err}")
        elif isinstance(value, dict):
            for k, v in value.items():
                visit(v, f"{where}.{k}")
        elif isinstance(value, list):
            for i, v in enumerate(value):
                visit(v, f"{where}[{i}]")

    for i, page in enumerate(pages):
        if page["type"] == "data":
            visit(page.get("sections"), f"pages[{i}] ({page['id']}).sections")


def dump_screen(doc: dict[str, Any]) -> str:
    return HEADER + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=100)


def load_text(name: str, text: str) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise ScreenError(f"screens/{name}.yaml: {e}") from None
    try:
        return validate(name, raw)
    except ScreenError as e:
        raise ScreenError(f"screens/{name}.yaml: {e}") from None


def load_dir(root: Path) -> dict[str, dict[str, Any]]:
    folder = Path(root) / "screens"
    if not folder.is_dir():
        return {}
    out = {}
    for path in sorted(folder.glob("*.yaml")):
        out[path.stem] = load_text(path.stem, path.read_text())
    return out


def local_now(doc: dict[str, Any], now: datetime | None = None) -> datetime:
    current = now or datetime.now(ZoneInfo("UTC"))
    if current.tzinfo is None:
        current = current.replace(tzinfo=ZoneInfo("UTC"))
    return current.astimezone(ZoneInfo(doc["time_zone"]))
