# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""What the turns cost and whom they are for (#141): each turn meters its speech, is priced and charged to a person,
rows from before the meter are priced once from what they hold, and the Reports pages sum it all."""
import json
import sqlite3

import pytest

from homespeak.voice.brains.base import Turn
from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.brains.llm import LLMEvent
from homespeak.voice.config import ConfigError, load_config
from homespeak.voice.speech.base import tts_usage
from homespeak.voice.speech.elevenlabs import ElevenLabsTTS
from homespeak.voice.speech.fake import FakeSTT, FakeTTS
from homespeak.voice.turnlog import api as turns_api
from homespeak.voice.turnlog.cost import Prices, turn_cost, user_of
from homespeak.voice.turnlog.store import Recorder, TurnLog, TurnRecord, metered_usage
from test_chain_and_hub import DONE, ScriptedLLM, text
from test_conversations import connect, make_hub  # noqa: F401 - the fixture

DEC_1 = 1_796_083_200.0     # 2026-12-01 00:00 UTC
NOV_15 = DEC_1 - 16 * 86400


def rec(**kw):
    d = {"id": "t", "started_at": DEC_1 + 3600, "device": "voice-left", "session": "s-1", "status": "ok"}
    d.update(kw)
    return TurnRecord(**d)


# ---------------------------------------------------------------- pricing one turn
def test_a_turn_costs_its_model_calls_its_speech_to_text_with_keyterms_and_its_speech():
    r = rec(models={"llm": "anthropic/claude-haiku-4.5", "stt": "elevenlabs/scribe_v3_live",
                    "tts": "elevenlabs/eleven_flash_v2_5"},
            llm=[{"usage": {"prompt_tokens": 900, "cost": 0.0012}}, {"usage": {"cost": 0.0003}}],
            usage={"metered": True, "stt": [{"model": "elevenlabs/scribe_v3_live", "seconds": 360, "keyterms": True}],
                   "tts": [{"model": "elevenlabs/eleven_flash_v2_5", "chars": 2000}]})
    c = turn_cost(r, Prices())
    assert c["parts"]["llm"] == pytest.approx(0.0015)
    assert c["parts"]["stt"] == pytest.approx(0.22 / 10)              # 6 minutes at $0.22 an hour
    assert c["parts"]["keyterms"] == pytest.approx(0.05 / 10)         # the premium on all of it
    assert c["parts"]["tts"] == pytest.approx(0.08)                   # 2,000 characters at $0.04 per 1,000
    assert c["usd"] == pytest.approx(0.0015 + 0.022 + 0.005 + 0.08)
    assert c["models"]["anthropic/claude-haiku-4.5"] == pytest.approx(0.0015)
    assert c["models"]["elevenlabs/scribe_v3_live"] == pytest.approx(0.027)
    assert c["estimated"] == [] and c["unknown"] == [] and c["unpriced"] == []


def test_a_call_with_tokens_but_no_price_is_named_and_voice_yaml_can_set_prices():
    r = rec(models={"realtime": "openrouter/gpt-realtime"}, brain="realtime", llm=[{"usage": {"total_tokens": 50}}],
            usage={"metered": True, "stt": [], "tts": [{"model": "elevenlabs/eleven_v3", "chars": 1000}]})
    c = turn_cost(r, Prices())
    assert c["unpriced"] == ["openrouter/gpt-realtime"] and c["parts"]["tts"] == pytest.approx(0.08)
    p = Prices.from_config({"tts_per_1k_chars": {"elevenlabs/eleven_v3": 0.3}})
    assert turn_cost(r, p)["parts"]["tts"] == pytest.approx(0.3)
    assert p.price("tts_per_1k_chars", "elevenlabs/eleven_flash_v2_5") == 0.04      # the rest stay
    with pytest.raises(ValueError):
        Prices.from_config({"tts_per_1k_chars": {"x": "cheap"}})
    with pytest.raises(ValueError):
        Prices.from_config({"per_minute": {}})


def test_voice_yaml_costs_block_is_checked(tmp_path):
    p = tmp_path / "voice.yaml"
    p.write_text("brain: b\nbrains:\n  b: {kind: chain, llm: {model: x}}\ncosts: {stt_per_hour: {x: lots}}\n")
    with pytest.raises(ConfigError, match="costs"):
        load_config(p, env={})


def test_whom_a_turn_is_charged_to():
    assert user_of(rec(speaker={"person": "ryan", "score": 0.7})) == "ryan"
    assert user_of(rec(speaker={"reason": "unsure", "best": "ryan"})) == ""               # a guess isn't a person
    web = dict(device="web", wake={"web": True, "user": "admin"})
    assert user_of(rec(**web, speaker={"signed_in": "sam", "as": "sam", "via": "sign-in"})) == "sam"
    assert user_of(rec(**web, speaker={"signed_in": "sam", "as": None, "via": "conflict", "person": "ryan"})) == "sam"
    assert user_of(rec(**web)) == "admin"                                    # a sign-in that is no person: itself


def test_tts_usage_names_the_model_a_line_goes_to():
    el = ElevenLabsTTS(voice="v", model="eleven_flash_v2_5")
    assert tts_usage(el, "Hello there.") == {"model": "elevenlabs/eleven_flash_v2_5", "chars": 12}
    assert tts_usage(ElevenLabsTTS(voice="v", model="eleven_turbo_v2"), "hola", "es")["model"] == \
        "elevenlabs/eleven_flash_v2_5"                          # an English-only model: the line goes to Flash
    assert tts_usage(FakeTTS(), "hi") == {"model": "fake-tts", "chars": 2}


# ---------------------------------------------------------------- metering as the turn goes
async def test_the_chain_brain_meters_its_speech_to_text_and_speech(toolset, ctx):
    stt = FakeSTT("hi there")
    stt.name, stt.keyterms = "elevenlabs/scribe_v3_live", ["ocean noise"]
    tts = FakeTTS()
    tts.name = "elevenlabs/eleven_flash_v2_5"
    brain = ChainBrain("test", "S", ScriptedLLM([[text("Hello. How are you?"), LLMEvent("done", usage={"cost": 0.001})]]),
                       stt, tts)
    log = TurnLog(None)
    r = rec(models=brain.models)
    recorder = Recorder(r, log=log)

    async def audio():
        for _ in range(50):                  # one second of 16 kHz PCM16
            yield b"\0" * 640

    await brain.run_turn(Turn(id="t", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=recorder, audio_in=audio()))
    log.save(recorder.finish())
    got = log.get("t")
    assert got.usage["metered"] is True
    assert got.usage["stt"] == [{"model": "elevenlabs/scribe_v3_live", "seconds": 1.0, "keyterms": True}]
    # the two sentences go in one request or two (joined by a space when together): every character is counted
    assert sum(t["chars"] for t in got.usage["tts"]) in (len("Hello. How are you?"), len("Hello.How are you?"))
    assert got.cost["parts"]["llm"] == pytest.approx(0.001)
    assert got.cost["parts"]["keyterms"] == pytest.approx(0.05 / 3600, rel=1e-4)
    assert got.cost_usd == pytest.approx(got.cost["usd"]) and got.cost["estimated"] == []


async def test_an_announcement_meters_what_it_said(make_hub):    # noqa: F811
    hub = make_hub([])
    sat, link = await connect(hub)
    await hub.speak_unprompted(sat, "Reminder: bins.")
    r = hub.turnlog.recent(1)[0]
    assert r.usage == {"metered": True, "stt": [], "tts": [{"model": "fake-tts", "chars": len("Reminder: bins.")}]}
    assert r.cost["estimated"] == [] and r.cost_usd == 0


# ---------------------------------------------------------------- rows from before the meter
def _old_db(path):
    """A turn log as it was before the cost columns."""
    from homespeak.voice.turnlog import store
    cols = [c for c in store.COLUMNS if c not in ("usage", "user", "cost", "cost_usd")]
    db = sqlite3.connect(path)
    db.execute(f"CREATE TABLE turns (id TEXT PRIMARY KEY, {', '.join(c + ' TEXT' for c in cols[1:])})")

    def put(**kw):
        row = {c: "" for c in cols}
        row.update({k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in kw.items()})
        db.execute(f"INSERT INTO turns ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                   [row[c] for c in cols])
    put(id="o1", started_at=NOV_15, source="live", device="voice-left", session="s-o", status="ok",
        brain="chain", heard="turn off the lamp", reply="Done." * 10, speaker={"person": "ryan"},
        models={"llm": "m", "stt": "elevenlabs/scribe_v3_live", "tts": "elevenlabs/eleven_flash_v2_5"},
        llm=[{"usage": {"cost": 0.002}}], latency={"listen_to_end_of_speech": 3000, "stt_final": 600})
    put(id="o2", started_at=NOV_15 + 60, source="live", device="web", session="s-w", status="ok", brain="chain",
        heard="hi", reply="Hello!", wake={"web": True, "user": "admin", "mic": False},
        models={"llm": "m", "stt": "elevenlabs/scribe_v3_live", "tts": "elevenlabs/eleven_flash_v2_5"},
        llm=[{"usage": {"cost": 0.001}}])
    db.commit()
    db.close()


def test_old_rows_are_priced_once_from_what_they_hold_and_say_what_is_estimated(tmp_path):
    path = tmp_path / "turns.sqlite"
    _old_db(path)
    log = TurnLog(path)
    o1, o2 = log.get("o1"), log.get("o2")
    assert o1.user == "ryan" and o2.user == "admin"
    assert o1.cost["parts"]["llm"] == pytest.approx(0.002)
    assert o1.cost["parts"]["stt"] == pytest.approx(0.22 * 3.6 / 3600)            # listened 3.6 s
    assert o1.cost["parts"]["tts"] == pytest.approx(0.04 * 50 / 1000)             # the reply's 50 characters
    assert o1.cost["estimated"] == ["stt", "tts"] and "keyterms" in o1.cost["unknown"]
    # a typed web turn: no speech either way, so nothing is estimated
    assert o2.cost["usd"] == pytest.approx(0.001) and o2.cost["estimated"] == []
    # opening it again doesn't price it again; a new price list does
    log.db.execute("UPDATE turns SET cost_usd = 99 WHERE id = 'o1'")
    log.db.commit()
    assert TurnLog(path).get("o1").cost_usd == 99
    again = TurnLog(path, prices=Prices.from_config({"stt_per_hour": {"elevenlabs/scribe_v3_live": 3.6}}))
    assert again.get("o1").cost["parts"]["stt"] == pytest.approx(3.6 * 3.6 / 3600)


# ---------------------------------------------------------------- the reports
def _seeded():
    log = TurnLog(None)

    def put(tid, at, session, person, cost, device="voice-left", source="live"):
        r = rec(id=tid, started_at=at, session=session, device=device, source=source,
                speaker={"person": person} if person else {}, models={"llm": "m"}, llm=[{"usage": {"cost": cost}}],
                usage=metered_usage())
        log.save(r)
    put("a1", NOV_15, "s-a", "ryan", 0.01)
    put("a2", NOV_15 + 30, "s-a", "", 0.02)
    put("b1", DEC_1 + 100, "s-b", "sam", 0.04)
    put("c1", DEC_1 + 200, "s-c", "ryan", 0.10)
    put("e1", DEC_1 + 300, "s-e", "ryan", 5.0, source="eval:x")         # evals aren't the house's
    return log


def test_the_cost_report_sums_per_person_and_month_in_the_house_time_zone():
    log = _seeded()
    d = turns_api.cost_page(log, {}, "UTC")
    assert d["total"]["usd"] == pytest.approx(0.17) and d["total"]["sessions"] == 3 and d["total"]["turns"] == 4
    assert [(u["user"], round(u["usd"], 4)) for u in d["users"]] == [("ryan", 0.11), ("sam", 0.04), ("", 0.02)]
    assert [m["month"] for m in d["months"]] == ["2026-12", "2026-11"]
    nov = d["months"][1]
    assert nov["usd"] == pytest.approx(0.03) and {u["user"] for u in nov["users"]} == {"ryan", ""}
    assert nov["models"] == [{"model": "m", "usd": 0.03}]
    assert sorted(d["people"]) == ["", "ryan", "sam"]
    # Dec 1 00:01 UTC is still November in Los Angeles
    la = turns_api.cost_page(log, {}, "America/Los_Angeles")
    assert [m["month"] for m in la["months"]] == ["2026-11"]
    one = turns_api.cost_page(log, {"since": str(DEC_1), "user": "ryan"}, "UTC")
    assert one["total"]["usd"] == pytest.approx(0.10)
    with pytest.raises(ValueError):
        turns_api.cost_page(log, {"since": "soon"}, "UTC")


def test_the_conversations_by_cost_and_whom():
    log = _seeded()
    d = turns_api.cost_sessions_page(log, {"sort": "cost"})
    assert [s["id"] for s in d["sessions"]] == ["s-c", "s-b", "s-a"] and d["total"] == 3
    a = d["sessions"][2]
    assert a["users"] == ["ryan"] and a["unattributed"] and a["turns"] == 2 and a["usd"] == pytest.approx(0.03)
    assert [s["id"] for s in turns_api.cost_sessions_page(log, {})["sessions"]] == ["s-c", "s-b", "s-a"]
    assert [s["id"] for s in turns_api.cost_sessions_page(log, {"user": "sam"})["sessions"]] == ["s-b"]
    unknown = turns_api.cost_sessions_page(log, {"user": ""})["sessions"]
    assert [s["id"] for s in unknown] == ["s-a"]
    # only that person's turns in a shared conversation: the rows add up to their total
    assert unknown[0]["usd"] == pytest.approx(0.02) and unknown[0]["turns"] == 1 and unknown[0]["users"] == []
    ryan = turns_api.cost_sessions_page(log, {"user": "ryan"})["sessions"]
    assert {s["id"]: round(s["usd"], 4) for s in ryan} == {"s-c": 0.10, "s-a": 0.01}
    page = turns_api.cost_sessions_page(log, {"limit": "2"})
    assert len(page["sessions"]) == 2 and page["next_offset"] == 2
    summary = turns_api.sessions_page(log, {})["sessions"]
    assert next(s for s in summary if s["id"] == "s-a")["usd"] == pytest.approx(0.03)


async def test_a_fish_voice_that_falls_back_is_billed_as_the_voice_that_spoke(monkeypatch, toolset, ctx):
    from homespeak.voice.speech.fish import FishTTS
    monkeypatch.delenv("FISH_AUDIO_API_KEY", raising=False)
    monkeypatch.delenv("FISH_AUDIO_TOKEN", raising=False)
    monkeypatch.setattr("homespeak.voice.speech.fish.key", lambda name: "")
    fallback = FakeTTS()
    fallback.name = "elevenlabs/eleven_flash_v2_5"
    fish = FishTTS("v", model="s2-pro", fallback=fallback)
    meter = {}
    assert [c async for c in fish.synthesize("hi", meter=meter)]
    assert meter == {"model": "elevenlabs/eleven_flash_v2_5"}
    # through the chain brain: the turn's meter names the fallback, not Fish
    brain = ChainBrain("test", "S", ScriptedLLM([[text("Hello there."), DONE]]), None, fish)
    log = TurnLog(None)
    recorder = Recorder(rec(), log=log)
    await brain.run_turn(Turn(id="t", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=recorder, text="hi"))
    assert recorder.rec.usage["tts"] == [{"model": "elevenlabs/eleven_flash_v2_5", "chars": len("Hello there.")}]


def test_fish_free_model_costs_nothing():
    p = Prices()
    assert p.price("tts_per_1k_chars", "fish/s2.1-pro-free") == 0.0
    assert p.price("tts_per_1k_chars", "fish/s2-pro") == 0.015


# ---------------------------------------------------------------- calls outside the model and the turn (Codex on #145)
def test_a_web_searchs_own_model_call_is_in_the_turns_cost():
    from types import SimpleNamespace  # noqa: F401
    from homespeak.voice.brains.base import TurnEvent
    r = Recorder(rec(models={"llm": "m"}, llm=[{"usage": {"cost": 0.002}}]))
    r.event(TurnEvent("tool_call", {"id": "c1", "name": "web_search", "args": {"query": "q"}}))
    r.event(TurnEvent("tool_result", {"id": "c1", "name": "web_search", "result": {"answer": "a"}, "ms": 5,
                                      "usage": {"cost": 0.004, "model": "web_search/m2"}}))
    t = r.finish()
    assert t.usage["calls"] == [{"cost": 0.004, "model": "web_search/m2", "tool": "web_search"}]
    c = turn_cost(t, Prices())
    assert c["parts"]["llm"] == pytest.approx(0.006) and c["models"]["web_search/m2"] == pytest.approx(0.004)


async def test_a_tools_usage_is_taken_off_before_the_model_sees_the_result():
    from types import SimpleNamespace
    from homespeak.voice.tools.base import Tool, ToolSet

    async def handler(args, ctx):
        return {"answer": "sunny", "_usage": {"cost": 0.01}}
    ts = ToolSet()
    ts.add(Tool("t", "d", {"type": "object", "properties": {}}, handler))
    got = await ts.call("t", {}, SimpleNamespace())
    assert got.result == {"answer": "sunny"} and got.usage == {"cost": 0.01}


async def test_web_search_passes_its_cost_up_and_asks_for_it():
    from types import SimpleNamespace
    from homespeak.voice.tools.web_search import OpenRouterSearcher, web_search

    class Searcher:
        async def search(self, q):
            return {"answer": "Sunny.", "sources": [], "_usage": {"cost": 0.003, "model": "web_search/m"}}
    ctx = SimpleNamespace(conversation=SimpleNamespace(turn_index=0, web_used_in=None),
                          services=SimpleNamespace(searcher=Searcher()))
    r = await web_search({"query": "weather"}, ctx)
    assert r["_usage"]["cost"] == 0.003 and "_usage" not in r["untrusted_web_result"]
    assert OpenRouterSearcher(api_key="k").body("q")["usage"] == {"include": True}


def test_speech_the_page_asks_for_is_counted_but_is_no_turn_or_conversation():
    log = _seeded()
    log.add_speech_spend("speak", [{"model": "elevenlabs/eleven_flash_v2_5", "chars": 1000}], "ryan", at=DEC_1 + 400)
    log.add_speech_spend("preview", [{"model": "fish/s1", "chars": 2000}], "sam", at=DEC_1 + 500)
    log.add_speech_spend("speak", [], "ryan")                          # nothing said: nothing kept
    d = turns_api.cost_page(log, {}, "UTC")
    assert d["total"]["usd"] == pytest.approx(0.17 + 0.04 + 0.03) and d["total"]["turns"] == 4
    assert d["total"]["sessions"] == 3 and d["total"]["parts"]["tts"] == pytest.approx(0.07)
    assert {u["user"]: round(u["usd"], 4) for u in d["users"]}["ryan"] == pytest.approx(0.15)
    assert turns_api.cost_page(log, {"user": "sam"}, "UTC")["total"]["usd"] == pytest.approx(0.07)
    assert turns_api.cost_page(log, {"until": str(DEC_1)}, "UTC")["total"]["usd"] == pytest.approx(0.03)
    assert turns_api.cost_page(log, {"source": "eval:x"}, "UTC")["total"]["usd"] == pytest.approx(5.0)
    # the conversations by cost aren't changed by it
    assert turns_api.cost_sessions_page(log, {})["total"] == 3


def test_ranges_are_worked_out_in_the_houses_zone():
    from zoneinfo import ZoneInfo
    from homespeak.voice.turnlog.cost import range_bounds
    la = ZoneInfo("America/Los_Angeles")
    now = 1798772400.0                           # 2027-01-01 03:00 UTC: still Dec 31 2026 in Los Angeles
    dec1, jan1_27 = 1796112000.0, 1798790400.0   # 2026-12-01 and 2027-01-01 00:00 Los Angeles
    nov1, jan1_26 = 1793516400.0, 1767254400.0   # 2026-11-01 00:00 (PDT) and 2026-01-01 00:00 Los Angeles
    assert range_bounds("month", la, now) == (dec1, None)
    assert range_bounds("last-month", la, now) == (nov1, dec1)
    assert range_bounds("year", la, now) == (jan1_26, None)
    assert range_bounds("7d", la, now) == (now - 7 * 86400, None)
    assert range_bounds("all", la, now) == (None, None)
    assert range_bounds("last-month", la, jan1_27 + 86400) == (dec1, jan1_27)   # across the year
    with pytest.raises(ValueError):
        range_bounds("week", la, now)
    log = _seeded()                              # Nov 15 and Dec 1 (UTC) turns
    d = turns_api.cost_page(log, {"range": "all"}, "UTC")
    assert d["total"]["turns"] == 4
    with pytest.raises(ValueError):
        turns_api.cost_sessions_page(log, {"range": "fortnight"}, "UTC")
