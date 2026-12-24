# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Banner alerts from Home Assistant by MQTT (#189, D130): HA publishes on `homespeak/alert` with
`mqtt.publish`, with no API token and no rest_command.

The payload is a JSON object with the fields of a `POST /api/events` banner (`title`, `text`, `icon`, `category`,
`source_label`, `dedupe`, `show_s`, `to: {screens: [...]}`, `severity` info or normal). It is always a banner
(`show: banner`). This module only checks the shape and the size; the voice engine's `parse_event` checks every field,
exactly as for the API, so dedupe and the strip's time behave the same.

Who may publish: the broker's ACL gives `homespeak/#` to Homespeak's own login and `#` to Home Assistant's, and no
other client. The source line says "via Home Assistant (MQTT)". Retained messages are ignored, so a banner never
comes back on a reconnect. A message with no `to` goes where `MQTT_ALERT_TO` says (device IDs or areas, comma
separated, or `all`), or is ignored: it never goes to every screen by default, because a bedroom screen shouldn't light
up for a bird. At most RATE_MAX messages a minute are taken. Bad ones are dropped with a log line and never answered.

Every screen (D135): `"to": {"screens": "all"}` (or `"to": "all"`, or `MQTT_ALERT_TO=all`) is asked for by name, never
assumed. It reaches only the screens that can show it now: enabled in their screen file, not a quiet screen
(`quiet: always`) at night, out of their alert quiet hours (`alert_quiet`, which hold for a banner that names the
screen too), linked now, and drawing banners (firmware build 38 or later, or a hello that says protocol 1.12 or
`caps.banner`). The rest are skipped and counted in one log line. A screen whose room is dark gets it and draws
nothing (the firmware's rule: a banner never lights a dark room).
"""
from __future__ import annotations

import json
import os
from collections import deque
from typing import Any

TOPIC = "homespeak/alert"
VIA = "Home Assistant (MQTT)"
MAX_BYTES = 4096
RATE_MAX = 30          # messages a minute
ALL = "all"
FIELDS = {"title", "text", "icon", "category", "source_label", "dedupe", "show_s", "to", "severity", "show", "kind"}


class Refused(ValueError):
    """Why a message is dropped (for the log line)."""


def default_targets() -> list[str]:
    """`MQTT_ALERT_TO`: where a message with no `to` goes (device IDs or areas, comma separated); empty: nowhere."""
    return [t.strip() for t in (os.environ.get("MQTT_ALERT_TO") or "").split(",") if t.strip()]


def parse(payload: bytes | bytearray | str, retain: bool = False, default_to: list[str] | None = None) -> dict[str, Any]:
    """The event body for the voice engine (`POST /events`), or Refused with the reason."""
    if retain:
        raise Refused("a retained message (publish with retain: false)")
    raw = payload.encode() if isinstance(payload, str) else bytes(payload)
    if len(raw) > MAX_BYTES:
        raise Refused(f"over {MAX_BYTES} bytes")
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Refused("not JSON") from None
    if not isinstance(body, dict):
        raise Refused("not a JSON object")
    unknown = sorted(set(body) - FIELDS)
    if unknown:
        raise Refused(f"unknown field {', '.join(unknown)}")
    if body.get("show", "banner") != "banner":
        raise Refused("only banners come by MQTT (show: banner)")
    if body.get("kind", "alert") != "alert":
        raise Refused("kind must be alert")
    out = dict(body)
    out["kind"] = "alert"
    out["show"] = "banner"
    # Home Assistant templates often leave empty strings: treat them as not given.
    for k in ("dedupe", "icon", "category", "source_label", "text"):
        if out.get(k) == "":
            out.pop(k)
    v = out.get("show_s")
    if isinstance(v, str) and v.strip().isascii() and v.strip().isdecimal() and len(v.strip()) <= 3:
        out["show_s"] = int(v.strip())
    # `to` as the API takes it ({"screens": [...]}, a list or one name). "all" is every screen that can show it now
    # (is_all; the caller picks them); none at all (None, "", [], {} or {"screens": null}) means MQTT_ALERT_TO, or
    # nowhere: never every screen by default.
    to = out.get("to")
    screens = to.get("screens") if isinstance(to, dict) else to
    if isinstance(screens, str) and screens.strip().lower() == ALL:
        out["to"] = {"screens": ALL}
    elif screens in (None, "", [], {}):
        dflt = default_targets() if default_to is None else default_to
        if not dflt:
            raise Refused("no to.screens (and MQTT_ALERT_TO isn't set): never every screen by default")
        out["to"] = {"screens": ALL} if [d.lower() for d in dflt] == [ALL] else {"screens": dflt}
    return out


def is_all(body: dict[str, Any]) -> bool:
    """A parsed message for every screen that can show it (`"to": {"screens": "all"}`)."""
    to = body.get("to")
    return isinstance(to, dict) and to.get("screens") == ALL


def summary(delivered: list[str], skipped: dict[str, list[str]]) -> str:
    """The log line's counts: "delivered to 2 (office, pi-60fbc6); skipped 3 (offline: kitchen; quiet hours: ...)"."""
    out = f"delivered to {len(delivered)}" + (f" ({', '.join(delivered)})" if delivered else "")
    n = sum(len(v) for v in skipped.values())
    if n:
        out += f"; skipped {n} (" + "; ".join(f"{why}: {', '.join(names)}" for why, names in skipped.items() if names) + ")"
    else:
        out += "; skipped 0"
    return out


class RateLimit:
    """At most `limit` in any `window` seconds."""

    def __init__(self, limit: int = RATE_MAX, window: float = 60.0) -> None:
        self.limit, self.window = limit, window
        self._at: deque[float] = deque()

    def allow(self, now: float) -> bool:
        while self._at and now - self._at[0] >= self.window:
            self._at.popleft()
        if len(self._at) >= self.limit:
            return False
        self._at.append(now)
        return True
