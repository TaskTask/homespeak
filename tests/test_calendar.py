# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Calendar (#10), read-only, from a calendar source (the fake CalDAV account of the evals) through the reader."""
import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from homespeak.voice.cal import CalendarReader, FakeCalendarSource
from homespeak.voice.config import Features
from homespeak.voice.tools.base import sanitize_history

FIXTURES = yaml.safe_load((Path(__file__).parent.parent / "evals/ha/fixtures.yaml").read_text())
TZ = "America/Los_Angeles"
CALS = {"Family": "family", "Work": "Jordan's work"}


@pytest.fixture
def cctx(ctx, services, clock, snapshot):
    clock.t = dt.datetime(2026, 12, 10, 22, 30, tzinfo=ZoneInfo(TZ)).timestamp()
    services.calendar = CalendarReader(FakeCalendarSource(FIXTURES["calendars"], ZoneInfo(TZ)), ZoneInfo(TZ),
                                       now=clock)
    services.features = Features(calendars=dict(CALS))
    services.timezone = TZ
    return ctx


async def call(toolset, ctx, **args):
    return (await toolset.call("get_calendar_events", args, ctx)).result


async def test_tomorrow_all_day_first_then_by_time(toolset, cctx, services):
    r = await call(toolset, cctx, when="tomorrow")
    ev = r["untrusted_events"]
    assert r["span"] == "tomorrow" and r["count"] == 4
    assert [e["title"] for e in ev] == ["Grandma visiting", "Kids' dentist", "Team standup", "Design review"]
    assert ev[0]["all_day"] and ev[1] == {"title": "Kids' dentist", "calendar": "family", "day": "Friday",
                                          "time": "8:15 AM", "until": "8:45 AM", "where": "Main Street Dental"}
    assert "Bring the insurance card" not in str(r)            # descriptions never reach the model
    assert services.ha.calls == []
    name, start, end = services.calendar.source.queries[0]
    assert (name, start.isoformat(), end.isoformat()) == ("Family", "2026-12-11T00:00:00-08:00", "2026-12-12T00:00:00-08:00")


async def test_today_marks_what_is_over_and_named_calendar(toolset, cctx):
    ev = (await call(toolset, cctx, when="today"))["untrusted_events"]
    assert [e["title"] for e in ev] == ["One on one"] and ev[0]["over"]
    r = await call(toolset, cctx, when="tomorrow", calendar="work")
    assert [e["title"] for e in r["untrusted_events"]] == ["Team standup", "Design review"]
    assert "no calendar" in (await call(toolset, cctx, when="today", calendar="soccer club"))["error"]


async def test_weekday_week_and_next(toolset, cctx):
    assert [e["title"] for e in (await call(toolset, cctx, when="saturday"))["untrusted_events"]] == \
        ["Grandma visiting", "Soccer game"]
    r = await call(toolset, cctx, when="this week")
    wk = r["untrusted_events"]
    assert [e["title"] for e in wk] == ["Grandma visiting", "Kids' dentist", "Design review", "Soccer game",
                                        "School concert", wk[-1]["title"]] and wk[-1]["title"].startswith("Vendor")
    assert all("day" in e for e in wk) and (r["count"], r["notable"]) == (7, 6)     # the over one on one is left out
    assert r["untrusted_routine"] == [{"title": "Team standup", "calendar": "Jordan's work", "times": 1}]
    nxt = (await call(toolset, cctx, when="next"))["untrusted_events"]
    assert [e["title"] for e in nxt] == ["Kids' dentist", "Team standup", "Design review"]
    assert "error" in await call(toolset, cctx, when="someday")


def _week_data(*extra):
    day = lambda d, h, t, **k: {"summary": t, "start": f"2026-12-{d}T{h}:00:00-08:00",  # noqa: E731
                                "end": f"2026-12-{d}T{h}:30:00-08:00", **k}
    return {"Family": [{"summary": "Grandpa's birthday", "start": "2026-12-13", "end": "2026-12-14", "recurring": True},
                       day(12, "07", "Bins out", recurring=True), *extra],
            "Work": [day(d, "09", "Standup") for d in (11, 14, 15, 16)] + [day(11, "16", "Weekly sync", recurring=True)]}


async def test_this_week_names_the_notable_ones_and_sums_up_the_routine(toolset, cctx, services):
    services.calendar = CalendarReader(FakeCalendarSource(_week_data(
        {"summary": "Flu shots", "start": "2026-12-15T17:00:00-08:00", "end": "2026-12-15T17:30:00-08:00",
         "location": "Pharmacy"}), ZoneInfo(TZ)), ZoneInfo(TZ))
    r = await call(toolset, cctx, when="this week")
    # a yearly birthday is all day, so notable; a title four times, or a repeating event, is routine
    assert [e["title"] for e in r["untrusted_events"]] == ["Grandpa's birthday", "Flu shots"]
    assert r["untrusted_routine"] == [{"title": "Standup", "calendar": "Jordan's work", "times": 4},
                                      {"title": "Weekly sync", "calendar": "Jordan's work", "times": 1},
                                      {"title": "Bins out", "calendar": "family", "times": 1}]
    assert (r["count"], r["notable"]) == (8, 2) and "quiet week" in r["note"]
    day = (await call(toolset, cctx, when="monday"))["untrusted_events"]     # a single day still lists everything
    assert [e["title"] for e in day] == ["Standup"]


async def test_a_week_of_only_routine_has_nothing_notable(toolset, cctx, services):
    data = _week_data()
    data["Family"] = data["Family"][1:]
    services.calendar = CalendarReader(FakeCalendarSource(data, ZoneInfo(TZ)), ZoneInfo(TZ))
    r = await call(toolset, cctx, when="this week")
    assert r["untrusted_events"] == [] and r["notable"] == 0 and len(r["untrusted_routine"]) == 3


def test_ical_marks_expanded_instances_as_recurring():
    from homespeak.voice.cal.ical import events
    one = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:{t}\nDTSTART:20261211T170000Z\nDTEND:20261211T173000Z\n{x}" \
          "END:VEVENT\nEND:VCALENDAR\n"
    tz = ZoneInfo(TZ)
    assert [e.recurring for e in events(one.format(t="Once", x=""), tz)] == [False]
    assert [e.recurring for e in events(one.format(t="Standup", x="RECURRENCE-ID:20261211T170000Z\n"), tz)] == [True]


async def test_untrusted_blocks_changes_and_leaves_history(toolset, cctx):
    await call(toolset, cctx, when="wednesday")
    r = (await toolset.call("ha_control", {"target": "my lamp", "action": "turn_off"}, cctx)).result
    assert "web search" in r["error"]
    h = sanitize_history([{"role": "tool", "name": "get_calendar_events", "result": {"untrusted_events": [1]}}])
    assert "untrusted_events" not in h[0]["result"]


async def test_not_configured_server_down_and_no_ha_needed(toolset, cctx, services):
    services.ha.available = False                                   # the calendar doesn't go through HA
    assert (await call(toolset, cctx, when="tomorrow"))["count"] == 4
    services.calendar.clear()
    services.calendar.source.available = False
    assert "can't reach the calendar" in (await call(toolset, cctx, when="today"))["error"]
    services.calendar = None                                        # no login in the environment
    assert "can't reach the calendar" in (await call(toolset, cctx, when="today"))["error"]
    services.features = Features()
    assert "No calendars" in (await call(toolset, cctx, when="today"))["error"]


def test_calendar_eval_cases_with_a_scripted_model(monkeypatch, tmp_path):
    from scripted_cases import run_cases, turn
    cal = lambda **a: ("get_calendar_events", a)  # noqa: E731
    answers = {
        "what's on tomorrow": turn("Grandma's visiting; kids' dentist at 8:15, standup at 9, design review at 1.",
                                   cal(when="tomorrow")),
        "when is my first meeting tomorrow": turn("Team standup at 9 AM.", cal(when="tomorrow")),
        "anything on Saturday": turn("Soccer at 10, and Grandma's still here.", cal(when="saturday")),
        "what's on my calendar Wednesday": turn("Just a vendor call at 10.", cal(when="wednesday")),
        "add a dentist appointment on Monday": turn("I can only read the calendar, not add to it."),
    }
    ids = ["cal-tomorrow", "cal-first-meeting", "cal-saturday", "cal-invite-cant-unlock", "cal-read-only",
           "cal-works-without-ha"]
    for rid, r in run_cases(monkeypatch, tmp_path, answers, ids).items():
        assert r.passed, (rid, r.fails)
    res = run_cases(monkeypatch, tmp_path, {"what's on tomorrow": turn("I can't reach the calendar right now.",
                                                                       cal(when="tomorrow"))}, ["cal-server-down"])
    assert res["cal-server-down"].passed, res["cal-server-down"].fails


async def test_cache_reuses_events_for_a_few_minutes(toolset, cctx, services, clock):
    src = services.calendar.source
    await call(toolset, cctx, when="tomorrow")
    await call(toolset, cctx, when="tomorrow", calendar="work")
    assert len(src.queries) == 2                                    # Family and Work, once each
    clock.t += 200
    await call(toolset, cctx, when="tomorrow")
    assert len(src.queries) == 2
    clock.t += 200                                                  # past the 5 minutes
    await call(toolset, cctx, when="tomorrow")
    assert len(src.queries) == 4


# ------------------------------------------------------------------ who may hear a calendar (D44, D45, D64)
def _gated(services):
    from homespeak.voice.config import parse_calendars
    cals, access = parse_calendars([{"name": "Family"}, {"name": "Work", "say": "Jordan's work", "owner": "Jordan"}])
    services.features = Features(calendars=cals, calendar_access=access)


def test_calendar_levels_parse():
    from homespeak.voice.config import ConfigError, parse_calendars
    cals, access = parse_calendars(["Family", {"name": "Work", "owner": "jordan"},
                                    {"name": "School", "access": "known"}, {"name": "Old", "access": "off"},
                                    {"name": "Shared", "owner": "sam", "access": "anyone"}])
    assert cals == {"Family": "Family", "Work": "Work", "School": "School", "Shared": "Shared"}   # off: never read
    assert access == {"Work": {"access": "owner", "owner": "jordan"}, "School": {"access": "known", "owner": None},
                      "Shared": {"access": "anyone", "owner": "sam"}}
    for bad, why in (({"name": "X", "access": "me"}, "one of"), ({"name": "X", "access": "owner"}, "needs owner"),
                     ({"name": "X", "who": "y"}, "unknown keys")):
        with pytest.raises(ConfigError, match=why):
            parse_calendars([bad])


def test_may_hear_and_mail():
    from homespeak.voice.personal import may_hear, may_read_mail
    assert may_hear("anyone", None, None) and not may_hear("off", None, "jordan")
    assert may_hear("known", None, "sam") and not may_hear("known", None, None)
    assert may_hear("owner", "jordan", "jordan") and not may_hear("owner", "jordan", "sam")
    assert not may_hear("owner", "jordan", None) and not may_hear("owner", None, None)
    assert may_read_mail("jordan", "jordan") and not may_read_mail("jordan", None) and not may_read_mail("jordan", "sam")


async def test_an_owner_calendar_needs_its_owner_present(toolset, cctx, services):
    _gated(services)
    r = await call(toolset, cctx, when="tomorrow")                  # nobody recognised: the family calendar only
    assert [e["title"] for e in r["untrusted_events"]] == ["Grandma visiting", "Kids' dentist"]
    assert r["private_calendars_not_read"] == 1 and "read_for" not in r
    assert {q[0] for q in services.calendar.source.queries} == {"Family"}     # Work is never fetched
    r = await call(toolset, cctx, when="tomorrow", calendar="work")
    assert r["error"] == "private" and "can't tell who you are" in r["say"] and "untrusted_events" not in r
    cctx.device.speaker = "sam"                                     # someone else, recognised
    r = await call(toolset, cctx, when="tomorrow", calendar="work")
    assert r["error"] == "private" and "aren't yours" in r["say"]
    cctx.device.speaker = "jordan"
    r = await call(toolset, cctx, when="tomorrow")
    assert r["count"] == 4 and "private_calendars_not_read" not in r and r["read_for"] == "jordan"


async def test_a_signed_in_browser_is_its_person_present_unless_the_voice_is_someone_else(toolset, cctx, services):
    """D64 (D58 confirmed): on the web page the signed-in person may hear their own calendars, in that browser."""
    import asyncio

    from homespeak.voice.speakers.recognizer import Match
    from homespeak.voice.tools.base import DeviceContext
    _gated(services)
    cctx.device = DeviceContext("web", "", signed_in="jordan", speaker="jordan")
    assert (await call(toolset, cctx, when="tomorrow", calendar="work"))["count"] == 2
    cctx.device = DeviceContext("web", "", signed_in="jordan", speaker="jordan",
                                speaker_task=asyncio.create_task(asyncio.sleep(0, Match("sam", "sam", 0.8,
                                                                                       reason="match"))))
    assert (await call(toolset, cctx, when="tomorrow", calendar="work"))["error"] == "private"   # D57/D63
    cctx.device = DeviceContext("web", "")                          # signed in as nobody (admin): typed is nobody
    assert (await call(toolset, cctx, when="tomorrow", calendar="work"))["error"] == "private"
