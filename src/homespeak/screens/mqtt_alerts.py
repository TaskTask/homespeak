# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Alerts from Home Assistant by MQTT (#189, D130, D141): HA publishes on `homespeak/alert` with `mqtt.publish`,
with no API token and no rest_command.

The payload is a JSON object with the fields of a `POST /api/events` alert. With no `show` it is a banner (`title`,
`text`, `icon`, `category`, `source_label`, `dedupe`, `show_s`, `to`, `severity` info or normal; D130's form, which
Home Assistant's BirdNET and Orca Watch automations publish). `"show": "card"` makes it a text alert (D141, #92):
`severity` info, normal or urgent, `expires_at` or `expires_s`, `ack`, as on the API, so an urgent one stays until
Got it. This module only checks the shape and the size; the voice engine's `parse_event` checks every field, exactly
as for the API, so dedupe, expiry and the strip's time behave the same. `homespeak/alert/clear` takes one down by its
`dedupe` key (`{"dedupe": "..."}`, or the key alone), as `DELETE /api/events?dedupe=` does.

Who may publish: the broker's ACL gives `homespeak/#` to Homespeak's own login and `#` to Home Assistant's, and no
other client. The source line says "via Home Assistant (MQTT)". Retained messages are ignored, so a banner never
comes back on a reconnect. A message with no `to` goes where `MQTT_ALERT_TO` says (device IDs or areas, comma
separated, or `all`), or is ignored: it never goes to every screen by default, because a bedroom screen shouldn't light
up for a bird. At most RATE_MAX messages a minute are taken. Bad ones are dropped with a log line and never answered.

Every screen (D135), for a banner: `"to": {"screens": "all"}` (or `"to": "all"`, or `MQTT_ALERT_TO=all`) is asked for by name, never
assumed. It reaches only the screens that can show it now: enabled in their screen file, not a quiet screen
(`quiet: always`) at night, out of their alert quiet hours (`alert_quiet`, which hold for a banner that names the
screen too), linked now, and drawing banners (firmware build 38 or later, or a hello that says protocol 1.12 or
`caps.banner`). The rest are skipped and counted in one log line. A screen whose room is dark gets it and draws
nothing (the firmware's rule: a banner never lights a dark room). A text alert to "all" means what it means on the
API (every screen, kept for one offline until it links, D141): it must not be missed. A screen's alert quiet hours
apply as they do to the API's (a normal one is only a chip there); a `quiet: always` nightstand at night is not
skipped for a text alert, as from the API.
"""
from __future__ import annotations

import json
import os
from collections import deque
from typing import Any

TOPIC = "homespeak/alert"
CLEAR_TOPIC = "homespeak/alert/clear"
VIA = "Home Assistant (MQTT)"
MAX_BYTES = 4096
RATE_MAX = 30          # messages a minute
ALL = "all"
BANNER_FIELDS = {"title", "text", "icon", "category", "source_label", "dedupe", "show_s", "to", "severity", "show",
                 "kind"}
CARD_FIELDS = (BANNER_FIELDS - {"show_s"}) | {"expires_at", "expires_s", "ack"}
DEDUPE_MAX = 64


class Refused(ValueError):
    """Why a message is dropped (for the log line)."""


def _no_constant(name: str) -> Any:
    """NaN and Infinity aren't JSON (Python's json takes them): an expiry of NaN would never come."""
    raise ValueError(f"{name} isn't JSON")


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
        body = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Refused("not JSON") from None
    if not isinstance(body, dict):
        raise Refused("not a JSON object")
    show = body.get("show")
    if show in (None, ""):
        show = "banner"                     # no show: a banner, D130's form
    if show not in ("banner", "card"):
        raise Refused("show must be banner or card")
    unknown = sorted(set(body) - (CARD_FIELDS if show == "card" else BANNER_FIELDS))
    if unknown:
        raise Refused(f"unknown field {', '.join(unknown)}" + (" (a banner's fields; for a text alert add "
                                                               '"show": "card")' if show == "banner" else ""))
    if body.get("kind", "alert") != "alert":
        raise Refused("kind must be alert")
    out = dict(body)
    out["kind"] = "alert"
    out["show"] = show
    # Home Assistant templates often leave empty strings: treat them as not given.
    for k in ("dedupe", "icon", "category", "source_label", "text", "expires_at", "expires_s", "ack"):
        if out.get(k) == "":
            out.pop(k)
    for k, digits in (("show_s", 3), ("expires_s", 6)):
        v = out.get(k)
        if isinstance(v, str) and v.strip().isascii() and v.strip().isdecimal() and len(v.strip()) <= digits:
            out[k] = int(v.strip())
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
    """A parsed banner for every screen that can show it now (`"to": {"screens": "all"}`, D135). A text alert to all
    is left as it is: the voice engine takes "all" as every screen, as from the API (D141)."""
    to = body.get("to")
    return body.get("show") == "banner" and isinstance(to, dict) and to.get("screens") == ALL


def parse_clear(payload: bytes | bytearray | str, retain: bool = False) -> str:
    """The `dedupe` key a message on `homespeak/alert/clear` takes down: `{"dedupe": "..."}` or the key alone."""
    if retain:
        raise Refused("a retained message (publish with retain: false)")
    raw = payload.encode() if isinstance(payload, str) else bytes(payload)
    if len(raw) > 512:
        raise Refused("over 512 bytes")
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise Refused("not UTF-8") from None
    key: Any = text
    if text.startswith(("{", '"')):
        try:
            body = json.loads(text, parse_constant=_no_constant)
        except (ValueError, RecursionError):
            raise Refused("not JSON") from None
        if isinstance(body, dict):
            unknown = sorted(set(body) - {"dedupe"})
            if unknown:
                raise Refused(f"unknown field {', '.join(unknown)}")
            key = body.get("dedupe")
        else:
            key = body
    if not isinstance(key, str) or not key.strip():
        raise Refused("no dedupe key")
    key = key.strip()
    if len(key) > DEDUPE_MAX:
        raise Refused(f"dedupe over {DEDUPE_MAX} characters")
    return key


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
