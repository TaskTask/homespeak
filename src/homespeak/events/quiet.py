# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A screen's alert quiet hours (D135): `alert_quiet: {start: "20:00", end: "07:00"}` in its screen file, in the
house's time zone (voice.yaml `timezone`). While they last no banner is shown on that screen, whether it was sent to
every screen or names this one. The range may cross midnight; equal ends are all day (the screen never shows
banners). None (the default): no quiet hours.

The screen file is core's to write; the voice engine reads this one key from it at delivery (`window_for`), again
only when the file changes, since a screen save reloads the screen engine and not the voice engine."""
from __future__ import annotations

import datetime as dt
import logging
import re
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

log = logging.getLogger(__name__)

_CLOCK = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")


class QuietError(ValueError):
    pass


def parse(v: Any) -> dict[str, str] | None:
    """`alert_quiet` as written: None, or {start, end} as HH:MM (24 h). Raises QuietError with what is wrong."""
    if v is None or v == {}:
        return None
    if not isinstance(v, dict) or set(v) != {"start", "end"}:
        raise QuietError("alert_quiet needs start and end (HH:MM), or nothing")
    out = {}
    for k in ("start", "end"):
        s = v[k]
        if isinstance(s, int) and not isinstance(s, bool) and 0 <= s < 1440:
            # YAML reads an unquoted 20:00 as sexagesimal minutes (1200): take it back as the clock it was
            s = f"{s // 60:02d}:{s % 60:02d}"
        if not isinstance(s, str) or not _CLOCK.fullmatch(s.strip()):
            raise QuietError(f"alert_quiet.{k} must be a time such as 20:00")
        out[k] = s.strip()
    return out


def _mins(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def quiet_now(window: dict[str, str] | None, now: float, tz: str) -> bool:
    """Is `now` (epoch s) inside the quiet hours, in the house's time zone? Equal ends: all day."""
    if not window:
        return False
    start, end = _mins(window["start"]), _mins(window["end"])
    if start == end:
        return True
    t = dt.datetime.fromtimestamp(now, ZoneInfo(tz or "UTC"))
    m = t.hour * 60 + t.minute
    return start <= m < end if start < end else (m >= start or m < end)


_cache: dict[str, tuple[tuple[int, int], dict[str, str] | None]] = {}


def window_for(root: Path, name: str) -> dict[str, str] | None:
    """The quiet hours in `screens/<name>.yaml` under the config directory `root`; None without a file or the key.
    A file that can't be read or a bad value is no quiet hours (the save refuses a bad value; this logs it)."""
    if not name or "/" in name or name.startswith("."):
        return None
    path = Path(root) / "screens" / f"{name}.yaml"
    try:
        st = path.stat()
    except OSError:
        _cache.pop(str(path), None)
        return None
    key = (st.st_mtime_ns, st.st_size)
    hit = _cache.get(str(path))
    if hit is not None and hit[0] == key:
        return hit[1]
    try:
        doc = yaml.safe_load(path.read_text()) or {}
        window = parse(doc.get("alert_quiet")) if isinstance(doc, dict) else None
    except (OSError, yaml.YAMLError, QuietError) as e:
        log.warning("alert quiet hours of %s unreadable (%s): none", name, e)
        window = None
    _cache[str(path)] = (key, window)
    return window


def words(window: dict[str, str] | None) -> str:
    """For the log and the page: "20:00 to 07:00", "all day", or ""."""
    if not window:
        return ""
    return "all day" if window["start"] == window["end"] else f"{window['start']} to {window['end']}"
