# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""An event as it comes in on `POST /api/events`, checked and normalised. Title and text are untrusted text from
outside: kept as they are (trimmed and cut to length), shown on screens, never handed to a model with tools."""
from __future__ import annotations

import math
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

KINDS = ("alert",)
SEVERITIES = ("info", "normal", "urgent")
TITLE_MAX = 120          # the screen shows about 60; a longer one is cut with "..."
TEXT_MAX = 600
LABEL_MAX = 48
DEFAULT_EXPIRES_S = 4 * 3600
SHOWS = ("card", "banner")
BANNER_S = (5, 60)       # a banner's time on the screen, seconds
DEFAULT_BANNER_S = 15
MAX_EXPIRES_S = 7 * 24 * 3600
_ICON = re.compile(r"mdi:[a-z0-9-]{1,48}")
_WORD = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class EventError(ValueError):
    """The payload isn't an event: the message says what is wrong, for the caller (HTTP 422)."""


@dataclass
class Event:
    id: str
    kind: str
    severity: str
    title: str
    text: str
    icon: str
    category: str
    source: str            # the line Homespeak builds: "National Weather Service, via Home Assistant"
    created_at: float
    expires_at: float
    ack: str               # "required" | "optional"
    to: list[str] = field(default_factory=list)   # device IDs (from the hardware) or areas; empty: every screen
    dedupe: str = ""
    acked_by: str = ""     # who acknowledged it (a screen's device ID, or a voice device)
    closed: str = ""       # why it went: acked, expired, deleted, replaced
    show: str = "card"     # "banner": a strip over the page for show_s, no Got it, gone after (#185)
    show_s: int = 0        # a banner's seconds on the screen (it expires then)

    def notice(self) -> dict[str, Any]:
        """The screen link's `notice` fields (docs/protocol.md, protocol 1.5)."""
        out = {"id": self.id, "kind": self.kind, "severity": self.severity, "title": self.title, "text": self.text,
               "icon": self.icon, "category": self.category, "source": self.source, "expires_at": self.expires_at,
               "ack": self.ack}
        if self.show == "banner":
            # Protocol 1.12: a screen that knows banners draws a strip for show_s; an older one shows the info chip,
            # which goes with the banner's expiry.
            out["show"] = "banner"
            out["show_s"] = self.show_s
        return out

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _text(v: Any, name: str, limit: int, required: bool = False) -> str:
    if v is None:
        v = ""
    if not isinstance(v, str):
        raise EventError(f"{name} must be text")
    s = _CONTROL.sub(" ", v).strip()
    if required and not s:
        raise EventError(f"{name} is required")
    return s if len(s) <= limit else s[:limit - 3].rstrip() + "..."


def _expiry(body: dict[str, Any], now: float) -> float:
    if body.get("expires_at") is not None and body.get("expires_s") is not None:
        raise EventError("give expires_at or expires_s, not both")
    at = body.get("expires_at")
    if at is not None:
        if isinstance(at, bool):
            raise EventError("expires_at must be an ISO 8601 time or epoch seconds")
        if isinstance(at, (int, float)):
            try:
                when = float(at)
            except OverflowError:       # an integer too large for a float
                raise EventError("expires_at must be a time") from None
        elif isinstance(at, str):
            try:
                d = datetime.fromisoformat(at.strip().replace("Z", "+00:00"))
            except ValueError:
                raise EventError("expires_at must be an ISO 8601 time with its offset, or epoch seconds") from None
            if d.tzinfo is None:
                raise EventError("expires_at needs its UTC offset (2026-12-21T04:00:00-08:00)")
            when = d.timestamp()
        else:
            raise EventError("expires_at must be an ISO 8601 time or epoch seconds")
        if not math.isfinite(when):
            raise EventError("expires_at must be a time")
        if when <= now:
            raise EventError("expires_at is in the past")
        return min(when, now + MAX_EXPIRES_S)
    s = body.get("expires_s")
    if s is None:
        return now + DEFAULT_EXPIRES_S
    if isinstance(s, bool) or not isinstance(s, (int, float)) or not 1 <= s <= MAX_EXPIRES_S:   # NaN fails this too
        raise EventError(f"expires_s must be 1 to {MAX_EXPIRES_S} seconds")
    return now + float(s)


def _targets(v: Any) -> list[str]:
    """`to`: {"screens": "all" | [ids or areas]}, or the list itself. Empty means every screen."""
    if v is None:
        return []
    if isinstance(v, dict):
        unknown = set(v) - {"screens"}
        if unknown:
            raise EventError(f"to: unknown {', '.join(sorted(unknown))} (only screens for now)")
        v = v.get("screens")
    if v is None or v == "all":
        return []
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or not v or len(v) > 50 or not all(isinstance(x, str) and 0 < len(x.strip()) <= 64 for x in v):
        raise EventError('to.screens must be "all" or a list of device IDs or areas')
    return list(dict.fromkeys(x.strip() for x in v))


def to_acknowledge(alerts: list["Event"]) -> list["Event"]:
    """What "got it" acknowledges among the alerts up on a screen (newest first): the one the takeover shows, so
    urgent before normal, newest of those first. Info alerts are only chips and are never acknowledged by voice."""
    up = [e for e in alerts if e.severity != "info"]
    return sorted(up, key=lambda e: e.severity != "urgent")[:1]


def source_line(label: str, via: str) -> str:
    """"National Weather Service, via Home Assistant": the payload's label first, then the caller Homespeak knows
    (the API token's name), which a payload can't change."""
    who = via.strip()
    if who.startswith("api:"):
        who = who[4:].replace("-", " ").replace("_", " ").strip().title()
    parts = [label] if label else []
    if who:
        parts.append(f"via {who}")
    return ", ".join(parts)


def parse_event(body: Any, via: str, now: float) -> Event:
    """Check a `POST /api/events` body. `via` is who sent it (`api:<token name>`, or a signed-in person)."""
    if not isinstance(body, dict):
        raise EventError("the body must be a JSON object")
    kind = body.get("kind", "alert")
    if kind not in KINDS:
        raise EventError(f"kind must be one of {', '.join(KINDS)}")
    severity = body.get("severity", "normal")
    if severity not in SEVERITIES:
        raise EventError(f"severity must be one of {', '.join(SEVERITIES)}")
    icon = body.get("icon") or ""
    if icon and (not isinstance(icon, str) or not _ICON.fullmatch(icon)):
        raise EventError("icon must be an MDI name such as mdi:weather-windy")
    category = body.get("category") or ""
    if category and (not isinstance(category, str) or not _WORD.fullmatch(category.lower())):
        raise EventError("category is one word (letters, digits, - and _)")
    show = body.get("show") or "card"
    if show not in SHOWS:
        raise EventError(f"show must be one of {', '.join(SHOWS)}")
    show_s = 0
    if show == "banner":
        if severity == "urgent":
            raise EventError("an urgent alert can't be a banner: it stays until Got it")
        if body.get("ack") == "required":
            raise EventError("a banner has no Got it: ack can't be required")
        if body.get("expires_at") is not None or body.get("expires_s") is not None:
            raise EventError("a banner goes after show_s: give show_s, not expires_at or expires_s")
        v = body.get("show_s", DEFAULT_BANNER_S)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not BANNER_S[0] <= v <= BANNER_S[1]:
            raise EventError(f"show_s must be {BANNER_S[0]} to {BANNER_S[1]} seconds")
        show_s = int(v)
        if "severity" not in body:
            severity = "info"
    elif body.get("show_s") is not None:
        raise EventError("show_s is for show: banner")
    ack = body.get("ack") or ("required" if severity == "urgent" else "optional")
    if ack not in ("required", "optional"):
        raise EventError("ack must be required or optional")
    dedupe = body.get("dedupe") or ""
    if dedupe and (not isinstance(dedupe, str) or len(dedupe) > 64):
        raise EventError("dedupe must be text of at most 64 characters")
    label = _text(body.get("source_label"), "source_label", LABEL_MAX)
    return Event(id=uuid.uuid4().hex[:16], kind=kind, severity=severity,
                 title=_text(body.get("title"), "title", TITLE_MAX, required=True),
                 text=_text(body.get("text"), "text", TEXT_MAX), icon=icon, category=category.lower(),
                  source=source_line(label, via), created_at=now,
                 expires_at=now + show_s if show == "banner" else _expiry(body, now), ack=ack,
                 to=_targets(body.get("to")), dedupe=dedupe, show=show, show_s=show_s)
