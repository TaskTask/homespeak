# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""What each turn cost, who it is charged to, and the Reports pages' sums (#141).

A turn's paid calls are its model calls (OpenRouter reports what each one cost, `usage.cost`, in US dollars; a web
search's own call too, kept in `usage.calls`), its
speech to text (ElevenLabs Scribe: by the hour of audio, plus the keyterm premium on all of it while a keyterm list
is set, D97) and its text to speech (ElevenLabs or Fish Audio: by the character). The model's cost is what
OpenRouter charged; speech is priced here from what the turn metered (`TurnRecord.usage`: seconds of audio sent,
characters sent, per model) and the price list below, which voice.yaml's `costs:` block can override (a plan's own
rate per character, a new model).

Rows from before the meter (Dec 22 2026) are priced once, when the columns are added: the model's cost from the
usage OpenRouter already returned, speech to text estimated from how long the turn listened, text to speech from
the reply's length. What can't be known for them is said in the row's `cost`: `estimated` (stt, tts) and
`unknown` (keyterms: whether a list was set; the fillers and cues spoken; the announcements' voice).

A turn is charged to the person it was taken as: on a device the voice's match (`speaker.person`), on the web page
the person signed in there (or the voice's match), else the sign-in itself; "" when nobody is known. Speech the
page asks for outside any turn (a reply read out, a voice preview) is kept in the turn log's `speech_spend` and
counted in the sums as no turn and no conversation."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# The list prices these defaults come from (ElevenLabs API pricing, elevenlabs.io/pricing/api, read Dec 23 2026: the
# same dollar price on every plan; Fish Audio API pricing). They are estimates of what a turn costs, not the bill: a
# plan's included credits and its overage rate differ. Scribe v1 requests have been transcribed and priced as Scribe v3
# since Nov 30 2026 (ElevenLabs changelog).
PRICES_AS_OF = "2026-12-23"
DEFAULT_PRICES: dict[str, dict[str, float]] = {
    # US dollars per hour of audio sent to speech to text
    "stt_per_hour": {
        "elevenlabs/scribe_v3_live": 0.22, "elevenlabs/scribe_v2_realtime": 0.22,
        "elevenlabs/scribe_v3": 0.20, "elevenlabs/scribe_v2": 0.20, "elevenlabs/scribe": 0.20,
        "local/": 0.0,          # the fallback on our own machine (speech/local.py, #34)
        "fake": 0.0,
    },
    # the keyterm prompting premium, per hour of all the audio of a session that had a keyterm list
    "keyterms_per_hour": {
        "elevenlabs/scribe_v3_live": 0.05, "elevenlabs/scribe_v2_realtime": 0.05, "elevenlabs/scribe": 0.05,
        "fake": 0.0,
    },
    # US dollars per 1,000 characters sent to text to speech
    "tts_per_1k_chars": {
        "elevenlabs/eleven_flash": 0.04, "elevenlabs/eleven_turbo": 0.04, "elevenlabs/eleven": 0.08,
        "fish/": 0.015, "fish/s2.1-pro-free": 0.0, "fake": 0.0,      # the free model needs no credit
        "local/": 0.0,          # the fallback voice on our own machine (speech/local_tts.py, D154)
    },
}
PARTS = ("llm", "stt", "keyterms", "tts")


class Prices:
    """The price list: the defaults with voice.yaml's `costs:` over them (the same three tables, model -> price).
    A model is priced by the longest key it starts with."""

    def __init__(self, tables: Mapping[str, Mapping[str, float]] | None = None):
        self.tables: dict[str, dict[str, float]] = {k: dict(v) for k, v in DEFAULT_PRICES.items()}
        for k, v in (tables or {}).items():
            if k in self.tables and isinstance(v, Mapping):
                for model, price in v.items():
                    try:
                        self.tables[k][str(model)] = float(price)
                    except (TypeError, ValueError):
                        raise ValueError(f"costs: {k}: {model}: not a number: {price!r}") from None

    @classmethod
    def from_config(cls, block: Any) -> "Prices":
        if block in (None, ""):
            return cls()
        if not isinstance(block, Mapping):
            raise ValueError("costs: must be a mapping of stt_per_hour, keyterms_per_hour, tts_per_1k_chars")
        unknown = set(block) - set(DEFAULT_PRICES)
        if unknown:
            raise ValueError(f"costs: unknown table {', '.join(sorted(unknown))}")
        return cls(block)

    def price(self, table: str, model: str) -> float | None:
        best: tuple[int, float] | None = None
        for k, v in self.tables.get(table, {}).items():
            if model.startswith(k) and (best is None or len(k) > best[0]):
                best = (len(k), v)
        return best[1] if best else None

    def signature(self) -> str:
        return json.dumps(self.tables, sort_keys=True)


def user_of(rec: Any) -> str:
    """Whom a turn is charged to (see the module's docstring)."""
    sp = rec.speaker or {}
    if rec.device == "web":
        for k in ("as", "signed_in", "person"):
            if sp.get(k):
                return str(sp[k])
        return str((rec.wake or {}).get("user") or "")
    return str(sp.get("person") or "")


def _spoken(rec: Any) -> bool:
    """The turn listened to speech (not typed, not an announcement)."""
    w = rec.wake or {}
    if rec.brain == "announce" or w.get("announce"):
        return False
    return not (w.get("web") and not w.get("mic"))


def turn_cost(rec: Any, prices: Prices) -> dict[str, Any]:
    """{usd, parts: {llm, stt, keyterms, tts}, models: {model: usd}, estimated: [...], unknown: [...],
    unpriced: [model], prices}."""
    parts = {p: 0.0 for p in PARTS}
    models: dict[str, float] = {}
    estimated: list[str] = []
    unknown: list[str] = []
    unpriced: list[str] = []

    def add(part: str, model: str, usd: float) -> None:
        parts[part] += usd
        models[model] = models.get(model, 0.0) + usd

    def missing(model: str) -> None:
        if model not in unpriced:
            unpriced.append(model)

    m = rec.models or {}
    llm_model = str(m.get("llm") or m.get("realtime") or rec.brain or "model")
    for r in rec.llm or []:
        u = (r or {}).get("usage") or {}
        c = u.get("cost")
        if isinstance(c, (int, float)) and not isinstance(c, bool):
            add("llm", llm_model, float(c))
        elif u:
            missing(llm_model)              # tokens but no price (a vendor that doesn't report one)

    usage = rec.usage or {}
    for c in usage.get("calls") or []:     # what a tool's own model call cost (a web search, OpenRouter's usage.cost)
        v = (c or {}).get("cost")
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            add("llm", str(c.get("model") or c.get("tool") or "tool"), float(v))
    metered = bool(usage.get("metered"))
    stt = list(usage.get("stt") or [])
    tts = list(usage.get("tts") or [])
    if not metered:                         # a row from before the meter: what it holds says roughly
        lat = rec.latency or {}
        if m.get("stt") and _spoken(rec) and rec.status != "false_wake":
            ms = float(lat.get("listen_to_end_of_speech") or 0) + float(lat.get("stt_final") or 0)
            if ms > 0:
                stt.append({"model": str(m["stt"]), "seconds": ms / 1000})
                estimated.append("stt")
                unknown.append("keyterms")
        reply = (rec.reply or "").strip()
        if reply and rec.device != "web":   # the web chat never speaks its replies
            model = str(m.get("tts") or "")
            if model or rec.brain == "announce":
                tts.append({"model": model or "unknown voice", "chars": len(reply)})
                estimated.append("tts")
                unknown.append("fillers")
    for s in stt:
        model, secs = str(s.get("model") or ""), float(s.get("seconds") or 0)
        p = prices.price("stt_per_hour", model)
        if p is None:
            missing(model)
        else:
            add("stt", model, p * secs / 3600)
        if s.get("keyterms"):
            p = prices.price("keyterms_per_hour", model)
            if p is None:
                missing(f"{model} keyterms")
            else:
                add("keyterms", model, p * secs / 3600)
    for t in tts:
        model, chars = str(t.get("model") or ""), int(t.get("chars") or 0)
        p = prices.price("tts_per_1k_chars", model)
        if p is None:
            missing(model)
        else:
            add("tts", model, p * chars / 1000)
    return {"usd": round(sum(parts.values()), 10), "parts": {k: round(v, 10) for k, v in parts.items()},
            "models": {k: round(v, 10) for k, v in models.items()}, "estimated": estimated, "unknown": unknown,
            "unpriced": unpriced, "prices": PRICES_AS_OF}


# ---------------------------------------------------------------------------------------------------- the reports
def zone(name: str | None) -> Any:
    """The browser's time zone (an IANA name) for months; UTC if none or unknown."""
    if name:
        try:
            return ZoneInfo(str(name)[:64])
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return timezone.utc


RANGES = ("month", "last-month", "7d", "30d", "year", "all")


def range_bounds(key: str, tz: Any, now: float | None = None) -> tuple[float | None, float | None]:
    """(since, until) of a Reports range in the house's time zone (whatever the browser's): this month, last month,
    the last 7 or 30 days, this year, or all time (None, None). ValueError for any other."""
    import time as _time
    if key not in RANGES:
        raise ValueError(f"range must be one of {', '.join(RANGES)}")
    t = _time.time() if now is None else now
    first = datetime.fromtimestamp(t, tz).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if key == "month":
        return first.timestamp(), None
    if key == "last-month":
        prev = first.replace(year=first.year - 1, month=12) if first.month == 1 else first.replace(month=first.month - 1)
        return prev.timestamp(), first.timestamp()
    if key in ("7d", "30d"):
        return t - int(key[:-1]) * 86400, None
    if key == "year":
        return first.replace(month=1).timestamp(), None
    return None, None


def month_of(t: float, tz: Any) -> str:
    return datetime.fromtimestamp(t, tz).strftime("%Y-%m")


class Totals:
    """Sums over turns: dollars, turns, sessions, by part and by model, and what in them is estimated."""

    def __init__(self) -> None:
        self.usd = 0.0
        self.turns = 0
        self.sessions: set[str] = set()
        self.parts = {p: 0.0 for p in PARTS}
        self.models: dict[str, float] = {}
        self.estimated_turns = 0
        self.unpriced_turns = 0

    def add(self, session: str, cost: Mapping[str, Any]) -> None:
        """A turn's cost; session "": speech the page asked for outside any turn (no turn, no conversation)."""
        self.usd += float(cost.get("usd") or 0)
        if session:
            self.turns += 1
            self.sessions.add(session)
        for k, v in (cost.get("parts") or {}).items():
            if k in self.parts:
                self.parts[k] += float(v or 0)
        for k, v in (cost.get("models") or {}).items():
            self.models[k] = self.models.get(k, 0.0) + float(v or 0)
        if cost.get("estimated"):
            self.estimated_turns += 1
        if cost.get("unpriced"):
            self.unpriced_turns += 1

    def out(self) -> dict[str, Any]:
        return {"usd": round(self.usd, 6), "turns": self.turns, "sessions": len(self.sessions),
                "parts": {k: round(v, 6) for k, v in self.parts.items()},
                "models": [{"model": k, "usd": round(v, 6)} for k, v in
                           sorted(self.models.items(), key=lambda kv: (-kv[1], kv[0]))],
                "estimated_turns": self.estimated_turns, "unpriced_turns": self.unpriced_turns}


def summarize(rows: Iterable[tuple[float, str, str, Mapping[str, Any]]], tz: Any) -> dict[str, Any]:
    """rows: (started_at, session, user, cost). The whole range, per user, and per month (each per user too)."""
    total, users = Totals(), {}
    months: dict[str, tuple[Totals, dict[str, Totals]]] = {}
    first = last = None
    for started, session, user, cost in rows:
        total.add(session, cost)
        users.setdefault(user, Totals()).add(session, cost)
        mt, mu = months.setdefault(month_of(started, tz), (Totals(), {}))
        mt.add(session, cost)
        mu.setdefault(user, Totals()).add(session, cost)
        first = started if first is None else min(first, started)
        last = started if last is None else max(last, started)

    def by_user(d: dict[str, Totals]) -> list[dict[str, Any]]:
        return [{"user": u, **t.out()} for u, t in sorted(d.items(), key=lambda kv: (-kv[1].usd, kv[0]))]

    return {"total": total.out(), "users": by_user(users), "first_at": first, "last_at": last,
            "months": [{"month": k, **mt.out(), "users": by_user(mu)} for k, (mt, mu) in sorted(months.items(),
                                                                                             reverse=True)],
            "prices": PRICES_AS_OF}
