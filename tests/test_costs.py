# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""What each exchange cost (#141): per turn from the row, kept in the turn log, summed for the Reports pages."""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from homespeak.voice.tools.base import Tool, ToolSet
from homespeak.voice.turnlog.costs import DEFAULT_PRICES, Pricer, person_of, range_bounds, rate_for, report, turn_cost
from homespeak.voice.turnlog.store import Recorder, TurnLog, TurnRecord
from homespeak.voice.brains.base import TurnEvent

CHAIN = {"llm": "anthropic/claude-haiku-5.5", "stt": "elevenlabs/scribe_v3_live",
         "tts": "elevenlabs/eleven_flash_v2_5", "stt_keyterms": "on"}
# 2026-12-15 12:00 and 2027-01-02 12:00 in Los Angeles
DEC, JAN = 1797364800.0, 1798920000.0


def spoken_turn(**kw) -> TurnRecord:
    base = dict(id="t1", started_at=DEC, device="voice-left", session="s1", brain="chain", models=dict(CHAIN),
                heard="turn off the lamp", reply="x" * 500,
                latency={"listen_to_end_of_speech": 3_300_000.0, "stt_final": 300_000.0},   # an hour all told
                llm=[{"usage": {"cost": 0.002, "total_tokens": 900}}, {"usage": {"cost": 0.001}}],
                speaker={"person": "ryan"})
    base.update(kw)
    return TurnRecord(**base)


def test_a_spoken_turn_costs_its_model_calls_plus_speech_both_ways():
    c = turn_cost(spoken_turn(), Pricer().prices())
    assert c["llm"] == pytest.approx(0.003)
    assert c["stt"] == pytest.approx(0.22 + 0.05) and c["stt_s"] == 3600.0       # base rate + keyterm premium
    assert c["tts"] == pytest.approx(0.02) and c["tts_chars"] == 500              # flash: $0.04 per 1,000
    assert c["total"] == pytest.approx(0.293)
    assert c["by_model"] == {"anthropic/claude-haiku-5.5": pytest.approx(0.003),
                             "elevenlabs/scribe_v3_live": pytest.approx(0.27),
                             "elevenlabs/eleven_flash_v2_5": pytest.approx(0.02)}
    no_terms = {k: v for k, v in CHAIN.items() if k != "stt_keyterms"}
    assert turn_cost(spoken_turn(models=no_terms), Pricer().prices())["stt"] == pytest.approx(0.22)


def test_typed_web_turns_announcements_and_realtime_brains():
    p = Pricer().prices()
    typed = turn_cost(spoken_turn(device="web", wake={"web": True}), p)
    assert typed["stt"] == 0 and typed["tts"] == 0 and typed["total"] == pytest.approx(0.003)
    mic = turn_cost(spoken_turn(device="web", wake={"web": True, "mic": True}), p)
    assert mic["stt"] > 0 and mic["tts"] == 0                                   # the page speaks nothing
    ann = turn_cost(TurnRecord(id="a", started_at=DEC, brain="announce", reply="Pasta timer.",
                               latency={"listen_to_end_of_speech": 5000.0}), p)
    assert ann["stt"] == 0 and ann["tts"] == pytest.approx(len("Pasta timer.") / 1000 * 0.08)  # default rate
    rt = turn_cost(TurnRecord(id="r", started_at=DEC, brain="realtime", models={"realtime": "openai/gpt-rt"},
                              reply="Sure.", llm=[{"usage": {"total_tokens": 1200}}]), p)
    assert rt["total"] == 0 and rt["unpriced_tokens"] == 1200 and "tts_chars" not in rt


def test_a_web_search_costs_what_openrouter_said():
    t = spoken_turn(llm=[], reply="", tool_calls=[{"name": "web_search", "result": {},
                                                   "usage": {"cost": 0.004, "model": "web_search/m"}}])
    c = turn_cost(t, Pricer().prices())
    assert c["llm"] == pytest.approx(0.004) and c["by_model"]["web_search/m"] == pytest.approx(0.004)


def test_the_rates_come_from_voice_yaml_over_the_defaults():
    raw = {"stt_per_hour": 0.5, "tts_per_1k_chars": {"elevenlabs/eleven_flash": 0.03}, "nonsense": 1}
    p = Pricer(lambda: raw).prices()
    assert p["stt_per_hour"]["default"] == 0.5 and p["stt_keyterms_per_hour"] == 0.05
    assert rate_for(p["tts_per_1k_chars"], "elevenlabs/eleven_flash_v2_5") == 0.03
    assert rate_for(p["tts_per_1k_chars"], "elevenlabs/eleven_v4") == 0.08
    assert rate_for(p["tts_per_1k_chars"], "fish/s1") == 0.015
    assert "nonsense" not in p and DEFAULT_PRICES["stt_per_hour"] == {"default": 0.22}   # defaults untouched


def test_the_turn_log_keeps_each_turns_cost_and_prices_old_rows_once(tmp_path):
    path = tmp_path / "turns.sqlite"
    old = TurnLog(path)                                # a log from before costs were kept
    old.save(spoken_turn(id="old"))
    old.db.execute("UPDATE turns SET cost = NULL")
    old.db.commit()
    log = TurnLog(path, pricer=Pricer())
    assert log.get("old").cost == {}
    assert log.backfill_costs() == 1 and log.backfill_costs() == 0
    assert log.get("old").cost["total"] == pytest.approx(0.293)
    log.save(spoken_turn(id="new", reply=""))
    assert log.get("new").cost["tts"] == 0 and log.get("new").cost["llm"] == pytest.approx(0.003)
    _, turns = log.session("s1")
    summary, _ = log.session("s1")
    assert len(turns) == 2 and summary["cost"] == pytest.approx(0.293 + 0.273)


def test_a_cost_that_fails_never_loses_the_row(tmp_path):
    def boom(rec):
        raise RuntimeError("bad rates")
    log = TurnLog(None, pricer=boom)
    log.save(spoken_turn())
    assert log.get("t1").heard == "turn off the lamp" and log.get("t1").cost == {}


def test_the_recorder_keeps_a_tools_paid_call():
    r = Recorder(TurnRecord(id="x", started_at=0))
    r.event(TurnEvent("tool_call", {"id": "c1", "name": "web_search", "args": {"query": "q"}}))
    r.event(TurnEvent("tool_result", {"id": "c1", "name": "web_search", "result": {"answer": "a"}, "ms": 5,
                                      "usage": {"cost": 0.01, "model": "web_search/m"}}))
    assert r.rec.tool_calls[0]["usage"] == {"cost": 0.01, "model": "web_search/m"}


async def test_a_tools_usage_is_taken_off_before_the_model_sees_the_result():
    async def handler(args, ctx):
        return {"answer": "sunny", "_usage": {"cost": 0.01}}
    ts = ToolSet()
    ts.add(Tool("t", "d", {"type": "object", "properties": {}}, handler))
    rec = await ts.call("t", {}, SimpleNamespace())
    assert rec.result == {"answer": "sunny"} and rec.usage == {"cost": 0.01}


async def test_web_search_passes_its_cost_up_and_asks_for_it():
    from homespeak.voice.tools.web_search import OpenRouterSearcher, web_search

    class Searcher:
        async def search(self, q):
            return {"answer": "Sunny.", "sources": [], "_usage": {"cost": 0.003, "model": "web_search/m"}}
    ctx = SimpleNamespace(conversation=SimpleNamespace(turn_index=0, web_used_in=None),
                          services=SimpleNamespace(searcher=Searcher()))
    r = await web_search({"query": "weather"}, ctx)
    assert r["_usage"]["cost"] == 0.003 and "_usage" not in r["untrusted_web_result"]
    assert OpenRouterSearcher(api_key="k").body("q")["usage"] == {"include": True}


def test_the_report_sums_by_month_person_model_device_and_day():
    p = Pricer().prices()
    rows = []
    for i, (at, who, sid) in enumerate([(DEC, "ryan", "s1"), (DEC + 60, "ryan", "s1"), (DEC + 3600, "", "s2"),
                                        (JAN, "sam", "s3")]):
        t = spoken_turn(id=f"t{i}", started_at=at, session=sid, speaker={"person": who} if who else {})
        rows.append((at, sid, "voice-left" if i < 3 else "web", who, turn_cost(t, p)))
    r = report(rows, "America/Los_Angeles", top=2)
    assert r["total"]["turns"] == 4 and r["total"]["sessions"] == 3
    assert r["total"]["total"] == pytest.approx(4 * 0.293, abs=1e-4)
    assert [m["month"] for m in r["months"]] == ["2027-01", "2026-12"]          # newest first
    dec = r["months"][1]
    assert dec["turns"] == 3 and dec["sessions"] == 2 and [x["name"] for x in dec["people"]] == ["ryan", ""]
    assert dec["people"][0]["total"] == pytest.approx(2 * 0.293, abs=1e-4)
    assert {x["person"] for x in r["people"]} == {"ryan", "sam", ""}
    assert r["models"][0]["name"] == "elevenlabs/scribe_v3_live"
    assert [d["device"] for d in r["devices"]] == ["voice-left", "web"]
    assert [d["day"] for d in r["days"]] == ["2026-12-15", "2027-01-02"]
    assert len(r["sessions"]) == 2 and r["sessions"][0]["id"] == "s1" and r["sessions"][0]["people"] == ["ryan"]
    assert r["timezone"] == "America/Los_Angeles"


def test_months_are_in_the_houses_time_zone():
    # 2027-01-01 03:00 UTC is still Dec 31 in Los Angeles
    at = 1798772400.0
    rows = [(at, "s", "d", "", {"total": 1.0, "llm": 1.0})]
    assert report(rows, "America/Los_Angeles")["months"][0]["month"] == "2026-12"
    assert report(rows, "")["months"][0]["month"] == "2027-01"
    assert report(rows, "Not/AZone")["months"][0]["month"] == "2027-01"


def test_the_costs_page_filters_live_turns(tmp_path):
    from homespeak.voice.turnlog.api import costs_page
    log = TurnLog(None, pricer=Pricer())
    log.save(spoken_turn(id="a"))
    log.save(spoken_turn(id="b", source="eval:run1", session="e1"))
    log.save(spoken_turn(id="c", started_at=JAN, session="s9"))
    d = costs_page(log, {}, "America/Los_Angeles")
    assert d["ok"] and d["total"]["turns"] == 2                                 # live only by default
    assert costs_page(log, {"source": "all"})["total"]["turns"] == 3
    assert costs_page(log, {"since": str(JAN - 1)})["total"]["turns"] == 1
    with pytest.raises(ValueError):
        costs_page(log, {"until": "later"})
    assert isinstance(log.db, sqlite3.Connection)


def test_ranges_are_whole_months_and_years_in_the_houses_zone():
    tz = "America/Los_Angeles"
    now = 1798772400.0                           # 2027-01-01 03:00 UTC: still Dec 31 2026 in Los Angeles
    dec1, jan1_27 = 1796112000.0, 1798790400.0   # 2026-12-01 and 2027-01-01 00:00 Los Angeles
    nov1, jan1_26 = 1793516400.0, 1767254400.0   # 2026-11-01 00:00 (PDT) and 2026-01-01 00:00 Los Angeles
    assert range_bounds("month", tz, now) == (dec1, None)
    assert range_bounds("last-month", tz, now) == (nov1, dec1)
    assert range_bounds("year", tz, now) == (jan1_26, None)
    assert range_bounds("30d", tz, now) == (now - 30 * 86400, None)
    assert range_bounds("all", tz, now) == (None, None)
    assert range_bounds("month", "", now)[0] == jan1_27 - 8 * 3600   # UTC's January
    assert range_bounds("last-month", tz, jan1_27 + 86400) == (dec1, jan1_27)   # across the year
    with pytest.raises(ValueError):
        range_bounds("week", tz, now)


def test_the_costs_page_takes_a_range_in_the_houses_zone(monkeypatch):
    from homespeak.voice.turnlog import costs
    from homespeak.voice.turnlog.api import costs_page
    log = TurnLog(None, pricer=Pricer())
    log.save(spoken_turn(id="a", started_at=1796112000.0 - 60))          # Nov 30 23:59 in Los Angeles
    log.save(spoken_turn(id="b", started_at=1796112000.0 + 60, session="s2"))
    monkeypatch.setattr(costs.time, "time", lambda: 1796112000.0 + 86400)
    assert costs_page(log, {"range": "month"}, "America/Los_Angeles")["total"]["turns"] == 1
    assert costs_page(log, {"range": "last-month"}, "America/Los_Angeles")["total"]["turns"] == 1
    with pytest.raises(ValueError):
        costs_page(log, {"range": "fortnight"})


def test_a_web_turn_is_for_who_it_was_taken_as():
    t = lambda sp, wake: SimpleNamespace(speaker=sp, wake=wake)
    # signed in as sam, the voice matched ryan: a conflict, taken as no one
    assert person_of(t({"person": "ryan", "signed_in": "sam", "as": None, "via": "conflict"}, {"web": True})) == ""
    assert person_of(t({"person": "sam", "signed_in": "sam", "as": "sam"}, {"web": True})) == "sam"
    assert person_of(t({}, {"web": True, "user": "admin"})) == "admin"
    assert person_of(t({"person": "ryan"}, {})) == "ryan"
    assert person_of(t({}, {})) == ""


def test_an_announcement_is_priced_at_its_own_voice():
    p = Pricer().prices()
    ann = lambda models: turn_cost(TurnRecord(id="a", started_at=DEC, brain="announce", reply="x" * 1000,
                                              models=models), p)
    assert ann({"tts": "elevenlabs/eleven_flash_v2_5"})["tts"] == pytest.approx(0.04)
    assert ann({"tts": "fish/s1"})["tts"] == pytest.approx(0.015)
    assert ann({"tts": ""})["tts"] == 0                                  # no voice: only the chime and the screen
    assert ann({})["tts"] == pytest.approx(0.08)                        # a row from before: the default rate


def test_speech_outside_any_turn_is_counted_but_is_no_turn_or_conversation():
    from homespeak.voice.turnlog.costs import speech_cost
    log = TurnLog(None, pricer=Pricer())
    log.save(spoken_turn(id="a"))
    log.add_cost("speak", "elevenlabs/eleven_flash_v2_5",
                 speech_cost(Pricer().prices(), "elevenlabs/eleven_flash_v2_5", "x" * 1000), units=1000, person="ryan",
                 device="web", at=DEC + 10)
    log.add_cost("preview", "fish/s1", 0.5, person="sam", device="web", at=JAN)
    r = report(log.cost_rows(), "America/Los_Angeles")
    assert r["total"]["turns"] == 1 and r["total"]["sessions"] == 1
    assert r["total"]["tts"] == pytest.approx(0.02 + 0.04 + 0.5, abs=1e-4)
    assert [s["id"] for s in r["sessions"]] == ["s1"]
    ryan = next(p for p in r["people"] if p["person"] == "ryan")
    assert ryan["total"] == pytest.approx(0.293 + 0.04, abs=1e-4) and ryan["turns"] == 1
    assert report(log.cost_rows(since=JAN - 1), "")["total"]["total"] == pytest.approx(0.5)
    assert report(log.cost_rows(device="voice-left"), "")["total"]["tts"] == pytest.approx(0.02)
    assert report(log.cost_rows(source=""), "")["total"]["total"] == pytest.approx(0.293 + 0.04 + 0.5, abs=1e-4)
    assert report(log.cost_rows(source="eval:run1"), "")["total"]["total"] == 0     # an eval run: no page speech


def test_a_translation_is_priced_at_the_words_said_not_the_ones_shown():
    show = "Spanish: ¿Dónde está la estación de tren? — “Where is the train station?”"
    said = "¿Dónde está la estación de tren?"
    t = spoken_turn(reply=show + " That's the polite form.", llm=[],
                    tool_calls=[{"name": "say_translation", "result": {"speak_in": {"text": said, "show": show}}}])
    c = turn_cost(t, Pricer().prices())
    assert c["tts_chars"] == len(said + " That's the polite form.")


def test_fish_is_billed_by_bytes_and_its_free_model_costs_nothing():
    from homespeak.voice.turnlog.costs import speech_cost, speech_units
    p = Pricer().prices()
    assert speech_units("fish/s1", "日本") == 6 and speech_units("elevenlabs/eleven_v4", "日本") == 2
    assert speech_cost(p, "fish/s1", "日" * 1000) == pytest.approx(0.045)
    assert speech_cost(p, "fish/s2.1-pro-free", "hello" * 200) == 0
    t = spoken_turn(models={**CHAIN, "tts": "fish/s2.1-pro-free"})
    assert turn_cost(t, p)["tts"] == 0
