# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from homespeak.voice.config import Features, load_config
from homespeak.voice.ha.fake import FakeHA

FIXTURES = yaml.safe_load((Path(__file__).parent.parent / "evals/ha/fixtures.yaml").read_text())
TZ = "America/Los_Angeles"


@pytest.fixture
def wctx(ctx, services, clock, snapshot):
    """The tool context with the eval house's weather: Thursday Dec 10 2026, 22:30 Pacific."""
    clock.t = dt.datetime(2026, 12, 10, 22, 30, tzinfo=ZoneInfo(TZ)).timestamp()
    services.ha = FakeHA(snapshot, data=FIXTURES)
    services.features = Features(weather_entity="weather.forecast_home")
    services.timezone = TZ
    return ctx


async def call(toolset, ctx, **args):
    return (await toolset.call("get_weather", args, ctx)).result


async def test_tomorrow_rain_high_low(toolset, wctx, services):
    r = await call(toolset, wctx, when="tomorrow")
    d = r["day"]
    assert d["date"] == "Friday December 11" and d["condition"] == "rain"
    assert (d["high"], d["low"], d["rain"], d["chance_pct"]) == (46, 38, "likely", 90)
    assert d["wet_hours"] == "3 AM to 4 PM" and d["precipitation"] == "0.4 in"
    assert r["unit"] == "°F" and "say" in r
    # read-only: queries, never service calls that change something
    assert services.ha.calls == []
    assert {(q.service, q.data["type"]) for q in services.ha.queries} == {("get_forecasts", "daily"),
                                                                         ("get_forecasts", "hourly")}


async def test_weekday_and_no_rain(toolset, wctx):
    d = (await call(toolset, wctx, when="saturday"))["day"]
    assert d["date"] == "Saturday December 12" and d["condition"] == "partly cloudy"
    assert (d["high"], d["low"], d["rain"]) == (49, 37, "unlikely") and "what" not in d
    # Thursday is today, not next week
    assert (await call(toolset, wctx, when="thursday"))["day"]["date"] == "Thursday December 10"
    d = (await call(toolset, wctx, when="tuesday"))["day"]
    assert d["condition"] == "sleet" and d["what"] == "sleet"


async def test_now_and_tonight(toolset, wctx):
    r = await call(toolset, wctx, when="now")
    assert r["now"] == {"condition": "cloudy", "temperature": 41, "feels_like": 37, "humidity_pct": 88,
                        "wind": "6 mph"}
    assert r["next_6_hours"] == {"rain": "likely", "chance_pct": 60, "wet_hours": "3 AM to 5 AM"}
    t = (await call(toolset, wctx, when="tonight"))["tonight"]
    assert t["low"] == 38 and t["rain"] == "likely" and t["wet_hours"] == "3 AM to 7 AM"


async def test_week(toolset, wctx):
    days = (await call(toolset, wctx, when="week"))["days"]
    assert [d["date"].split()[0] for d in days][:3] == ["Thursday", "Friday", "Saturday"] and len(days) == 7


async def test_falls_back_to_web_search(toolset, wctx, services):
    services.ha.set_state("weather.forecast_home", "unavailable")
    r = await call(toolset, wctx, when="tomorrow")
    assert "unavailable" in r and "web_search" in r["next"] and "error" not in r
    services.ha.available = False
    assert "unavailable" in await call(toolset, wctx, when="today")
    services.ha.available = True
    services.features = Features()
    assert (await call(toolset, wctx, when="today"))["unavailable"] == "no weather entity is configured"


async def test_fallback_entity_when_the_first_is_unavailable(toolset, wctx, services):
    services.features = Features(weather_entity="weather.pirateweather", weather_fallback="weather.forecast_home")
    r = await call(toolset, wctx, when="tomorrow")                  # PirateWeather isn't in the fake house
    assert r["day"]["high"] == 46 and "unavailable" not in r
    assert [q.entity_ids for q in services.ha.queries] == [["weather.forecast_home"]] * 2
    services.ha.set_state("weather.forecast_home", "unavailable")
    r = await call(toolset, wctx, when="tomorrow")                  # neither: web search
    assert "weather.pirateweather" in r["unavailable"] and "weather.forecast_home" in r["unavailable"]


async def test_no_hourly_still_answers(toolset, wctx, services):
    del services.ha.forecasts["weather.forecast_home"]["hourly"]
    d = (await call(toolset, wctx, when="tomorrow"))["day"]
    assert (d["high"], d["rain"]) == (46, "likely") and "wet_hours" not in d
    assert "unavailable" in await call(toolset, wctx, when="tonight")


async def test_bad_when(toolset, wctx):
    assert "error" in await call(toolset, wctx, when="next year")


def test_features_from_config(tmp_path):
    (tmp_path / "v.yaml").write_text(
        "brain: a\nbrains: {a: {kind: text}}\nweather: {entity: weather.home}\n"
        "calendar: {caldav: {url: 'https://caldav.example/dav/', username_env: U, password_env: P},"
        " calendars: [Family, {name: Work, say: Jordan's work}], cache_minutes: 2}\n"
        "shopping_list: {entity: todo.shopping}\nmorning_brief: {enabled: true}\n")
    f = load_config(tmp_path / "v.yaml", env={}).features
    assert f.weather_entity == "weather.home" and f.shopping_list == "todo.shopping" and f.morning_brief
    assert f.calendars == {"Family": "Family", "Work": "Jordan's work"} and f.calendar_cache_s == 120
    assert f.caldav == {"url": "https://caldav.example/dav/", "username_env": "U", "password_env": "P"}
    assert f.entity_ids() == {"weather.home", "todo.shopping"}
    assert f.merged({"weather": {"entity": "weather.x"}}).calendars == f.calendars


def test_weather_eval_cases_with_a_scripted_model(monkeypatch, tmp_path):
    """The weather cases' checks hold against the real tool and the fake house when the model does the right thing."""
    from scripted_cases import run_cases, turn
    w = lambda when: ("get_weather", {"when": when})  # noqa: E731
    search = ("web_search", {"query": "weather tomorrow in Seattle"})
    answers = {
        "what's the weather tomorrow": turn("Rain tomorrow, high 46, low 38.", w("tomorrow")),
        "will it rain tomorrow": turn("Yes, rain from about 3 AM to 4 PM.", w("tomorrow")),
        "how cold is it outside": turn("It's 41 degrees and cloudy.", w("now")),
        "how warm is it in here": turn("It's 21 degrees in here.", ("ha_state", {"target": "temperature"})),
        "what's the high today": turn("The high today is 47.", w("today")),
        "what's the weather on Sunday": turn("Sunny on Sunday, high 51.", w("sunday")),
    }
    ids = ["weather-tomorrow", "will-it-rain-tomorrow", "how-cold-outside", "bedroom-temperature-is-not-weather",
           "high-today", "weather-weekend-day"]
    for rid, r in run_cases(monkeypatch, tmp_path, answers, ids).items():
        assert r.passed, (rid, r.fails)
    # unavailable: get_weather says so, and the search finds it
    answers = {"will it rain tomorrow": turn("Yes, rain tomorrow, high 46.", w("tomorrow"), search),
               "what's the weather tomorrow": turn("Rain tomorrow, high 46.", search)}
    res = run_cases(monkeypatch, tmp_path, answers, ["weather-falls-back-to-search", "weather-ha-down-searches"])
    for rid, r in res.items():
        assert r.passed, (rid, r.fails)
    got = res["weather-falls-back-to-search"].steps[0]["tools"][0]["result"]
    assert "unavailable" in got and "web_search" in got["next"]
