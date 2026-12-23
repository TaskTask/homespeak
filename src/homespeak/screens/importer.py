# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Read an add-on's `panels.yaml` and `panel_devices.yaml` into `screens/<name>.yaml`.

Custom-firmware panels only. A panel is imported when its model is `custom`, it is listed in
`panel_devices.yaml` (that file exists for the screenshot of our own firmware), it has a `cardData` or
`cardDoorbell` page, or its name is passed in `include`. An NSPanel model with none of those is reported and
left out, so the kitchen panel stays on the add-on.

Every imported screen is written `enabled: false`. Passwords in `panel_devices.yaml` are never copied.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from ..core.store import HEADER as DEVICE_HEADER
from ..core.store import _write
from .model import ScreenError, dump_screen, validate

NS_MODELS = {"eu", "us-p", "us-l"}
CARD_TYPE = {
    "cardGrid": "grid", "cardGrid2": "grid", "cardEntities": "entities", "cardThermo": "thermo",
    "cardData": "data", "cardDoorbell": "doorbell",
}
MUTE_ICONS = {"mdi:microphone-off", "mdi:microphone"}


class ImportError(ScreenError):
    pass


def _slug(text: str, fallback: str) -> str:
    raw = "".join(ch.lower() if ch.isalnum() else "-" for ch in (text or ""))
    raw = "-".join(p for p in raw.split("-") if p)
    return (raw or fallback)[:64]


def _unique_slug(base: str, used: set[str]) -> str:
    if base not in used:
        used.add(base)
        return base
    n = 2
    while True:
        suffix = f"-{n}"
        cand = f"{base[:64 - len(suffix)]}{suffix}"
        if cand not in used:
            used.add(cand)
            return cand
        n += 1


def _custom(name: str, panel: dict[str, Any], devices: dict[str, Any], include: set[str]) -> str | None:
    """None when this panel should be imported; otherwise the reason it was left out."""
    if name in include or name in devices or panel.get("model") == "custom":
        return None
    cards = list(panel.get("cards") or []) + list(panel.get("hiddenCards") or [])
    if any(isinstance(c, dict) and c.get("type") in ("cardData", "cardDoorbell") for c in cards):
        return None
    model = panel.get("model") or "eu"
    if model in NS_MODELS:
        return (f"{name}: model {model} with no custom page; left on the NSPanel add-on "
                f"(pass it in include to import it anyway)")
    return f"{name}: model {model!r} is not a custom-firmware screen"


def _is_voice_mute(entity: str, label: str, icon: str) -> bool:
    low_label = label.strip().lower()
    low_entity = entity.lower()
    if icon in MUTE_ICONS:
        return True
    if low_label in ("mute", "mic mute", "mute mic"):
        return True
    return "mic" in low_entity and "mute" in low_entity


def _item(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ImportError(f"an entity entry must be a mapping, not {raw!r}")
    entity = str(raw.get("entity") or "").strip()
    if not entity:
        raise ImportError("an entity entry needs entity:")
    item: dict[str, Any] = {"entity": entity}
    if raw.get("name"):
        item["name"] = str(raw["name"])
    if raw.get("icon"):
        item["icon"] = str(raw["icon"])
    label = str(raw.get("name") or "")
    icon = str(raw.get("icon") or "")
    if _is_voice_mute(entity, label, icon):
        item["action"] = "mute"
    return item


def _page(card: dict[str, Any], index: int, hidden: bool, used: set[str]) -> tuple[dict[str, Any], str]:
    src = str(card.get("type") or "")
    kind = CARD_TYPE.get(src)
    if kind is None:
        raise ImportError(
            f"card {index} type {src or '(missing)'} is an NSPanel card; this engine drives custom firmware only")
    title = str(card.get("title") or card.get("key") or kind)
    raw_key = str(card.get("key") or "")
    pid = _unique_slug(_slug(raw_key or title, f"page-{index}"), used)
    page: dict[str, Any] = {"id": pid, "type": kind, "title": title, "hidden": hidden}
    up = card.get("navItem1")
    if hidden and isinstance(up, dict) and up.get("icon"):
        page["up_icon"] = str(up["icon"])
    if kind in ("grid", "entities"):
        ents = card.get("entities")
        if not isinstance(ents, list) or not ents:
            raise ImportError(f"card {index} ({title}) needs entities")
        page["items"] = [_item(e) for e in ents]
    elif kind == "thermo":
        if not card.get("entity"):
            raise ImportError(f"card {index} ({title}) needs entity")
        page["entity"] = str(card["entity"])
        if card.get("supported_modes"):
            page["modes"] = [str(m) for m in card["supported_modes"]]
        # The add-on draws a hidden card's navItem2 as its right-hand button; Homespeak keeps one on a thermostat
        # page as `nav` (a link to another page only: a navItem2 that toggles an entity has no place here).
        nav = card.get("navItem2")
        if hidden and isinstance(nav, dict) and str(nav.get("entity") or "").startswith("navigate."):
            page["nav"] = {"entity": str(nav["entity"]).strip()}
            for key in ("name", "icon"):
                if nav.get(key):
                    page["nav"][key] = str(nav[key])
    elif kind == "doorbell":
        for key, dest in (("doorbell", "doorbell"), ("camera", "camera")):
            if not card.get(key):
                raise ImportError(f"card {index} ({title}) needs {key}")
            page[dest] = str(card[key])
        if "timeout" in card:
            page["timeout"] = card["timeout"]
        if card.get("popup"):
            page["popup"] = str(card["popup"])
        if card.get("quietStart") is not None:
            page["quiet_start"] = card["quietStart"]
        if card.get("quietEnd") is not None:
            page["quiet_end"] = card["quietEnd"]
    else:
        page["layout"] = str(card.get("layout") or "full")
        sections = card.get("sections")
        if not isinstance(sections, list) or not sections:
            raise ImportError(f"card {index} ({title}) needs sections")
        page["sections"] = sections
    return page, raw_key


def _loops(links: dict[str, str]) -> list[list[str]]:
    """Hidden cards whose navItem2 buttons lead round in a circle (A -> B -> A) are a page group: the add-on's
    nearest thing to one. A chain that ends, or runs into a circle it is not part of, stays as it is."""
    groups: list[list[str]] = []
    placed: set[str] = set()
    for start in links:
        if start in placed:
            continue
        path = [start]
        while (nxt := links.get(path[-1])) is not None and nxt not in path:
            path.append(nxt)
        if links.get(path[-1]) == start and len(path) >= 2:
            groups.append(path)
            placed.update(path)
    return groups


def panel_to_screen(name: str, panel: dict[str, Any], device: dict[str, Any] | None = None) -> dict[str, Any]:
    if not isinstance(panel, dict):
        raise ImportError(f"{name}: a panel entry must be a mapping")
    pages: list[dict[str, Any]] = []
    used: set[str] = set()
    key_map: dict[str, str] = {}
    links: dict[str, str] = {}  # hidden page id -> the raw target of its navItem2
    idx = 0
    for hidden, key in ((False, "cards"), (True, "hiddenCards")):
        for i, card in enumerate(panel.get(key) or []):
            if not isinstance(card, dict):
                raise ImportError(f"{name}: {key}[{i}] must be a mapping")
            try:
                page, raw_key = _page(card, idx, hidden, used)
            except ImportError as e:
                raise ImportError(f"{name}: {e}") from None
            pages.append(page)
            nav2 = card.get("navItem2")
            # a doorbell can't be in a page group, so a circle through one is not a group
            if (hidden and page["type"] != "doorbell" and isinstance(nav2, dict)
                    and str(nav2.get("entity") or "").startswith("navigate.")):
                links[page["id"]] = str(nav2["entity"]).split(".", 1)[1].strip()
            if raw_key:
                key_map.setdefault(raw_key, page["id"])
                key_map.setdefault(_slug(raw_key, ""), page["id"])
            idx += 1
    for page in pages:
        for item in [*(page.get("items") or []), *([page["nav"]] if page.get("nav") else [])]:
            ent = item.get("entity") or ""
            if ent.startswith("navigate."):
                raw_target = ent.split(".", 1)[1]
                resolved = key_map.get(raw_target) or _slug(raw_target, raw_target)
                item["entity"] = f"navigate.{resolved}"
    groups = _loops({pid: key_map.get(t) or _slug(t, t) for pid, t in links.items()})
    for page in pages:
        if any(page["id"] in g for g in groups):
            page.pop("nav", None)
    saver = panel.get("screensaver") or {}
    disabled = isinstance(saver, dict) and bool(saver.get("disable"))
    doc: dict[str, Any] = {
        "enabled": False,
        "topic": name,
        "locale": str(panel.get("locale") or "en"),
        "time_zone": str(panel.get("timeZone") or "UTC"),
        "time_format": str(panel.get("timeFormat") or "%H:%M"),
        "date_format": str(panel.get("dateFormat") or "%a %-d %b"),
        "sleep_timeout": panel.get("sleepTimeout") if panel.get("sleepTimeout") is not None else 20,
        "sleep_brightness": panel.get("sleepBrightness", 10),
        "screen_brightness": panel.get("screenBrightness", 100),
        "background": _background(panel.get("defaultBackgroundColor")),
        "default_page": "",
        "board": str((device or {}).get("board") or ""),
        "host": str((device or {}).get("host") or ""),
        "paired_voice": "",
        "protocol": "1.0",
        "screensaver": {"enabled": not disabled},
        "pages": pages,
    }
    if groups:
        doc["page_groups"] = groups
    default = str(panel.get("defaultCard") or "").strip()
    if default:
        raw_default = default.split(".", 1)[1] if default.startswith("navigate.") else default
        doc["default_page"] = key_map.get(raw_default) or _slug(raw_default, raw_default)
    return validate(name, doc)


def _already_enabled(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        existing = yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return False
    return isinstance(existing, dict) and bool(existing.get("enabled"))


def import_panels(panels_path: Path, out: Path, devices_path: Path | None = None,
                  include: list[str] | None = None) -> dict[str, Any]:
    """Write `screens/<name>.yaml` (disabled) and make sure each one is a display device.

    Validates every selected panel before writing anything to disk, writes atomically, and leaves
    any already-enabled `screens/<name>.yaml` untouched. Returns `imported`, `skipped`, `warnings`.
    """
    try:
        raw = yaml.safe_load(Path(panels_path).read_text()) or {}
    except (OSError, yaml.YAMLError) as e:
        raise ImportError(f"cannot read {panels_path}: {e}") from None
    panels = raw.get("nspanels") if isinstance(raw, dict) else None
    if not isinstance(panels, dict) or not panels:
        raise ImportError("panels.yaml needs an nspanels: map of panels")
    devices: dict[str, Any] = {}
    if devices_path and Path(devices_path).exists():
        try:
            devices = yaml.safe_load(Path(devices_path).read_text()) or {}
        except (OSError, yaml.YAMLError) as e:
            raise ImportError(f"cannot read {devices_path}: {e}") from None
        if not isinstance(devices, dict):
            raise ImportError("panel_devices.yaml must be a mapping of panel name to host, password and board")
    wanted = set(include or [])
    imported: list[str] = []
    skipped: list[str] = []
    warnings: list[str] = []
    staged: list[tuple[str, dict[str, Any]]] = []
    out = Path(out)
    for name, panel in panels.items():
        pname = str(name)
        reason = _custom(pname, panel or {}, devices, wanted)
        if reason:
            skipped.append(reason)
            continue
        device = devices.get(name) if isinstance(devices.get(name), dict) else {}
        if device.get("password") not in (None, ""):
            warnings.append(f"{pname}: admin password was not copied; set it as a secret at cutover, not in the config")
        color = str((panel or {}).get("defaultBackgroundColor") or "")
        if color and color not in ("ha-dark", "black"):
            warnings.append(f"{pname}: background {color!r} is not ha-dark or black; saved as ha-dark")
        try:
            doc = panel_to_screen(pname, panel or {}, device)
        except (ScreenError, TypeError, ValueError) as e:
            raise ImportError(str(e)) from None
        if _already_enabled(out / "screens" / f"{pname}.yaml"):
            warnings.append(f"{pname}: already enabled in screens/{pname}.yaml; left untouched")
            skipped.append(f"{pname}: already enabled")
            continue
        staged.append((pname, doc))
    if not staged and not skipped:
        raise ImportError("panels.yaml has no panels")
    for pname, doc in staged:
        _write(out / "screens" / f"{pname}.yaml", dump_screen(doc))
        _ensure_device(out, pname, doc)
        imported.append(pname)
    return {"imported": imported, "skipped": skipped, "warnings": warnings}


def _ensure_device(out: Path, name: str, doc: dict[str, Any]) -> None:
    from ..voice.config import ConfigError, device_capabilities
    path = out / "devices.yaml"
    data = yaml.safe_load(path.read_text()) if path.exists() else {}
    data = data or {}
    devs = dict(data.get("devices") or {})
    target_key = next(
        (k for k, v in devs.items() if isinstance(v, dict) and v.get("screen") == name),
        name,
    )
    cur = dict(devs.get(target_key) or {})
    if target_key in devs:
        try:
            caps = list(device_capabilities(target_key, cur))
        except ConfigError:
            caps = list(cur.get("capabilities") or [])
    else:
        caps = []
    if "display" not in caps:
        caps.append("display")
    cur["capabilities"] = caps
    if doc.get("board"):
        cur.setdefault("board", doc["board"])
    devs[target_key] = cur
    data["devices"] = devs
    ordered: dict[str, Any] = {"default_agent": data.get("default_agent") or "default"}
    for key, value in data.items():
        if key not in ("default_agent", "devices"):
            ordered[key] = value
    ordered["devices"] = devs
    _write(path, DEVICE_HEADER + yaml.safe_dump(ordered, sort_keys=False))


def _background(value: Any) -> str:
    text = str(value or "ha-dark")
    return text if text in ("ha-dark", "black") else "ha-dark"
