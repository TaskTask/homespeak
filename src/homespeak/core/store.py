# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The config directory as the web page edits it: voice agents (agents/<name>.yaml and the persona
agents/<name>.md) and which agent each device uses (devices.yaml). Core is the only process that writes it.

Every save is checked first by loading the whole voice config from a copy with the change in it (the same loader
the voice engine uses), so a save that the engine would refuse never reaches the files. Every save is also kept in
.history/ (who, when, the files before and after), so any version can be looked at and put back."""
from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from ..voice.agents import LINES, TTS_VENDORS
from ..voice.sounds.wake import WakeSound, WakeSoundError, parse as parse_wake_sound, to_yaml as wake_sound_yaml
from ..voice.config import (AGENTS_DIR, DEVICES_FILE, PEOPLE_FILE, PHONE_PLATFORMS, ROLES, VOICE_FILE, ConfigError,
                            device_capabilities, expand_env, load_home, parse_off, parse_wake_priority)
from .voices import LINE_EVENTS, friendly_model_name

NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
DEVICE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
HISTORY = ".history"
HISTORY_KEEP = 200
AGENT_KEYS = ("description", "human_name", "tts", "brain", "llm", "lines")
HEADER = "# Edited from Homespeak's web page. Hand edits are fine; the page reloads them.\n"


def slugify_device_id(text: str) -> str:
    """Turn a display name like 'Dev Bench Assistant' into a valid device id ('dev-bench-assistant')."""
    slug = re.sub(r"[^a-z0-9_-]+", "-", (text or "").strip().lower()).strip("-_")
    return slug[:64]


def default_screen_doc(screen_id: str, paired_voice: str = "", board: str = "sunton-4.3") -> dict[str, Any]:
    """A clean disabled starter screen config for a newly added display."""
    return {
        "enabled": False,
        "topic": screen_id,
        "locale": "en",
        "time_zone": "UTC",
        "time_format": "%H:%M",
        "date_format": "%a %-d %b",
        "sleep_timeout": 20,
        "sleep_brightness": 10,
        "screen_brightness": 100,
        "background": "ha-dark",
        "density": "comfortable",
        "home_layout": "classic",
        "default_page": "home",
        "board": board or "sunton-4.3",
        "host": "",
        "paired_voice": paired_voice or "",
        "protocol": "1.0",
        "screensaver": {"enabled": True},
        "pages": [
            {
                "id": "home",
                "type": "grid",
                "title": "Home",
                "hidden": False,
                "items": [{"entity": "light.example", "name": "Light"}],
            }
        ],
    }



ENTITY_ID = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
_VOICE_VAR = re.compile(r"^\$\{VOICE_[A-Z0-9_]+(:-[a-z0-9_.]*)?\}$")


def _entity_now(raw: Any) -> str:
    """An entity id from voice.yaml as it is now. Only a whole ${VOICE_...} (with its default) is expanded, and
    only to an entity id: never any other variable, so the page can't be made to show a key."""
    from ..voice.config import expand_env
    text = str(raw or "").strip()
    if _VOICE_VAR.match(text):
        now = str(expand_env(text))
        return now if ENTITY_ID.match(now) else text
    return text


def _hardware(name: str, v: dict[str, Any]) -> tuple[str, str, str]:
    """What a devices.yaml entry points at: its voice id, its screen and its roles. An update goes to that hardware,
    so an opt-in to updates holds for it only, until someone turns them on again for the new hardware (D133)."""
    caps = v.get("capabilities") if isinstance(v.get("capabilities"), list) else []
    voice = str(v.get("voice_id") or name) if "voice" in caps else ""
    return voice, str(v.get("screen") or ""), "+".join(sorted(str(c) for c in caps))


def _firmware_blocks(text: str | None) -> dict[str, Any]:
    """The devices whose updates from Homespeak are on in devices.yaml text ({} for none, or text that doesn't
    parse), each with the hardware it points at (_hardware), so a restore that moves an opted-in device to another
    voice board or screen differs too. Only `updates` counts: anything else in a `firmware:` block (a `locked:` from
    before D107) changes nothing."""
    try:
        doc = yaml.safe_load(text or "") or {}
    except yaml.YAMLError:
        return {}
    devs = doc.get("devices") if isinstance(doc, dict) else None
    if not isinstance(devs, dict):
        return {}
    return {str(k): _hardware(str(k), v) for k, v in devs.items()
            if isinstance(v, dict) and isinstance(v.get("firmware"), dict) and v["firmware"].get("updates") is True}

class StoreError(ValueError):
    pass


def _dump(data: Any) -> str:
    return HEADER + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120)


def _dump_devices(doc: dict[str, Any]) -> str:
    """devices.yaml as text. A device's area is the only place it has: a leftover `side:` from older files is
    dropped here, so the next save of devices.yaml leaves it out. So is a leftover `firmware: locked:` (the lock is
    gone, D107)."""
    def clean(v: Any) -> Any:
        if not isinstance(v, dict):
            return v
        v = {f: x for f, x in v.items() if f != "side"}
        if isinstance(v.get("firmware"), dict) and "locked" in v["firmware"]:
            v["firmware"] = {f: x for f, x in v["firmware"].items() if f != "locked"}
        return v
    devs = doc.get("devices")
    if isinstance(devs, dict):
        doc = {**doc, "devices": {k: clean(v) for k, v in devs.items()}}
    return _dump(doc)


def _write(path: Path, text: str | None) -> None:
    """Atomic: a reader sees the old file or the new one, never half of one. None deletes."""
    if text is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def clean_agent(d: dict[str, Any]) -> dict[str, Any]:
    """An agent's settings as the page sends them, reduced to what agents/<name>.yaml holds (empty values out)."""
    out: dict[str, Any] = {}
    if (d.get("description") or "").strip():
        out["description"] = str(d["description"]).strip()
    if (d.get("human_name") or "").strip():
        out["human_name"] = str(d["human_name"]).strip()
    tts = {k: v for k, v in (d.get("tts") or {}).items() if v not in (None, "")}
    if tts:
        if tts.get("vendor", "elevenlabs") not in TTS_VENDORS:
            raise StoreError(f"voice: vendor must be one of {TTS_VENDORS}")
        out["tts"] = tts
    if d.get("brain"):
        out["brain"] = str(d["brain"])
    llm = {k: v for k, v in (d.get("llm") or {}).items() if v not in (None, "")}
    if llm:
        out["llm"] = llm
    lines = {k: str(v).strip() for k, v in (d.get("lines") or {}).items() if k in LINES and (v or "").strip()}
    if lines:
        out["lines"] = lines
    return out


@dataclass
class Store:
    root: Path

    def __post_init__(self) -> None:
        self.root = Path(self.root)

    # ------------------------------------------------------------------ reading
    def _path(self, rel: str | Path) -> Path:
        """A path inside the config directory (never .history, never outside it)."""
        root = self.root.resolve()
        p = (root / rel).resolve()
        if root not in p.parents or (root / HISTORY) in (p, *p.parents):
            raise StoreError(f"not a config file: {rel}")
        return p

    def _read(self, rel: str | Path) -> str | None:
        p = self._path(rel)
        return p.read_text() if p.exists() else None

    def devices_doc(self) -> dict[str, Any]:
        return yaml.safe_load(self._read(DEVICES_FILE) or "") or {}

    def agent_names(self) -> list[str]:
        return sorted(p.stem for p in (self.root / AGENTS_DIR).glob("*.yaml"))

    @staticmethod
    def _name(name: Any) -> str:
        if not isinstance(name, str) or not NAME.match(name):
            raise StoreError("an agent's name is lowercase letters, digits, - and _ (up to 32)")
        return name

    def agent(self, name: str) -> dict[str, Any]:
        self._name(name)
        y = self._read(AGENTS_DIR / f"{name}.yaml")
        if y is None:
            raise StoreError(f"no agent {name!r}")
        return {"name": name, "settings": yaml.safe_load(y) or {}, "persona": self._read(AGENTS_DIR / f"{name}.md") or ""}

    def configured_tts_voices(self) -> dict[str, dict[str, str]]:
        """Voice IDs currently referenced by agents/*.yaml and voice/voice.yaml, grouped by vendor."""
        out: dict[str, dict[str, str]] = {"elevenlabs": {}, "fish": {}}
        for name in self.agent_names():
            y = yaml.safe_load(self._read(AGENTS_DIR / f"{name}.yaml") or "") or {}
            tts = y.get("tts") or {}
            vendor = str(tts.get("vendor") or "elevenlabs").strip()
            vid = str(expand_env(tts.get("voice") or "")).strip()
            if vendor in out and vid and "${" not in vid:
                out[vendor].setdefault(vid, name)
        v = yaml.safe_load(self._read(VOICE_FILE) or "") or {}
        for bname, b in (v.get("brains") or {}).items():
            tts = (b or {}).get("tts") or {}
            vendor = str(tts.get("vendor") or "elevenlabs").strip()
            vid = str(expand_env(tts.get("voice") or "")).strip()
            if vendor in out and vid and "${" not in vid:
                out[vendor].setdefault(vid, "")
        return out

    def wake_sound_options(self) -> dict[str, Any]:
        """What the Devices page offers for a device's wake sound: the chimes, the defaults, and when night is
        (`night:` in voice.yaml, where the night volume applies)."""
        from ..voice.sounds import wake
        v = yaml.safe_load(self._read(VOICE_FILE) or "") or {}
        n = v.get("night") if isinstance(v.get("night"), dict) else {}

        def hhmm(x: Any, default: str) -> str:
            try:
                m = wake.clock_minutes(x if x is not None else default, "night")
            except wake.WakeSoundError:
                return str(x)
            return f"{m // 60:02d}:{m % 60:02d}"
        return {"sounds": [{"id": k, "label": label} for k, (label, _) in wake.SOUNDS.items()],
                "default": wake.WakeSound().public(), "max_volume": 8,
                "night": {"start": hhmm(n.get("start"), "21:00"), "end": hhmm(n.get("end"), "07:00")}}

    def set_night(self, start: str, end: str, who: str) -> dict[str, Any]:
        """Night hours (`night:` in voice.yaml), from Settings. Only the `night:` entry's lines change: the rest of
        the file, comments included, stays as written. Other keys in it (reply volumes) are kept."""
        from ..voice.sounds import wake
        times = {}
        for key, val in (("start", start), ("end", end)):
            try:
                m = wake.clock_minutes(str(val or "").strip(), f"night.{key}")
            except wake.WakeSoundError as e:
                raise StoreError(str(e)) from None
            times[key] = f"{m // 60:02d}:{m % 60:02d}"
        if times["start"] == times["end"]:
            raise StoreError("night must start and end at different times")
        text = self._read(VOICE_FILE) or ""
        v = yaml.safe_load(text) or {}
        old = v.get("night") if isinstance(v.get("night"), dict) else {}
        night = {**{k: val for k, val in old.items() if k not in ("start", "end")}, **times}
        parts = [f'{k}: "{val}"' if k in ("start", "end") else f"{k}: {json.dumps(val)}" for k, val in night.items()]
        line = "night: { " + ", ".join(parts) + " }\n"
        lines = text.splitlines(keepends=True)
        at = next((i for i, ln in enumerate(lines) if re.match(r"night\s*:", ln)), -1)
        if at < 0:
            new_text = text + ("" if text.endswith("\n") or not text else "\n") + line
        else:
            end_at = at + 1
            # the entry runs on while lines are indented (a block mapping), blank lines inside it included
            while end_at < len(lines) and (lines[end_at][:1] in (" ", "\t") or (not lines[end_at].strip() and any(
                    ln[:1] in (" ", "\t") for ln in lines[end_at:end_at + 2] if ln.strip()))):
                end_at += 1
            comment = re.search(r"\s#.*$", lines[at].rstrip("\n")) if at + 1 == end_at else None
            keep = comment.group(0) if comment and "{" in lines[at] and "}" in lines[at] else ""
            new_text = "".join(lines[:at]) + line.rstrip("\n") + keep + "\n" + "".join(lines[end_at:])
        return self.commit({str(VOICE_FILE): new_text}, who, f"night {times['start']} to {times['end']}")

    # ------------------------------------------------------------------ voice.yaml entries set under Integrations
    @staticmethod
    def _set_top(text: str, key: str, value: Any) -> str:
        """`text` (voice.yaml) with the top-level entry `key` replaced by `value` (written as YAML), or removed when
        `value` is None. The rest of the file, comments included, stays as written; a new entry goes at the end."""
        lines = text.splitlines(keepends=True)
        at = next((i for i, ln in enumerate(lines) if re.match(rf"{re.escape(key)}\s*:", ln)), -1)
        block = "" if value is None else yaml.safe_dump({key: value}, sort_keys=False, allow_unicode=True,
                                                        default_flow_style=False, width=1000)
        if at < 0:
            return text if value is None else text + ("" if text.endswith("\n") or not text else "\n") + block
        end_at = at + 1
        while end_at < len(lines) and (lines[end_at][:1] in (" ", "\t") or (not lines[end_at].strip() and any(
                ln[:1] in (" ", "\t") for ln in lines[end_at:end_at + 2] if ln.strip()))):
            end_at += 1
        return "".join(lines[:at]) + block + "".join(lines[end_at:])

    def _voice_yaml(self) -> tuple[str, dict[str, Any]]:
        text = self._read(VOICE_FILE) or ""
        doc = yaml.safe_load(text) or {}
        return text, doc if isinstance(doc, dict) else {}

    def calendar_settings(self) -> dict[str, Any]:
        """`calendar:` in voice.yaml as the Integrations pages show it: the CalDAV account (no login: that is a
        secret), whether Home Assistant's calendars are read, and every listed calendar as {name, say, owner,
        access}."""
        _, doc = self._voice_yaml()
        cal = doc.get("calendar") if isinstance(doc.get("calendar"), dict) else {}
        out = []
        for c in cal.get("calendars") or []:
            if isinstance(c, str):
                out.append({"name": c, "say": c, "owner": "", "access": "anyone"})
            elif isinstance(c, dict) and c.get("name"):
                owner = str(c.get("owner") or "")
                out.append({"name": str(c["name"]), "say": str(c.get("say") or c["name"]), "owner": owner,
                            "access": str(c.get("access") or ("owner" if owner else "anyone"))})
        return {"caldav": dict(cal.get("caldav") or {}), "home_assistant": bool(cal.get("home_assistant", False)),
                "cache_minutes": cal.get("cache_minutes", 5), "calendars": out}

    def save_calendar(self, who: str, *, caldav: Any = ..., home_assistant: bool | None = None,
                      calendars: list[Any] | None = None, ha_names: bool | None = None,
                      cache_minutes: Any = None, what: str = "calendars") -> dict[str, Any]:
        """Change `calendar:` in voice.yaml. `caldav` is the account ({url, username_env, password_env}, or None to
        drop it); `home_assistant` turns Home Assistant's calendars on or off. `calendars` replaces the listed
        calendars of one provider: Home Assistant's (`ha_names=True`, named calendar.*) or the CalDAV account's
        (`ha_names=False`); the other provider's stay as they are."""
        text, doc = self._voice_yaml()
        cal = dict(doc.get("calendar")) if isinstance(doc.get("calendar"), dict) else {}
        if caldav is not ...:
            if caldav:
                cal["caldav"] = caldav
            else:
                cal.pop("caldav", None)
        if home_assistant is not None:
            if home_assistant:
                cal["home_assistant"] = True
            else:
                cal.pop("home_assistant", None)
        if cache_minutes is not None:
            try:
                m = float(cache_minutes)
            except (TypeError, ValueError):
                raise StoreError("cache_minutes must be a number") from None
            if not 0 <= m <= 120:
                raise StoreError("cache_minutes must be 0 to 120")
            cal["cache_minutes"] = int(m) if m == int(m) else m
        if calendars is not None:
            keep = [c for c in cal.get("calendars") or []
                    if (str(c if isinstance(c, str) else (c or {}).get("name") or "").startswith("calendar.")) != ha_names]
            new = []
            for c in calendars:
                if not isinstance(c, dict) or not str(c.get("name") or "").strip():
                    raise StoreError("each calendar needs a name")
                name = str(c["name"]).strip()
                if name.startswith("calendar.") != bool(ha_names):
                    raise StoreError(f"{name}: not one of this provider's calendars")
                entry: dict[str, Any] = {"name": name}
                say = str(c.get("say") or "").strip()
                if say and say != name:
                    entry["say"] = say
                owner = str(c.get("owner") or "").strip().lower()
                if owner:
                    entry["owner"] = owner
                access = str(c.get("access") or "").strip().lower()
                if access and access != ("owner" if owner else "anyone"):
                    entry["access"] = access
                new.append(entry)
            cal["calendars"] = keep + new
            if not cal["calendars"]:
                cal.pop("calendars")
        # a cache time with no calendar source left is nothing to keep
        new_text = self._set_top(text, "calendar", cal if set(cal) - {"cache_minutes"} else None)
        return self.commit({str(VOICE_FILE): new_text}, who, what)

    def ha_features(self) -> dict[str, str]:
        """What Home Assistant is used for besides the house itself: the weather and the shopping list entities."""
        _, doc = self._voice_yaml()
        w = doc.get("weather") if isinstance(doc.get("weather"), dict) else {}
        sl = doc.get("shopping_list") if isinstance(doc.get("shopping_list"), dict) else {}
        return {"weather": _entity_now(w.get("entity")), "weather_fallback": _entity_now(w.get("fallback")),
                "shopping_list": _entity_now(sl.get("entity"))}

    def save_ha_features(self, b: dict[str, Any], who: str) -> dict[str, Any]:
        """PUT {weather?, shopping_list?}: entity ids (empty: none). Only the entity changes; other keys stay."""
        text, doc = self._voice_yaml()
        for field, key, domain in (("weather", "weather", "weather."), ("shopping_list", "shopping_list", "todo.")):
            if field not in b:
                continue
            eid = str(b.get(field) or "").strip()
            if eid and not (eid.startswith(domain) and ENTITY_ID.match(eid)):
                raise StoreError(f"{field} must be a {domain}* entity")
            old = dict(doc.get(key)) if isinstance(doc.get(key), dict) else {}
            if eid:
                old["entity"] = eid
            else:
                old.pop("entity", None)
            text = self._set_top(text, key, old or None)
        return self.commit({str(VOICE_FILE): text}, who, "weather and shopping list")

    def voice_options(self) -> dict[str, Any]:
        """What the agent form offers: pipeline modes, friendly model presets, TTS vendors, and static line events."""
        v = yaml.safe_load(self._read(VOICE_FILE) or "") or {}
        brains = v.get("brains") or {}
        default_brain = v.get("brain")
        standard_models: list[dict[str, Any]] = []
        realtime_models: list[dict[str, Any]] = []
        for n, b in brains.items():
            b = b or {}
            kind = b.get("kind")
            model_id = (b.get("llm") or {}).get("model") or b.get("model") or ""
            item = {
                "brain": n,
                "model": model_id,
                "label": friendly_model_name(model_id, n),
                "default": n == default_brain,
                "effort": (b.get("llm") or {}).get("effort") or "",
            }
            if kind == "realtime":
                realtime_models.append(item)
            elif kind in ("chain", "text"):
                standard_models.append(item)
        modes: list[dict[str, Any]] = []
        if standard_models:
            modes.append({"id": "standard", "label": "Standard (STT → LLM → TTS)", "models": standard_models})
        if realtime_models:
            modes.append({"id": "realtime", "label": "Realtime (speech-to-speech)", "models": realtime_models})
        def_cfg = brains.get(default_brain) or {}
        default_mode = "realtime" if def_cfg.get("kind") == "realtime" else "standard"
        def_model = (def_cfg.get("llm") or {}).get("model") or def_cfg.get("model") or ""
        return {
            "brains": {n: {"kind": b.get("kind"), "model": (b.get("llm") or {}).get("model") or b.get("model"),
                           "tts": b.get("tts")} for n, b in brains.items()},
            "brain": default_brain,
            "default_mode": default_mode,
            "default_brain_label": friendly_model_name(def_model, default_brain or ""),
            "modes": modes,
            "tts_vendors": list(TTS_VENDORS),
            "lines": list(LINES),
            "line_events": list(LINE_EVENTS),
            "screens": sorted(p.stem for p in (self.root / "screens").glob("*.yaml")),
        }

    # ------------------------------------------------------------------ people (people.yaml, design/people.md)
    def _people_records(self) -> tuple[dict[str, dict[str, Any]], str]:
        """({key: record as people.yaml keeps it}, where they come from). Until the page first saves a person they
        are voice.yaml's `phones: people:`; that first save writes them all to people.yaml, which wins from then."""
        text = self._read(PEOPLE_FILE)
        if text is not None:
            recs = (yaml.safe_load(text) or {}).get("people") or {}
            return {str(k): dict(v or {}) for k, v in recs.items()}, str(PEOPLE_FILE)
        phones = (yaml.safe_load(self._read(VOICE_FILE) or "") or {}).get("phones") or {}
        out: dict[str, dict[str, Any]] = {}
        for k, v in ((phones.get("people") if isinstance(phones, dict) else None) or {}).items():
            v = {"notify": v} if isinstance(v, str) else dict(v or {})
            rec = {x: v[x] for x in ("say", "aliases", "role", "logins") if v.get(x) not in (None, "", [])}
            if v.get("notify"):
                rec["phone"] = {"notify": v["notify"], **({"platform": v["platform"]} if v.get("platform") else {})}
            out[str(k).strip().lower()] = rec
        return out, str(VOICE_FILE)

    def people(self) -> dict[str, Any]:
        """Everyone in the household, for the People page: one record each (how to say their name, other names,
        role, phone, sign-ins) and the calendars they own (voice.yaml, read-only here)."""
        recs, source = self._people_records()
        cal = (yaml.safe_load(self._read(VOICE_FILE) or "") or {}).get("calendar") or {}
        owns: dict[str, list[str]] = {}
        for c in (cal.get("calendars") or []) if isinstance(cal, dict) else []:
            if isinstance(c, dict) and c.get("owner") and str(c.get("access") or "owner") != "off":
                owns.setdefault(str(c["owner"]).strip().lower(), []).append(str(c.get("say") or c.get("name")))
        rows = []
        for key, r in recs.items():
            ph = r.get("phone") or {}
            aliases = r.get("aliases") or []
            logins = r.get("logins") or []
            rows.append({"key": key, "say": str(r.get("say") or key.capitalize()),
                         "aliases": [aliases] if isinstance(aliases, str) else list(aliases),
                         "role": str(r.get("role") or "adult"),
                         "phone": {"notify": str(ph.get("notify") or ""), "platform": str(ph.get("platform") or "ios")},
                         "logins": [logins] if isinstance(logins, str) else list(logins),
                         "calendars": owns.get(key, [])})
        return {"source": source, "people": rows, "roles": list(ROLES), "platforms": list(PHONE_PLATFORMS)}

    @staticmethod
    def _person(key: str, b: dict[str, Any]) -> dict[str, Any]:
        """A person's record from the page, as people.yaml keeps it; the loader checks it again on save."""
        def words(v: Any, what: str) -> list[str]:
            if v in (None, ""):
                return []
            if isinstance(v, str):
                v = [x for x in re.split(r"[,\n]", v)]
            if not isinstance(v, list):
                raise StoreError(f"{what} must be a list")
            out = [str(x).strip() for x in v if str(x).strip()]
            if any(len(x) > 120 for x in out) or len(out) > 20:
                raise StoreError(f"{what}: at most 20, each up to 120 characters")
            return list(dict.fromkeys(out))
        say = str(b.get("say") or "").strip()
        if not say or len(say) > 40:
            raise StoreError("a name to call them by is needed (up to 40 characters)")
        role = str(b.get("role") or "adult").strip().lower()
        if role not in ROLES:
            raise StoreError(f"role must be one of {', '.join(ROLES)}")
        rec: dict[str, Any] = {"say": say}
        aliases = [a.lower() for a in words(b.get("aliases"), "other names")]
        if aliases:
            rec["aliases"] = aliases
        rec["role"] = role
        ph = b.get("phone") or {}
        if not isinstance(ph, dict):
            raise StoreError("phone must be {notify, platform}")
        notify = str(ph.get("notify") or "").strip()
        notify = notify[len("notify."):] if notify.startswith("notify.") else notify
        if notify:
            if not re.fullmatch(r"[a-z0-9_]+", notify):
                raise StoreError("the phone's notify service is a name like mobile_app_my_phone")
            platform = str(ph.get("platform") or "ios").strip().lower()
            if platform not in PHONE_PLATFORMS:
                raise StoreError(f"the phone is one of {', '.join(PHONE_PLATFORMS)}")
            rec["phone"] = {"notify": notify, "platform": platform}
        logins = [x.lower() for x in words(b.get("logins"), "sign-ins")]
        if any(x.startswith(("api:", "oidc:api:")) for x in logins):
            raise StoreError("a sign-in can't be an API token")
        if logins:
            rec["logins"] = logins
        return rec

    def _save_people(self, recs: dict[str, dict[str, Any]], who: str, what: str) -> dict[str, Any]:
        text = _dump({"people": recs}) if recs else HEADER + "people: {}\n"
        try:
            return self.commit({str(PEOPLE_FILE): text}, who, what)
        except StoreError as e:
            raise StoreError(str(e).replace(f"{VOICE_FILE}: ", "")) from None

    def save_person(self, key: str, b: dict[str, Any], who: str) -> dict[str, Any]:
        """Add or change one person (the page is the only way to add one, D55). Their key is how voiceprints, cars and
        calendars name them, so it never changes once made."""
        key = str(key or "").strip().lower()
        if not NAME.fullmatch(key):
            raise StoreError("a person's key is lowercase letters, digits, - and _ (up to 32)")
        recs, _ = self._people_records()
        recs[key] = self._person(key, b)
        return self._save_people(recs, who, f"person {key}")

    def delete_person(self, key: str, who: str) -> dict[str, Any]:
        """Remove a person. Their voiceprints are separate (Settings > Voices, Forget). Refused while they own a
        calendar: the calendar's owner would be nobody."""
        recs, _ = self._people_records()
        key = str(key or "").strip().lower()
        if key not in recs:
            raise StoreError(f"no person {key!r}")
        owned = next((p["calendars"] for p in self.people()["people"] if p["key"] == key), [])
        if owned:
            raise StoreError(f"{key} owns {', '.join(owned)}; give the calendar another owner first")
        del recs[key]
        return self._save_people(recs, who, f"remove person {key}")

    # ------------------------------------------------------------------ checking and saving
    def check(self, changes: dict[str, str | None]) -> None:
        """Load the voice config from a copy of the directory with `changes` (relative path -> text, None to
        delete) applied; also validates any modified screens/*.yaml files. Raises StoreError with the loader's
        message if the voice or screen engine would refuse it."""
        from ..photos.base import PhotoError
        from ..screens.model import ScreenError, load_text
        with tempfile.TemporaryDirectory(prefix="homespeak-check-") as tmp:
            t = Path(tmp) / "config"
            shutil.copytree(self.root, t, ignore=shutil.ignore_patterns(HISTORY))
            for rel, text in changes.items():
                _write(t / rel, text)
            try:
                load_home(t)
                for rel, text in changes.items():
                    if text is not None and rel.startswith("screens/") and rel.endswith(".yaml"):
                        load_text(Path(rel).stem, text)
                    if text is not None and rel == "photos.yaml":
                        from ..photos.config import validate as validate_photos
                        validate_photos(yaml.safe_load(text))
            except (ConfigError, ScreenError, PhotoError, OSError, yaml.YAMLError) as e:
                raise StoreError(str(e).replace(str(t) + "/", "")) from None

    def commit(self, changes: dict[str, str | None], who: str, what: str) -> dict[str, Any]:
        """Check, then write the files and keep a history entry. Returns the entry (without file contents)."""
        before = {rel: self._read(rel) for rel in changes}
        changes = {rel: text for rel, text in changes.items() if before[rel] != text}
        if not changes:
            return {"id": None, "what": what, "unchanged": True}
        self.check(changes)
        for rel, text in changes.items():
            _write(self._path(rel), text)
        return self._remember(who, what, {rel: before[rel] for rel in changes}, changes)

    def _remember(self, who: str, what: str, before: dict[str, str | None], after: dict[str, str | None]) -> dict:
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y%m%dT%H%M%S%f")
        hid = stamp
        n = 0
        while (self.root / HISTORY / f"{hid}.json").exists() and n < 99:
            n += 1
            hid = f"{stamp}{n:02d}"
        entry = {"id": hid, "when": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "who": who, "what": what,
                 "before": before, "after": after}
        _write(self.root / HISTORY / f"{hid}.json", json.dumps(entry, indent=1))
        self._prune_history()
        return {k: entry[k] for k in ("id", "when", "who", "what")} | {"files": sorted(after)}

    def _prune_history(self) -> None:
        files = sorted((self.root / HISTORY).glob("*.json"))
        for old in files[:-HISTORY_KEEP]:
            old.unlink(missing_ok=True)

    def history(self, path_prefix: str = "", limit: int = 50, deny_prefix: str = "") -> list[dict[str, Any]]:
        """Newest first; each with a unified diff per file."""
        out = []
        for f in sorted((self.root / HISTORY).glob("*.json"), reverse=True):
            e = json.loads(f.read_text())
            files = [p for p in e["after"]
                     if p.startswith(path_prefix) and not (deny_prefix and p.startswith(deny_prefix))]
            if not files:
                continue
            diffs = {p: "".join(difflib.unified_diff((e["before"].get(p) or "").splitlines(True),
                                                     (e["after"].get(p) or "").splitlines(True),
                                                     fromfile=f"{p} (before)", tofile=f"{p} (after)"))
                     for p in files}
            out.append({"id": e["id"], "when": e["when"], "who": e["who"], "what": e["what"], "files": files,
                        "diff": diffs})
            if len(out) >= limit:
                break
        return out

    # ------------------------------------------------------------------ voice access (entities.yaml, D69)
    def entities_rel(self) -> str:
        """entities.yaml's path in the config directory (home_assistant.entities in voice.yaml, relative to it)."""
        try:
            p = load_home(self.root).entities_path
            return str(Path(p).resolve().relative_to(self.root.resolve()))
        except (ConfigError, ValueError, OSError):
            return "voice/entities.yaml"

    def entities_text(self) -> str:
        return self._read(self.entities_rel()) or ""

    def save_voice_access(self, changes: list[Any], snapshot: Any, who: str, *, person: bool = True,
                          dry_run: bool = False) -> dict[str, Any]:
        """The Voice access page's toggles and spoken names, written into entities.yaml (core/voice_access.py)."""
        from .voice_access import VoiceAccessError, apply_changes
        rel = self.entities_rel()
        try:
            text, what = apply_changes(self.entities_text(), snapshot, changes, person=person)
        except VoiceAccessError as e:
            raise StoreError(str(e)) from None
        if dry_run:
            self.check({rel: text})
            return {"id": None, "what": what, "dry_run": True}
        return self.commit({rel: text}, who, what)

    # ------------------------------------------------------------------ agents
    def _agent_changes(self, name: str, settings: dict[str, Any], persona: str) -> dict[str, str | None]:
        self._name(name)
        if "{rules}" not in persona:
            raise StoreError("the persona needs {rules} once: that's where the shared base prompt goes")
        persona = persona.replace("\r\n", "\n")
        if not persona.endswith("\n"):
            persona += "\n"
        return {f"{AGENTS_DIR}/{name}.yaml": _dump(clean_agent(settings)), f"{AGENTS_DIR}/{name}.md": persona}

    def validate_agent(self, name: str, settings: dict[str, Any], persona: str) -> None:
        """What save_agent would check, without writing anything; raises StoreError with the reason."""
        self.check(self._agent_changes(name, settings, persona))

    def save_agent(self, name: str, settings: dict[str, Any], persona: str, who: str) -> dict[str, Any]:
        changes = self._agent_changes(name, settings, persona)
        new = self._read(AGENTS_DIR / f"{name}.yaml") is None
        return self.commit(changes, who, f"{'new' if new else 'saved'} agent {name}")

    def create_agent(self, name: str, copy_from: str, who: str) -> dict[str, Any]:
        self._name(name)
        if (self.root / AGENTS_DIR / f"{name}.yaml").exists():
            raise StoreError(f"there is already an agent {name!r}")
        src = self.agent(copy_from)
        return self.save_agent(name, src["settings"], src["persona"], who)

    def delete_agent(self, name: str, who: str) -> dict[str, Any]:
        self.agent(name)
        d = self.devices_doc()
        if (d.get("default_agent") or "default") == name:
            raise StoreError(f"{name} is the default agent; pick another default first")
        users = [n for n, dev in (d.get("devices") or {}).items() if (dev or {}).get("agent") == name]
        if users:
            raise StoreError(f"{', '.join(users)} use {name}; give them another agent first")
        return self.commit({f"{AGENTS_DIR}/{name}.yaml": None, f"{AGENTS_DIR}/{name}.md": None}, who,
                           f"deleted agent {name}")

    # ------------------------------------------------------------------ devices
    @staticmethod
    def _device_id(device_id: str, what: str = "device id") -> str:
        if not isinstance(device_id, str) or not DEVICE_ID.match(device_id):
            raise StoreError(f"{what} must be lowercase letters, digits, - and _ (up to 64 characters)")
        return device_id

    @staticmethod
    def _off_of(dev: Any) -> list[str]:
        """The device's `off:` (D124) as the page shows it: [] for none or a bad value (the save reports that)."""
        v = (dev or {}).get("off") if isinstance(dev, dict) else None
        v = [v] if isinstance(v, str) else v
        return [str(x) for x in v if isinstance(x, str) and x.strip()] if isinstance(v, list) else []

    @staticmethod
    def _safe_caps(name: str, dev: Any) -> list[str]:
        try:
            return device_capabilities(name, dev)
        except ConfigError:
            return []

    def _screen_summary(self, screen_id: str) -> tuple[dict[str, Any] | None, str, bool]:
        """Return (doc_or_none, error_text, file_exists) for `screens/<screen_id>.yaml`."""
        from ..screens.model import ScreenError, load_text
        if not screen_id or not DEVICE_ID.match(screen_id):
            return None, "", False
        text = self._read(f"screens/{screen_id}.yaml")
        if text is None:
            return None, "", False
        try:
            return load_text(screen_id, text), "", True
        except (ScreenError, OSError) as e:
            return None, str(e), True

    def _logical_rows(self) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """Assemble normalized logical devices from devices.yaml and screens/*.yaml.

        Returns `(logical_devices, shadow_to_owner)` where `shadow_to_owner` maps any legacy display-only
        record in devices.yaml that was folded into its paired voice device (e.g. `voice_dev` -> `voice-office`).
        """
        d = self.devices_doc()
        default_agent = d.get("default_agent") or "default"
        raw_devices = d.get("devices") or {}

        # Fold legacy split pairs: voice record A with `screen: B` + display-only record B -> one logical device A.
        shadow_to_owner: dict[str, str] = {}
        screen_refs: dict[str, list[str]] = {}
        for key, dev in raw_devices.items():
            dev = dev or {}
            caps = self._safe_caps(key, dev)
            scr = str(dev.get("screen") or "").strip()
            if "voice" in caps and scr and scr != key:
                screen_refs.setdefault(scr, []).append(str(key))
        for scr, owners in screen_refs.items():
            if len(owners) == 1 and scr in raw_devices:
                sdev = raw_devices[scr] or {}
                scaps = self._safe_caps(scr, sdev)
                if "display" in scaps and "voice" not in scaps:
                    shadow_to_owner[scr] = owners[0]

        claimed_screens: set[str] = set()
        out: list[dict[str, Any]] = []
        for key, raw in raw_devices.items():
            key = str(key)
            if key in shadow_to_owner:
                continue
            dev = dict(raw or {})
            caps = self._safe_caps(key, dev)
            has_voice = "voice" in caps
            voice_id = str(dev.get("voice_id") or key).strip() if has_voice else ""
            raw_screen = str(dev.get("screen") or "").strip()
            paired_shadow = raw_screen if shadow_to_owner.get(raw_screen) == key else ""
            shadow_dev = dict(raw_devices.get(paired_shadow) or {}) if paired_shadow else {}
            has_display = ("display" in caps) or bool(raw_screen)
            screen_id = (raw_screen or (key if "display" in caps else "")) if has_display else ""
            disabled_screen = str(dev.get("disabled_screen") or "").strip() if not has_display else ""
            if screen_id:
                claimed_screens.add(screen_id)
            if disabled_screen:
                claimed_screens.add(disabled_screen)

            area_val = dev.get("area")
            if area_val in (None, ""):
                area_val = dev.get("room")
            if area_val in (None, ""):
                area_val = shadow_dev.get("area") or shadow_dev.get("room") or ""
            area = str(area_val or "")
            name = str(dev.get("name") or key)
            note = str(dev.get("note") or shadow_dev.get("note") or "")
            agent = str(dev.get("agent") or "")
            try:
                wake_sound = parse_wake_sound(dev.get("wake_sound")).public()
            except WakeSoundError:
                wake_sound = WakeSound().public()       # the loader reports the bad value on the next save
            try:
                wake_priority = parse_wake_priority(dev.get("wake_priority"))
            except ConfigError:
                wake_priority = 0                       # the loader reports the bad value on the next save

            sdoc, serr, sexist = self._screen_summary(screen_id) if has_display else (None, "", False)
            _, _, disabled_exists = self._screen_summary(disabled_screen) if disabled_screen else (None, "", False)
            board = (sdoc.get("board") if sdoc else "") or str(dev.get("board") or shadow_dev.get("board") or "")

            fws = dev.get("firmware") if isinstance(dev.get("firmware"), dict) else {}
            out.append({
                "id": key,
                "name": name,
                "area": area,
                "note": note,
                # updates from Homespeak (core/firmware_updates.py): off until turned on
                "firmware_settings": {"updates": fws.get("updates") is True},
                "voice": {
                    "enabled": has_voice,
                    "id": voice_id,
                    "agent": agent,
                    "effective_agent": (agent or default_agent) if has_voice else "",
                    "wake_sound": wake_sound,
                    "wake_priority": wake_priority,
                },
                "display": {
                    "enabled": has_display,
                    "screen_id": screen_id,
                    "disabled_screen": disabled_screen,
                    "has_saved_config": disabled_exists,
                    "has_config": sexist,
                    "active": bool(sdoc["enabled"]) if sdoc else False,
                    "board": board,
                    "protocol": sdoc["protocol"] if sdoc else "1.0",
                    "topic": sdoc["topic"] if sdoc else screen_id,
                    "pages_count": len(sdoc["pages"]) if sdoc else 0,
                    "doorbell": any(p["type"] == "doorbell" for p in sdoc["pages"]) if sdoc else False,
                    "error": serr,
                },
                "legacy_display_record": paired_shadow,
                "from_screen_only": False,
                "off": self._off_of(dev),
            })

        # Surface any standalone screens/*.yaml not yet listed in devices.yaml.
        for sname in self.screen_names():
            if sname in claimed_screens or sname in raw_devices:
                continue
            sdoc, serr, sexist = self._screen_summary(sname)
            out.append({
                "id": sname,
                "name": sname,
                "area": "",
                "note": "",
                "firmware_settings": {"updates": False},
                "voice": {
                    "enabled": False,
                    "id": "",
                    "agent": "",
                    "effective_agent": "",
                },
                "display": {
                    "enabled": True,
                    "screen_id": sname,
                    "disabled_screen": "",
                    "has_saved_config": False,
                    "has_config": sexist,
                    "active": bool(sdoc["enabled"]) if sdoc else False,
                    "board": (sdoc.get("board") if sdoc else "") or "",
                    "protocol": sdoc["protocol"] if sdoc else "1.0",
                    "topic": sdoc["topic"] if sdoc else sname,
                    "pages_count": len(sdoc["pages"]) if sdoc else 0,
                    "doorbell": any(p["type"] == "doorbell" for p in sdoc["pages"]) if sdoc else False,
                    "error": serr,
                },
                "legacy_display_record": "",
                "from_screen_only": True,
            })

        return out, shadow_to_owner

    def logical_devices(self) -> list[dict[str, Any]]:
        rows, _ = self._logical_rows()
        return rows

    def logical_device(self, device_id: str, *, allow_screen_alias: bool = False) -> dict[str, Any]:
        self._device_id(device_id)
        rows, shadow_to_owner = self._logical_rows()
        row = next((r for r in rows if r["id"] == device_id), None)
        if row is None and allow_screen_alias:
            owner_id = shadow_to_owner.get(device_id)
            if owner_id:
                row = next((r for r in rows if r["id"] == owner_id), None)
            if row is None:
                row = next(
                    (
                        r
                        for r in rows
                        if r["display"]["screen_id"] == device_id or r["display"]["disabled_screen"] == device_id
                    ),
                    None,
                )
        if row is None:
            raise StoreError(f"no device {device_id!r}")
        result = {**row, "voice": dict(row["voice"]), "display": dict(row["display"])}
        if result["display"]["enabled"]:
            sid = result["display"]["screen_id"]
            sdoc, serr, sexist = self._screen_summary(sid)
            if sdoc is not None:
                result["display"]["doc"] = sdoc
            elif not sexist:
                result["display"]["doc"] = default_screen_doc(
                    sid,
                    paired_voice=result["voice"]["id"] if result["voice"]["enabled"] else "",
                    board=result["display"].get("board") or "sunton-4.3",
                )
            else:
                result["display"]["doc"] = None
                result["display"]["error"] = serr
        else:
            result["display"]["doc"] = None
        return result

    def _build_device_changes(
        self,
        device_id: str,
        payload: dict[str, Any],
        *,
        creating: bool,
        allow_screens: bool = True,
    ) -> tuple[dict[str, str | None], str]:
        self._device_id(device_id)
        if not isinstance(payload, dict):
            raise StoreError("device payload must be a mapping")

        doc = self.devices_doc()
        raw_devs = dict(doc.get("devices") or {})
        rows, shadow_to_owner = self._logical_rows()
        existing = next((r for r in rows if r["id"] == device_id), None)

        if creating:
            if existing is not None or device_id in raw_devs:
                raise StoreError(f"there is already a device {device_id!r}")
            cur_raw: dict[str, Any] = {}
            legacy_shadow = ""
        else:
            if existing is None:
                raise StoreError(f"no device {device_id!r}")
            cur_raw = dict(raw_devs.get(device_id) or {})
            legacy_shadow = existing.get("legacy_display_record") or ""
            if legacy_shadow and legacy_shadow in raw_devs:
                # Preserve non-conflicting metadata (like board/note) from folded display record before removing it.
                for k, v in (raw_devs[legacy_shadow] or {}).items():
                    if k not in ("capabilities", "room", "area") and k not in cur_raw:
                        cur_raw[k] = v

        # Start from existing extra keys (e.g. sensors) so hand-edited fields are preserved.
        updated = dict(cur_raw)
        updated.pop("kind", None)
        updated.pop("area", None)

        # General fields
        if "name" in payload:
            disp_name = str(payload.get("name") or "").strip()
            if disp_name and disp_name != device_id:
                updated["name"] = disp_name
            else:
                updated.pop("name", None)
        if "area" in payload or "room" in payload:
            raw_area = payload.get("area") if "area" in payload else payload.get("room")
            area = str(raw_area or "").strip()
            updated["room"] = area
        elif creating:
            updated["room"] = ""
        elif "room" not in updated:
            updated["room"] = existing["area"] if existing else ""

        updated.pop("side", None)   # area is a device's only place: a leftover side is dropped on save
        if "off" in payload:
            try:
                off = parse_off(payload.get("off"), device_id)
            except ConfigError as e:
                raise StoreError(str(e)) from None
            if off:
                updated["off"] = list(off)
            else:
                updated.pop("off", None)
        if "note" in payload:
            note = str(payload.get("note") or "").strip()
            if note:
                updated["note"] = note
            else:
                updated.pop("note", None)

        # Voice section
        old_voice_enabled = bool(existing["voice"]["enabled"]) if existing else False
        old_voice_id = (existing["voice"]["id"] if existing else "") or ""
        voice_in = payload.get("voice")
        if voice_in is None:
            voice_enabled = old_voice_enabled
            voice_id = old_voice_id or device_id
            voice_agent = (existing["voice"]["agent"] if existing else "") or ""
            wake_in = None
            prio_in = None
        else:
            if not isinstance(voice_in, dict):
                raise StoreError("voice must be a mapping")
            voice_enabled = bool(voice_in.get("enabled"))
            voice_id = str(voice_in.get("id") or (old_voice_id if old_voice_enabled else device_id)).strip()
            if "agent" in voice_in:
                voice_agent = str(voice_in.get("agent") or "").strip()
            else:
                voice_agent = (existing["voice"]["agent"] if existing else "") or ""
            wake_in = voice_in.get("wake_sound") if "wake_sound" in voice_in else None
            prio_in = voice_in.get("wake_priority") if "wake_priority" in voice_in else None

        caps: list[str] = []
        if voice_enabled:
            self._device_id(voice_id, "voice id")
            # Ensure voice_id is unique across other logical devices.
            for other in rows:
                if other["id"] != device_id and other["voice"]["enabled"] and other["voice"]["id"] == voice_id:
                    raise StoreError(f"voice id {voice_id!r} is already used by device {other['id']!r}")
            caps.append("voice")
            if voice_id != device_id:
                updated["voice_id"] = voice_id
            else:
                updated.pop("voice_id", None)
            if voice_agent:
                updated["agent"] = self._name(voice_agent)
            else:
                updated.pop("agent", None)
            if wake_in is not None:
                try:
                    ws = wake_sound_yaml(parse_wake_sound(wake_in))
                except WakeSoundError as e:
                    raise StoreError(str(e)) from None
                if ws:
                    updated["wake_sound"] = ws
                else:
                    updated.pop("wake_sound", None)       # the defaults: nothing to write
            if prio_in is not None:
                try:
                    prio = parse_wake_priority(prio_in, "wake_priority")
                except ConfigError as e:
                    raise StoreError(str(e)) from None
                if prio:
                    updated["wake_priority"] = prio
                else:
                    updated.pop("wake_priority", None)    # the default: nothing to write
        else:
            updated.pop("voice_id", None)
            updated.pop("agent", None)

        # Display section
        old_display_enabled = bool(existing["display"]["enabled"]) if existing else False
        old_screen_id = (existing["display"]["screen_id"] if existing else "") or ""
        old_disabled_screen = (existing["display"]["disabled_screen"] if existing else "") or ""
        display_in = payload.get("display")
        changes: dict[str, str | None] = {}

        if display_in is None:
            display_enabled = old_display_enabled
            screen_id = old_screen_id
            screen_doc_in = None
        else:
            if not isinstance(display_in, dict):
                raise StoreError("display must be a mapping")
            display_enabled = bool(display_in.get("enabled"))
            screen_id = str(
                display_in.get("screen_id") or old_screen_id or old_disabled_screen or device_id
            ).strip()
            screen_doc_in = display_in.get("doc") if isinstance(display_in.get("doc"), dict) else None

        if display_enabled:
            self._device_id(screen_id, "screen id")
            # Ensure screen_id is not already owned by another logical device (a screens/*.yaml no device lists
            # belongs to nobody: any device may take it).
            for other in rows:
                if other["id"] == device_id or other["from_screen_only"]:
                    continue
                if other["display"]["enabled"] and other["display"]["screen_id"] == screen_id:
                    raise StoreError(f"screen {screen_id!r} is already attached to device {other['id']!r}")
                if other["display"]["disabled_screen"] == screen_id:
                    raise StoreError(f"screen {screen_id!r} belongs to device {other['id']!r}")
            caps.append("display")
            updated["screen"] = screen_id
            updated.pop("disabled_screen", None)

            if screen_doc_in is not None:
                if not allow_screens:
                    raise StoreError("this token cannot modify screen configs")
                sdoc = dict(screen_doc_in)
                if voice_enabled:
                    sdoc["paired_voice"] = voice_id
                elif sdoc.get("paired_voice") == old_voice_id:
                    sdoc["paired_voice"] = ""
                changes[f"screens/{screen_id}.yaml"] = self._screen_text(screen_id, sdoc)
                if sdoc.get("board"):
                    updated["board"] = str(sdoc["board"])
            else:
                existing_sdoc, _, sexist = self._screen_summary(screen_id)
                if not sexist:
                    if allow_screens:
                        board = str((display_in or {}).get("board") or updated.get("board") or "sunton-4.3")
                        starter = default_screen_doc(
                            screen_id,
                            paired_voice=voice_id if voice_enabled else "",
                            board=board,
                        )
                        changes[f"screens/{screen_id}.yaml"] = self._screen_text(screen_id, starter)
                        updated["board"] = board
                elif existing_sdoc is not None and allow_screens:
                    want_paired = voice_id if voice_enabled else (
                        "" if existing_sdoc.get("paired_voice") == old_voice_id else existing_sdoc.get("paired_voice", "")
                    )
                    if existing_sdoc.get("paired_voice", "") != want_paired:
                        existing_sdoc["paired_voice"] = want_paired
                        changes[f"screens/{screen_id}.yaml"] = self._screen_text(screen_id, existing_sdoc)
        else:
            updated.pop("screen", None)
            if old_display_enabled and old_screen_id:
                existing_sdoc, _, sexist = self._screen_summary(old_screen_id)
                if sexist:
                    updated["disabled_screen"] = old_screen_id
                    if existing_sdoc is not None and allow_screens:
                        existing_sdoc["enabled"] = False
                        if existing_sdoc.get("paired_voice") == old_voice_id:
                            existing_sdoc["paired_voice"] = ""
                        changes[f"screens/{old_screen_id}.yaml"] = self._screen_text(old_screen_id, existing_sdoc)

        updated["capabilities"] = caps
        fw = updated.get("firmware")
        was = ((existing["voice"]["id"] if existing["voice"]["enabled"] else ""),
               (existing["display"]["screen_id"] if existing["display"]["enabled"] else "")) if existing else ("", "")
        if isinstance(fw, dict) and fw.get("updates") is True and \
                was != ((voice_id if voice_enabled else ""), (screen_id if display_enabled else "")):
            # Updates were turned on for the hardware the device pointed at; another voice board or screen is not
            # opted in (D133): an opt-in never follows a device onto other hardware without anyone saying so. A person
            # on the page or a whole-API token (PUT /api/firmware/settings) turns them on again, named on that save.
            updated["firmware"] = {**fw, "updates": False}

        # Assemble devices.yaml preserving order and folding any legacy shadow display record.
        new_devs: dict[str, Any] = {}
        placed = False
        for k, v in raw_devs.items():
            if legacy_shadow and k == legacy_shadow and k != device_id:
                continue
            if k == device_id:
                new_devs[device_id] = updated
                placed = True
            else:
                new_devs[k] = v
        if not placed:
            new_devs[device_id] = updated

        ordered_doc: dict[str, Any] = {"default_agent": doc.get("default_agent") or "default"}
        for k, v in doc.items():
            if k not in ("default_agent", "devices"):
                ordered_doc[k] = v
        ordered_doc["devices"] = new_devs
        changes[str(DEVICES_FILE)] = _dump_devices(ordered_doc)

        label = updated.get("name") or device_id
        what = f"{'new' if creating else 'saved'} device {label}"
        return changes, what

    def create_device(self, payload: dict[str, Any], who: str, dry_run: bool = False) -> tuple[str, dict[str, Any]]:
        if not isinstance(payload, dict):
            raise StoreError("device payload must be a mapping")
        raw_id = str(payload.get("id") or "").strip()
        if not raw_id:
            raw_id = slugify_device_id(str(payload.get("name") or ""))
        device_id = self._device_id(raw_id)
        changes, what = self._build_device_changes(device_id, payload, creating=True, allow_screens=True)
        if dry_run:
            self.check(changes)
            return device_id, {"id": None, "what": f"dry run {what}", "unchanged": True, "dry_run": True}
        return device_id, self.commit(changes, who, what)

    def save_device(
        self,
        device_id: str,
        payload: dict[str, Any],
        who: str,
        dry_run: bool = False,
        allow_screens: bool = True,
    ) -> dict[str, Any]:
        changes, what = self._build_device_changes(
            device_id, payload, creating=False, allow_screens=allow_screens
        )
        if dry_run:
            self.check(changes)
            return {"id": None, "what": f"dry run {what}", "unchanged": True, "dry_run": True}
        return self.commit(changes, who, what)

    def delete_device(self, device_id: str, who: str, keep_screen: bool = False) -> dict[str, Any]:
        self._device_id(device_id)
        rows, _ = self._logical_rows()
        target = next((r for r in rows if r["id"] == device_id), None)
        if target is None:
            raise StoreError(f"no device {device_id!r}")

        doc = self.devices_doc()
        raw_devs = dict(doc.get("devices") or {})
        legacy_shadow = target.get("legacy_display_record") or ""
        changes: dict[str, str | None] = {}

        if device_id in raw_devs or (legacy_shadow and legacy_shadow in raw_devs):
            new_devs = {k: v for k, v in raw_devs.items() if k != device_id and k != legacy_shadow}
            ordered_doc: dict[str, Any] = {"default_agent": doc.get("default_agent") or "default"}
            for k, v in doc.items():
                if k not in ("default_agent", "devices"):
                    ordered_doc[k] = v
            ordered_doc["devices"] = new_devs
            changes[str(DEVICES_FILE)] = _dump_devices(ordered_doc)

        if not keep_screen:
            other_screens = {
                s
                for r in rows
                if r["id"] != device_id
                for s in (r["display"]["screen_id"], r["display"]["disabled_screen"])
                if s
            }
            for sid in (target["display"]["screen_id"], target["display"]["disabled_screen"]):
                if sid and sid not in other_screens and self._read(f"screens/{sid}.yaml") is not None:
                    changes[f"screens/{sid}.yaml"] = None

        return self.commit(changes, who, f"deleted device {target['name']}")

    def set_device_agent(self, device: str, agent: str | None, who: str) -> dict[str, Any]:
        d = self.devices_doc()
        devs = d.get("devices") or {}
        target_key = device if device in devs else next(
            (k for k, v in devs.items() if isinstance(v, dict) and v.get("voice_id") == device),
            None,
        )
        if target_key is None:
            raise StoreError(f"no device {device!r}")
        dev = dict(devs[target_key] or {})
        try:
            voice = "voice" in device_capabilities(target_key, dev)
        except ConfigError as e:
            raise StoreError(str(e)) from None
        if not voice:
            raise StoreError(f"{device} has no voice")
        if agent:
            dev["agent"] = self._name(agent)
        else:
            dev.pop("agent", None)
        d["devices"] = {**devs, target_key: dev}
        return self.commit({str(DEVICES_FILE): _dump_devices(d)}, who, f"{device} uses {agent or 'the default agent'}")

    def set_device_firmware(self, device: str, who: str, *, updates: bool | None = None) -> dict[str, Any]:
        """devices.yaml `<device>: firmware: {updates}` (firmware updates from the Devices page)."""
        d = self.devices_doc()
        devs = d.get("devices") or {}
        changes: dict[str, str | None] = {}
        if device not in devs:
            # A screen set up only in screens/<name>.yaml: give it its devices.yaml entry first, as saving it on the
            # page would.
            if not any(r["id"] == device and r["from_screen_only"] for r in self.logical_devices()):
                raise StoreError(f"no device {device!r}")
            changes, _ = self._build_device_changes(device, {}, creating=False)
            d = yaml.safe_load(changes[str(DEVICES_FILE)] or "") or {}
            devs = d.get("devices") or {}
        dev = dict(devs[device] or {})
        fw = dict(dev.get("firmware") or {}) if isinstance(dev.get("firmware"), dict) else {}
        what = []
        if updates is not None:
            fw["updates"] = bool(updates)
            what.append(f"updates {'on' if updates else 'off'}")
        dev["firmware"] = fw
        d["devices"] = {**devs, device: dev}
        changes[str(DEVICES_FILE)] = _dump_devices(d)
        return self.commit(changes, who, f"{device} firmware: {', '.join(what) or 'no change'}")

    def set_default_agent(self, agent: str, who: str) -> dict[str, Any]:
        self._name(agent)
        d = self.devices_doc()
        d = {"default_agent": agent, **{k: v for k, v in d.items() if k != "default_agent"}}
        return self.commit({str(DEVICES_FILE): _dump_devices(d)}, who, f"default agent {agent}")

    # ------------------------------------------------------------------ screens
    def _screen_text(self, name: str, doc: dict[str, Any]) -> str:
        from ..screens.model import ScreenError, dump_screen, validate
        try:
            checked = validate(name, doc, strict=True)
        except ScreenError as e:
            raise StoreError(str(e)) from None
        return dump_screen(checked)

    def screen_names(self) -> list[str]:
        folder = self.root / "screens"
        if not folder.is_dir():
            return []
        return sorted(p.stem for p in folder.glob("*.yaml"))

    def screen(self, name: str) -> dict[str, Any]:
        from ..screens.model import NAME as SCREEN_NAME
        from ..screens.model import ScreenError, load_text
        if not SCREEN_NAME.match(name or ""):
            raise StoreError("screen name must be lowercase letters, digits, - and _")
        text = self._read(f"screens/{name}.yaml")
        if text is None:
            raise StoreError(f"no screen {name!r}")
        try:
            return load_text(name, text)
        except ScreenError as e:
            raise StoreError(str(e)) from None

    def validate_screen(self, name: str, doc: dict[str, Any]) -> None:
        """What a screen save checks, without writing and without a history entry."""
        text = self._screen_text(name, doc)
        self.check({f"screens/{name}.yaml": text})

    def save_screen(self, name: str, doc: dict[str, Any], who: str, what: str | None = None) -> dict[str, Any]:
        text = self._screen_text(name, doc)
        new = self._read(f"screens/{name}.yaml") is None
        return self.commit({f"screens/{name}.yaml": text}, who, what or f"{'new' if new else 'saved'} screen {name}")

    def save_screen_pages(self, name: str, pages: list[Any], who: str, dry_run: bool = False) -> dict[str, Any]:
        doc = self.screen(name)
        doc["pages"] = pages
        if dry_run:
            self.validate_screen(name, doc)
            return {"id": None, "what": f"dry run pages of {name}", "unchanged": True, "dry_run": True}
        return self.save_screen(name, doc, who, f"saved pages of {name}")

    def save_screen_settings(self, name: str, settings: dict[str, Any], who: str,
                             dry_run: bool = False) -> dict[str, Any]:
        allowed = {"enabled", "topic", "locale", "time_zone", "time_format", "date_format", "sleep_timeout",
                   "sleep_brightness", "screen_brightness", "background", "default_page", "board", "host",
                   "paired_voice", "protocol", "screensaver", "density", "home_layout", "ha_legacy_panel",
                   "alert_quiet", "greeting"}
        unknown = sorted(set(settings) - allowed)
        if unknown:
            raise StoreError(f"unknown setting {unknown[0]}")
        doc = self.screen(name)
        doc.update(settings)
        if dry_run:
            self.validate_screen(name, doc)
            return {"id": None, "what": f"dry run settings of {name}", "unchanged": True, "dry_run": True}
        return self.save_screen(name, doc, who, f"saved settings of {name}")

    # ------------------------------------------------------------------ photos (photos.yaml; the key is a secret)
    def photos(self) -> dict[str, Any]:
        from ..photos import config as pconfig
        from ..photos.base import PhotoError
        try:
            return pconfig.load(self.root)
        except PhotoError as e:
            raise StoreError(str(e)) from None

    def save_photos(self, doc: dict[str, Any], who: str) -> dict[str, Any]:
        from ..photos import config as pconfig
        from ..photos.base import PhotoError
        try:
            text = pconfig.dump(doc)
        except PhotoError as e:
            raise StoreError(str(e)) from None
        return self.commit({pconfig.FILE: text}, who, "saved the photo settings")

    def undo(self, hid: str, who: str, what: str) -> dict[str, Any]:
        """Put back the files as they were before that save (a new save itself). For rolling back a save whose
        follow-up failed, such as a pairing the voice engine could no longer approve."""
        if not re.fullmatch(r"[0-9T]{15,40}", hid or ""):
            raise StoreError("no such version")
        p = self.root / HISTORY / f"{hid}.json"
        if not p.exists():
            raise StoreError("no such version")
        return self.commit(dict(json.loads(p.read_text())["before"]), who, what)

    def restore(self, hid: str, who: str, only_prefix: str | None = None,
               deny_prefix: str | None = None, people: bool = True, signed_in: bool = True) -> dict[str, Any]:
        """Put back the files as that save left them (itself a new save, so it can be undone the same way).

        `only_prefix` limits a screens token to `screens/`. `deny_prefix` stops an agents token restoring those.
        `people` is false for a scoped token (people.yaml, D137); `signed_in` is false for any API token: the photo
        server and a device's firmware settings are not put back by a token (D75, D98, D133; a whole-API token sets
        a device's updates through PUT /api/firmware/settings instead).
        """
        if not re.fullmatch(r"[0-9T]{15,40}", hid or ""):
            raise StoreError("no such version")
        p = self.root / HISTORY / f"{hid}.json"
        if not p.exists():
            raise StoreError("no such version")
        e = json.loads(p.read_text())
        after = dict(e["after"])
        if only_prefix:
            blocked = [path for path in after if not str(path).startswith(only_prefix)]
            if blocked:
                raise StoreError(f"this token can only restore files under {only_prefix}")
        if deny_prefix:
            blocked = [path for path in after if str(path).startswith(deny_prefix)]
            if blocked:
                raise StoreError(f"this token cannot restore files under {deny_prefix}")
        if not people and str(PEOPLE_FILE) in after:
            raise StoreError("people are changed on the web page only, signed in")
        if not signed_in and "photos.yaml" in after:
            raise StoreError("the photo server is changed on the web page only, signed in")
        if not signed_in and str(DEVICES_FILE) in after and \
                _firmware_blocks(after[str(DEVICES_FILE)]) != _firmware_blocks(self._read(DEVICES_FILE)):
            # Updates on or off are set one device at a time, by a person or a whole-API token through
            # PUT /api/firmware/settings (D98, D133): an older devices.yaml put back by a token must not turn a
            # device's updates on (or carry an opt-in onto other hardware) as a side effect of a restore.
            raise StoreError("a token's restore can't change a device's firmware settings: turn its updates on or off "
                             "on the Devices page or with PUT /api/firmware/settings")
        return self.commit(after, who, f"restore {e['when']} ({e['what']})")
