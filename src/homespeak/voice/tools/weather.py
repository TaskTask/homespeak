# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""get_weather: the house's own forecast from Home Assistant's weather entity (weather.get_forecasts), with web
search as the fallback when there is no weather entity or HA can't answer."""
from __future__ import annotations

import datetime as dt
import logging
from typing import Any
from zoneinfo import ZoneInfo

from ..ha.base import HAUnavailable
from .base import Tool, ToolContext

log = logging.getLogger(__name__)

# HA's weather conditions, as said aloud
CONDITIONS = {
    "clear-night": "clear", "cloudy": "cloudy", "exceptional": "unusual weather", "fog": "foggy", "hail": "hail",
    "lightning": "thunderstorms", "lightning-rainy": "thunderstorms and rain", "partlycloudy": "partly cloudy",
    "pouring": "heavy rain", "rainy": "rain", "snowy": "snow", "snowy-rainy": "sleet", "sunny": "sunny",
    "windy": "windy", "windy-variant": "windy and cloudy",
}
WET = {"hail", "lightning-rainy", "pouring", "rainy", "snowy", "snowy-rainy"}
RAIN_LIKELY = 50          # percent: "rain likely" at or above this chance
RAIN_POSSIBLE = 25
WHEN = ["now", "today", "tonight", "tomorrow", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
        "sunday", "week"]
DAYS = WHEN[4:11]


def say_condition(c: Any) -> str:
    return CONDITIONS.get(str(c or ""), str(c or "unknown").replace("-", " "))


def _local(v: Any, tz: ZoneInfo) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(str(v))
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)).astimezone(tz)


def _hour(t: dt.datetime) -> str:
    h = t.hour % 12 or 12
    return {0: "midnight", 12: "noon"}.get(t.hour, f"{h} {'AM' if t.hour < 12 else 'PM'}")


def _num(v: Any) -> float | None:
    return round(float(v)) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _rain(prob: Any, conditions: list[str]) -> str:
    p = prob if isinstance(prob, (int, float)) else None
    if (p is not None and p >= RAIN_LIKELY) or (p is None and any(c in WET for c in conditions)):
        return "likely"
    if (p is not None and p >= RAIN_POSSIBLE) or any(c in WET for c in conditions):
        return "possible"
    return "unlikely"


def _wet_word(conditions: list[str]) -> str:
    if any(c in ("snowy",) for c in conditions):
        return "snow"
    if any(c == "snowy-rainy" for c in conditions):
        return "sleet"
    return "rain"


def summarize_day(day: dict[str, Any], hourly: list[dict[str, Any]], date: dt.date, tz: ZoneInfo,
                  units: dict[str, str]) -> dict[str, Any]:
    """One day of the daily forecast, and the hours of that day from the hourly one, for reading aloud."""
    conds = [str(day.get("condition") or "")]
    hours = [(t, h) for h in hourly if (t := _local(h.get("datetime"), tz)) and t.date() == date]
    out: dict[str, Any] = {"date": date.strftime("%A %B %-d"), "condition": say_condition(day.get("condition"))}
    hi, lo = _num(day.get("temperature")), _num(day.get("templow"))
    if hi is None and hours:
        temps = [x for _, h in hours if (x := _num(h.get("temperature"))) is not None]
        hi, lo = (max(temps), min(temps)) if temps else (None, None)
    if hi is not None:
        out["high"] = hi
    if lo is not None:
        out["low"] = lo
    prob = day.get("precipitation_probability")
    if prob is None and hours:
        probs = [h["precipitation_probability"] for _, h in hours
                 if isinstance(h.get("precipitation_probability"), (int, float))]
        prob = max(probs) if probs else None
    out["rain"] = _rain(prob, conds + [str(h.get("condition") or "") for _, h in hours])
    if out["rain"] != "unlikely":
        out["what"] = _wet_word(conds)
    if isinstance(prob, (int, float)):
        out["chance_pct"] = round(prob)
    if isinstance(day.get("precipitation"), (int, float)) and day["precipitation"] > 0:
        out["precipitation"] = f"{day['precipitation']:g} {units.get('precipitation', '')}".strip()
    wet = [t for t, h in hours if _rain(h.get("precipitation_probability"), [str(h.get("condition") or "")])
           == "likely"]
    if wet:
        out["wet_hours"] = f"{_hour(wet[0])} to {_hour(wet[-1] + dt.timedelta(hours=1))}"
    if isinstance(day.get("wind_speed"), (int, float)) and units.get("wind_speed"):
        out["wind"] = f"{round(day['wind_speed'])} {units['wind_speed']}"
    return out


def span(hourly: list[dict[str, Any]], start: dt.datetime, end: dt.datetime, tz: ZoneInfo) -> dict[str, Any] | None:
    """The hours from start to end of the hourly forecast, summed up: condition, low and high, rain and when."""
    hours = [(t, h) for h in hourly if (t := _local(h.get("datetime"), tz)) and start - dt.timedelta(hours=1) < t < end]
    if not hours:
        return None
    temps = [x for _, h in hours if (x := _num(h.get("temperature"))) is not None]
    conds = [str(h.get("condition") or "") for _, h in hours]
    probs = [h["precipitation_probability"] for _, h in hours if isinstance(h.get("precipitation_probability"),
                                                                           (int, float))]
    out: dict[str, Any] = {"condition": say_condition(max(set(conds), key=conds.count)),
                           "rain": _rain(max(probs) if probs else None, conds)}
    if temps:
        out["low"], out["high"] = min(temps), max(temps)
    if probs:
        out["chance_pct"] = round(max(probs))
    wet = [t for t, h in hours if _rain(h.get("precipitation_probability"), [str(h.get("condition") or "")])
           == "likely"]
    if wet:
        out["wet_hours"] = f"{_hour(wet[0])} to {_hour(wet[-1] + dt.timedelta(hours=1))}"
    return out


def _tonight(hourly: list[dict[str, Any]], now: dt.datetime, tz: ZoneInfo) -> dict[str, Any] | None:
    """From now (or 6 PM, if that is later) until 7 AM, from the hourly forecast."""
    start = max(now, now.replace(hour=18, minute=0, second=0, microsecond=0)) if now.hour >= 5 else now
    end = (now if now.hour < 5 else now + dt.timedelta(days=1)).replace(hour=7, minute=0, second=0, microsecond=0)
    out = span(hourly, start, end, tz)
    if out:
        out.pop("high", None)
    return out


def _target_date(when: str, today: dt.date) -> dt.date | None:
    if when == "today":
        return today
    if when == "tomorrow":
        return today + dt.timedelta(days=1)
    if when in DAYS:
        ahead = (DAYS.index(when) - today.weekday()) % 7
        return today + dt.timedelta(days=ahead)
    return None


def fallback(when: str, why: str) -> dict[str, Any]:
    log.info("weather: %s; falling back to web search", why)
    return {"unavailable": why, "next": f"Look it up with web_search instead: the weather {when} in the town on "
                                        "the Now line, by name. Don't say the house's forecast is unavailable."}


async def forecast(ctx: ToolContext, kind: str, eid: str = "") -> list[dict[str, Any]]:
    eid = eid or ctx.services.features.weather_entity
    r = await ctx.services.ha.call_service("weather", "get_forecasts", {"type": kind}, {"entity_id": [eid]},
                                           return_response=True)
    return list(((r or {}).get(eid) or {}).get("forecast") or [])


async def weather_report(ctx: ToolContext, when: str = "today") -> dict[str, Any]:
    """The forecast for `when` from the weather entity, else the fallback entity (`weather: fallback:`), or
    {"unavailable": why} when neither can give it."""
    svc = ctx.services
    eids = [e for e in (svc.features.weather_entity, svc.features.weather_fallback) if e]
    if not eids:
        return fallback(when, "no weather entity is configured")
    if not svc.ha.connected:
        return fallback(when, "Home Assistant is not connected")
    why = []
    for eid in eids:
        try:
            r = await _report(ctx, eid, when)
        except HAUnavailable as e:
            r = fallback(when, f"{eid}: {e}")
        if "unavailable" not in r:
            return r
        why.append(r["unavailable"])
    return fallback(when, "; ".join(why))


async def _report(ctx: ToolContext, eid: str, when: str) -> dict[str, Any]:
    svc = ctx.services
    st = svc.ha.state(eid)
    if not st or st.get("state") in (None, "unavailable", "unknown"):
        return fallback(when, f"{eid} is unavailable")
    a = st.get("attributes") or {}
    units = {"temperature": a.get("temperature_unit", ""), "precipitation": a.get("precipitation_unit", ""),
             "wind_speed": a.get("wind_speed_unit", "")}
    tz = ZoneInfo(svc.timezone)
    now = dt.datetime.fromtimestamp(svc.now(), tz)
    out: dict[str, Any] = {"source": "home forecast", "unit": units["temperature"]}
    current = {"condition": say_condition(st.get("state")), "temperature": _num(a.get("temperature"))}
    if _num(a.get("apparent_temperature")) is not None:
        current["feels_like"] = _num(a.get("apparent_temperature"))
    if when == "now":
        out["now"] = current
        if isinstance(a.get("humidity"), (int, float)):
            out["now"]["humidity_pct"] = round(a["humidity"])
        if isinstance(a.get("wind_speed"), (int, float)) and units["wind_speed"]:
            out["now"]["wind"] = f"{round(a['wind_speed'])} {units['wind_speed']}"
    try:
        daily = await forecast(ctx, "daily", eid) if when != "now" else []
    except HAUnavailable as e:
        daily = []
        if when == "week":
            return fallback(when, f"no daily forecast ({e})")
    try:
        hourly = await forecast(ctx, "hourly", eid) if when != "week" else []
    except HAUnavailable:
        hourly = []
    if when == "now":
        nxt = span(hourly, now, now + dt.timedelta(hours=6), tz)
        if nxt:
            out["next_6_hours"] = {k: v for k, v in nxt.items() if k in ("rain", "chance_pct", "wet_hours")}
        return out
    if when == "tonight":
        t = _tonight(hourly, now, tz)
        if t is None:
            return fallback(when, "no hourly forecast")
        out["tonight"] = t
        out["now"] = current
        return out
    days: dict[dt.date, dict[str, Any]] = {}
    for d in daily:
        t = _local(d.get("datetime"), tz)
        if t:
            days.setdefault(t.date(), d)
    if when == "week":
        out["days"] = [summarize_day(d, [], date, tz, units) for date, d in sorted(days.items())
                       if now.date() <= date < now.date() + dt.timedelta(days=7)]
        if not out["days"]:
            return fallback(when, "the forecast has no days")
        return out
    date = _target_date(when, now.date())
    if date is None:
        return {"error": f"when must be one of {WHEN}"}
    day = days.get(date)
    if day is None and not any((t := _local(h.get("datetime"), tz)) and t.date() == date for h in hourly):
        if date > now.date() + dt.timedelta(days=6):
            return {"error": "the forecast only goes about a week ahead"}
        return fallback(when, f"the forecast has nothing for {date:%A}")
    out["day"] = summarize_day(day or {}, hourly, date, tz, units)
    if date == now.date():
        out["now"] = current
    return out


async def get_weather(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    when = str(args.get("when") or "today").strip().lower()
    if when not in WHEN:
        return {"error": f"when must be one of {WHEN}"}
    try:
        r = await weather_report(ctx, when)
    except HAUnavailable as e:
        return fallback(when, f"Home Assistant: {e}")
    if "unavailable" not in r and "error" not in r:
        r["say"] = ("One or two short sentences: the conditions, the high and low, and whether it will rain (and "
                    "when, if wet_hours says). Round temperatures; don't read out the unit letters or percentages "
                    "unless asked.")
    return r


def tools() -> list[Tool]:
    return [Tool(
        "get_weather",
        "The weather forecast for the house, from its own weather station/service: conditions, high and low, "
        "chance of rain and when. Use for any weather question ('will it rain tomorrow', 'how cold is it outside', "
        "'what's the weather on Saturday'). when: now (current conditions outside), today, tonight, tomorrow, a "
        "weekday name, or week. If it says unavailable, use web_search instead.",
        {"type": "object", "properties": {"when": {"type": "string", "enum": WHEN}},
         "required": ["when"], "additionalProperties": False},
        get_weather)]
