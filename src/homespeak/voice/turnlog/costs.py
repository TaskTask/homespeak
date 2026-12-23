# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""What an exchange cost (#141), worked out from what its turn-log row holds, and the Reports page's sums.

Model calls (the chain brain's LLM, a realtime brain, a web search) cost what OpenRouter says in each response's
`usage.cost`: that is the bill. Speech to text and text to speech are billed by ElevenLabs (or Fish) by the hour of
audio and by the character, and no response says what they cost, so they are estimated from the row: the listening
time (start to end of speech, plus the final transcript) at the STT model's hourly rate, plus the keyterm premium
when a keyterm list was set (D97: it is billed on all audio of such a session), and the characters of the spoken
reply at the TTS model's rate. A typed web chat speaks nothing and hears nothing; an announcement (a timer's name, a
reminder) only speaks. The rates are `costs:` in voice.yaml (docs/config.md); the defaults are ElevenLabs' API
prices as of Dec 2026.

Who an exchange is for: the person recognised as the speaker (or signed in on the page), else no one ("")."""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# USD. ElevenLabs API pricing page, Dec 2026: Scribe v3 realtime $0.22 an hour, keyterm prompting $0.05 an hour more
# (cut Nov 30 2026); Flash and Turbo $0.04 per 1,000 characters, Multilingual v2, v3 and v4 $0.08. Fish Audio
# about $15 per million bytes of text; its s2.1-pro-free model costs nothing.
DEFAULT_PRICES: dict[str, Any] = {
    "stt_per_hour": {"default": 0.22},
    "stt_keyterms_per_hour": 0.05,
    # per 1,000 characters; for Fish (`fish/`), per 1,000 bytes of UTF-8, as it bills
    "tts_per_1k_chars": {"default": 0.08, "elevenlabs/eleven_flash": 0.04, "elevenlabs/eleven_turbo": 0.04,
                         "fish/": 0.015, "fish/s2.1-pro-free": 0.0},
}
KINDS = ("llm", "stt", "tts")


class Pricer:
    """Rates from voice.yaml's `costs:` (read again each time, so a reload takes effect) over the defaults."""

    def __init__(self, raw: Callable[[], Mapping[str, Any] | None] | Mapping[str, Any] | None = None):
        self._raw = raw if callable(raw) else (lambda: raw)

    def prices(self) -> dict[str, Any]:
        got = dict(self._raw() or {})
        out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_PRICES.items()}
        for k, v in got.items():
            if k not in out:
                continue
            if isinstance(out[k], dict):
                out[k].update({str(m): float(r) for m, r in (v.items() if isinstance(v, dict)
                                                             else {"default": v}.items())})
            else:
                out[k] = float(v)
        return out

    def __call__(self, rec: Any) -> dict[str, Any]:
        return turn_cost(rec, self.prices())


def rate_for(table: Mapping[str, float], model: str) -> float:
    """The rate of the longest key `model` starts with ("elevenlabs/eleven_flash" for eleven_flash_v2_5), else the
    default."""
    best, rate = -1, float(table.get("default", 0.0))
    for k, v in table.items():
        if k != "default" and model.startswith(k) and len(k) > best:
            best, rate = len(k), float(v)
    return rate


def speech_units(model: str, text: str) -> int:
    """What a TTS provider bills `text` by: UTF-8 bytes for Fish, characters for the rest."""
    return len(text.encode("utf-8")) if (model or "").startswith("fish/") else len(text)


def speech_cost(prices: Mapping[str, Any], model: str, text: str) -> float:
    """Text to speech of `text` at the model's rate (also outside any turn: the page reading a reply out, a voice
    preview)."""
    return round(speech_units(model, text) / 1000 * rate_for(prices["tts_per_1k_chars"], model or ""), 6)


def spoken_text(rec: Any) -> str:
    """The reply as it was spoken: a translation (say_translation's `speak_in`) is shown with its original and any
    romanization but only the translated words are said."""
    said = (rec.reply or "").replace(" / ", " ").strip()
    for c in rec.tool_calls or []:
        line = ((c or {}).get("result") or {}).get("speak_in") if isinstance((c or {}).get("result"), dict) else None
        if isinstance(line, dict):
            show, text = str(line.get("show") or ""), str(line.get("text") or "").strip()
            if show and show in said:
                said = said.replace(show, text, 1)
    return said


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def person_of(rec: Any) -> str:
    """On the page, who the turn was taken as (`as`: None when the sign-in and the voice disagree, so no one);
    elsewhere the recognised speaker."""
    sp, wake = rec.speaker or {}, rec.wake or {}
    if "as" in sp:
        return str(sp.get("as") or "")
    if wake.get("web") and not sp.get("person"):
        return str(wake.get("user") or "")
    return str(sp.get("person") or "")


def turn_cost(rec: Any, prices: Mapping[str, Any]) -> dict[str, Any]:
    """{llm, stt, tts, total} in USD, by model, with what the estimates came from (stt_s, tts_chars) and the
    tokens no response priced (unpriced_tokens)."""
    models, wake, lat = rec.models or {}, rec.wake or {}, rec.latency or {}
    out: dict[str, Any] = {"llm": 0.0, "stt": 0.0, "tts": 0.0, "by_model": {}}
    by = out["by_model"]
    unpriced = 0

    def add(kind: str, model: str, usd: float) -> None:
        out[kind] += usd
        if usd:
            by[model or kind] = by.get(model or kind, 0.0) + usd

    llm_model = str(models.get("llm") or models.get("realtime") or "")
    for r in rec.llm or []:
        u = (r or {}).get("usage") or {}
        if u.get("cost") is not None:
            add("llm", llm_model, _num(u.get("cost")))
        elif u.get("total_tokens"):
            unpriced += int(_num(u.get("total_tokens")))
    for c in rec.tool_calls or []:
        u = (c or {}).get("usage") or {}
        if u.get("cost") is not None:
            add("llm", str(u.get("model") or c.get("name") or ""), _num(u.get("cost")))

    web = bool(wake.get("web"))
    stt_model = str(models.get("stt") or "")
    if stt_model and (not web or wake.get("mic")) and rec.brain != "announce":
        secs = (_num(lat.get("listen_to_end_of_speech")) + _num(lat.get("stt_final"))) / 1000
        per_h = rate_for(prices["stt_per_hour"], stt_model)
        if models.get("stt_keyterms"):
            per_h += float(prices["stt_keyterms_per_hour"])
        out["stt_s"] = round(secs, 1)
        add("stt", stt_model, secs / 3600 * per_h)
    tts_model = str(models.get("tts") or "")
    # an announcement says its TTS model; one from before that did is priced at the default rate
    spoken = not web and (tts_model or (rec.brain == "announce" and "tts" not in models))
    if spoken and (rec.reply or "").strip():
        said = spoken_text(rec)
        out["tts_chars"] = speech_units(tts_model, said)
        add("tts", tts_model or "tts", speech_cost(prices, tts_model, said))
    for k in KINDS:
        out[k] = round(out[k], 6)
    out["by_model"] = {m: round(v, 6) for m, v in by.items()}
    out["total"] = round(sum(out[k] for k in KINDS), 6)
    if unpriced:
        out["unpriced_tokens"] = unpriced
    return out


def _tz(name: str) -> ZoneInfo:
    """The house's zone; UTC when none is set or it isn't one."""
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def month_of(ts: float, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m")


def day_of(ts: float, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d")


RANGES = ("month", "last-month", "30d", "year", "all")


def range_bounds(key: str, timezone: str = "", now: float | None = None) -> tuple[float | None, float | None]:
    """(since, until) of a Reports range in the house's time zone: this month, last month, the last 30 days, this
    year, or all time (None, None). ValueError for any other."""
    if key not in RANGES:
        raise ValueError(f"range must be one of {', '.join(RANGES)}")
    t = time.time() if now is None else now
    d = datetime.fromtimestamp(t, _tz(timezone))
    first = d.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if key == "month":
        return first.timestamp(), None
    if key == "last-month":
        prev = (first.replace(year=first.year - 1, month=12) if first.month == 1
                else first.replace(month=first.month - 1))
        return prev.timestamp(), first.timestamp()
    if key == "30d":
        return t - 30 * 86400, None
    if key == "year":
        return first.replace(month=1).timestamp(), None
    return None, None


def _blank() -> dict[str, Any]:
    return {"total": 0.0, "llm": 0.0, "stt": 0.0, "tts": 0.0, "turns": 0, "sessions": set()}


def _add(b: dict[str, Any], c: Mapping[str, Any], session: str) -> None:
    """A turn's cost, or (session "") speech outside any turn, which counts as neither a turn nor a conversation."""
    if session:
        b["turns"] += 1
        b["sessions"].add(session)
    for k in ("total", *KINDS):
        b[k] += _num(c.get(k))


def _done(b: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {**extra, **{k: round(b[k], 4) for k in ("total", *KINDS)}, "turns": b["turns"],
            "sessions": len(b["sessions"])}


def report(rows: Iterable[tuple[float, str, str, str, Mapping[str, Any]]], timezone: str = "",
           top: int = 20) -> dict[str, Any]:
    """The Reports page's sums over (started_at, session, device, person, cost) rows (session "": speech outside
    any turn): in all, by month (each with
    its people and models), by person, by model or provider, by device, by day, and the costliest conversations.
    Months and days are in the house's time zone."""
    tz = _tz(timezone)
    total = _blank()
    months: dict[str, dict[str, Any]] = {}
    people: dict[str, dict[str, Any]] = {}
    devices: dict[str, dict[str, Any]] = {}
    days: dict[str, dict[str, Any]] = {}
    models: dict[str, float] = {}
    sessions: dict[str, dict[str, Any]] = {}
    unpriced = 0
    for started, session, device, person, c in rows:
        c = c or {}
        _add(total, c, session)
        m = month_of(started, tz)
        mb = months.setdefault(m, {**_blank(), "people": {}, "models": {}})
        _add(mb, c, session)
        mb["people"][person] = mb["people"].get(person, 0.0) + _num(c.get("total"))
        for name, usd in (c.get("by_model") or {}).items():
            models[name] = models.get(name, 0.0) + _num(usd)
            mb["models"][name] = mb["models"].get(name, 0.0) + _num(usd)
        _add(people.setdefault(person, _blank()), c, session)
        _add(devices.setdefault(device, _blank()), c, session)
        _add(days.setdefault(day_of(started, tz), _blank()), c, session)
        if session:
            s = sessions.setdefault(session, {"id": session, "device": device, "started_at": started, "total": 0.0,
                                              "turns": 0, "people": set()})
            s["total"] += _num(c.get("total"))
            s["turns"] += 1
            if person:
                s["people"].add(person)
        unpriced += int(_num(c.get("unpriced_tokens")))

    def ranked(d: Mapping[str, float]) -> list[dict[str, Any]]:
        return [{"name": k, "total": round(v, 4)} for k, v in sorted(d.items(), key=lambda kv: -kv[1])]

    return {
        "total": _done(total), "unpriced_tokens": unpriced, "timezone": timezone or "UTC",
        "months": [_done(b, month=m, people=ranked(b["people"]), models=ranked(b["models"]))
                   for m, b in sorted(months.items(), reverse=True)],
        "people": sorted((_done(b, person=p) for p, b in people.items()), key=lambda x: -x["total"]),
        "devices": sorted((_done(b, device=d) for d, b in devices.items()), key=lambda x: -x["total"]),
        "models": ranked(models),
        "days": [_done(b, day=d) for d, b in sorted(days.items())],
        "sessions": [{**s, "total": round(s["total"], 4), "people": sorted(s["people"])}
                     for s in sorted(sessions.values(), key=lambda s: -s["total"])[:top]],
        "generated_at": time.time(),
    }
