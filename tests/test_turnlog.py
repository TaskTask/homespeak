# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
import json
import sqlite3
import time

import pytest

from homespeak.voice.brains.base import TurnEvent
from homespeak.voice.turnlog.store import (
    Recorder, TurnLog, TurnRecord, new_session_id, outcome, page_args, parse_filters, session_summary)


def test_recorder_latencies_and_save(tmp_path):
    rec = TurnRecord(id="t1", started_at=time.time(), device="voice-left")
    r = Recorder(rec, t0=100.0)
    for ev in [TurnEvent("heard_partial", {"text": "turn"}, t=100.5), TurnEvent("end_of_speech", t=101.0),
               TurnEvent("heard_final", {"text": "turn off"}, t=101.2), TurnEvent("llm_request", t=101.2),
               TurnEvent("tool_call", {"id": "a", "name": "ha_control", "args": {"x": 1}}, t=101.6),
               TurnEvent("tool_result", {"id": "a", "name": "ha_control", "result": {"ok": True}, "ms": 40}, t=101.65),
               TurnEvent("reply_text", {"delta": "Done."}, t=101.9),
               TurnEvent("reply_audio", audio=b"\0" * 640, t=102.0),
               TurnEvent("reply_done", {"text": "Done."}, t=102.3)]:
        r.event(ev)
    r.add_mic(b"\1\0" * 320)
    out = r.finish()
    assert out.latency == {"listen_to_end_of_speech": 1000.0, "stt_final": 200.0, "llm_first": 400.0,
                           "end_of_speech_to_action": 650.0, "end_of_speech_to_audio": 1000.0,
                           "end_of_speech_to_text": 900.0, "end_of_speech_to_done": 1300.0}
    assert out.tool_calls == [{"id": "a", "name": "ha_control", "args": {"x": 1}, "result": {"ok": True}, "ms": 40}]
    log = TurnLog(tmp_path / "t.sqlite", tmp_path / "audio")
    log.save(out, bytes(r.mic), bytes(r.spk))
    got = log.get("t1")
    assert got.heard == "turn off" and got.reply == "Done." and got.audio_in == "t1.in.wav"
    assert (tmp_path / "audio" / "t1.out.wav").exists()
    log.rate("t1", -1, "wrong lamp")
    assert (log.get("t1").rating, log.get("t1").note) == (-1, "wrong lamp")
    assert log.export_jsonl(tmp_path / "x.jsonl") == 1


def test_purge_keeps_promoted(tmp_path):
    log = TurnLog(tmp_path / "t.sqlite", tmp_path / "audio")
    old = time.time() - 20 * 86400
    for tid in ("old", "kept", "new"):
        log.save(TurnRecord(id=tid, started_at=old if tid != "new" else time.time()), b"\0" * 64, b"")
    log.promote("kept")
    assert log.purge_audio(14) == 1
    assert log.get("old").audio_in == "" and log.get("kept").audio_in == "kept.in.wav"
    assert (tmp_path / "audio" / "new.in.wav").exists()


# ---------------------------------------------------------------- written as it goes, sessions, filters (item 270)


def test_the_row_is_there_from_the_start_and_kept_up_as_it_goes(tmp_path):
    log = TurnLog(tmp_path / "t.sqlite", tmp_path / "audio")
    rec = TurnRecord(id="t1", started_at=time.time(), device="voice-left", session="s-1")
    r = Recorder(rec, log=log)
    got = log.get("t1")
    assert got.status == "in_progress" and got.session == "s-1" and got.updated_at > 0
    r.event(TurnEvent("heard_partial", {"text": "turn"}))
    assert log.get("t1").partials == ["turn"]                    # the first partial is written at once
    r.event(TurnEvent("heard_partial", {"text": "turn of"}))
    assert log.get("t1").partials == ["turn"]                    # then at most once a second
    r.event(TurnEvent("heard_final", {"text": "turn off"}))
    assert log.get("t1").heard == "turn off" and log.get("t1").partials == ["turn", "turn of"]
    r.event(TurnEvent("tool_call", {"id": "a", "name": "ha_control", "args": {"x": 1}}))
    assert log.get("t1").tool_calls == [{"id": "a", "name": "ha_control", "args": {"x": 1}}]
    log.rate("t1", 1, "good")                                    # rated on the page while it runs
    r.event(TurnEvent("tool_result", {"id": "a", "name": "ha_control", "result": {"ok": True}, "ms": 5}))
    r.event(TurnEvent("reply_done", {"text": "Done."}))
    mid = log.get("t1")
    assert mid.status == "in_progress" and mid.reply == "Done." and mid.tool_calls[0]["result"] == {"ok": True}
    log.save(r.finish(), b"\0" * 64, b"")
    end = log.get("t1")
    assert end.status == "ok" and end.audio_in == "t1.in.wav" and (end.rating, end.note) == (1, "good")


def test_a_stopped_server_leaves_rows_marked_interrupted(tmp_path):
    log = TurnLog(tmp_path / "t.sqlite")
    Recorder(TurnRecord(id="t1", started_at=time.time(), heard="what time"), log=log)
    log.save(TurnRecord(id="t2", started_at=time.time(), heard="hi", reply="Hello."))
    again = TurnLog(tmp_path / "t.sqlite")
    assert again.mark_interrupted() == 1
    assert (again.get("t1").status, again.get("t1").ended) == ("interrupted", "server_stopped")
    assert again.get("t2").status == "ok"
    assert again.mark_interrupted() == 0


def test_outcomes():
    def o(**kw):
        return outcome(TurnRecord(id="x", started_at=0, **kw))
    assert o(heard="hi", reply="Hello.") == "ok"
    assert o(heard="lamp off", tool_calls=[{"name": "ha_control"}]) == "ok"
    assert o(heard="hmm") == "no_reply"
    assert o() == "no_speech" and o(error="no speech") == "no_speech"
    assert o(heard="hi", error="RuntimeError: boom") == "error"
    assert o(heard="hi", error="cancelled", ended="disconnected") == "ended"
    assert o(heard="hi", error="cancelled", ended="cancelled (screen)") == "cancelled"
    assert o(error="cancelled") == "cancelled"
    assert o(reply="Your pasta timer is done.", brain="announce") == "announce"
    assert o(wake={"verify": {"passed": False, "mode": "enforce"}}) == "false_wake"
    assert o(heard="hi", reply="Hey.", wake={"verify": {"passed": False, "mode": "log"}}) == "ok"


def _old_log(path):
    """A turn log from before sessions and statuses."""
    old = ["id", "started_at", "source", "device", "room", "brain", "models", "prompt_hash", "entities_hash",
           "toolset_version", "fw", "heard", "partials", "reply", "tool_calls", "llm", "latency", "audio_in",
           "audio_out", "error", "rating", "note", "promoted", "wake", "speaker"]
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE turns (id TEXT PRIMARY KEY, " + ", ".join(
        f"{c} {'REAL' if c in ('started_at', 'rating', 'promoted') else 'TEXT'}" for c in old[1:]) + ")")
    rows = [("a1", 1000, "voice-left", "hi", "Hello.", {}), ("a2", 1060, "voice-left", "and?", "", {"exchange": 1}),
            ("a3", 1300, "voice-left", "", "", {}),                   # 240 s later: a new conversation
            ("b1", 1010, "voice-right", "time", "Noon.", {}),
            ("w1", 1000, "web", "hi", "Hi.", {"web": True, "conversation": "c1"}),
            ("w2", 2000, "web", "more", "Sure.", {"web": True, "conversation": "c1"}),     # 1000 s: same chat
            ("w3", 2001, "web", "other", "Yes.", {"web": True, "conversation": "c2"})]
    for tid, at, dev, heard, reply, wake in rows:
        db.execute("INSERT INTO turns (id, started_at, source, device, heard, reply, error, wake, rating, promoted, "
                   "tool_calls, partials) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (tid, at, "live", dev, heard, reply, "", json.dumps(wake), 0, 0, "[]", "[]"))
    db.commit()
    db.close()


def test_old_rows_are_grouped_into_sessions_by_device_and_gap(tmp_path):
    _old_log(tmp_path / "t.sqlite")
    log = TurnLog(tmp_path / "t.sqlite")
    s = {t: log.get(t).session for t in ("a1", "a2", "a3", "b1", "w1", "w2", "w3")}
    assert s["a1"] == s["a2"] == "m-a1" and s["a3"] == "m-a3" and s["b1"] == "m-b1"
    assert s["w1"] == s["w2"] == "m-w1" and s["w3"] == "m-w3"
    assert log.get("a2").status == "no_reply" and log.get("a3").status == "no_speech" and log.get("a1").status == "ok"
    sessions, total = log.sessions()
    assert total == 5 and {x["id"] for x in sessions} == {"m-a1", "m-a3", "m-b1", "m-w1", "m-w3"}
    a = next(x for x in sessions if x["id"] == "m-a1")
    assert a["turns"] == 2 and a["statuses"] == {"ok": 1, "no_reply": 1} and a["problems"] == 1
    assert a["first_heard"] == "hi" and a["last_reply"] == "Hello."
    TurnLog(tmp_path / "t.sqlite")                        # opening it again changes nothing
    assert log.get("a2").session == "m-a1"


def test_filters_paging_and_search(tmp_path):
    log = TurnLog(tmp_path / "t.sqlite")
    for i in range(30):
        log.save(TurnRecord(id=f"t{i:02}", started_at=1000 + i, device="voice-left" if i % 2 else "voice-right",
                            room="bedroom" if i % 2 else "office", session=f"s{i // 3}", heard=f"say {i}",
                            reply="" if i % 5 == 0 else "ok", tool_calls=[{"name": "web_search", "args": {"q": "50%_off"}}]
                            if i == 7 else []))
    log.save(TurnRecord(id="e1", started_at=1100, source="eval", heard="eval"))
    assert log.count() == 30 and log.count(source="") == 31
    page = log.query(limit=10, offset=10)
    assert [t.id for t in page] == [f"t{i:02}" for i in range(19, 9, -1)]
    assert {t.device for t in log.query(limit=100, device="voice-left")} == {"voice-left"}
    assert log.count(room="office") == 15
    assert log.count(since=1010, until=1020) == 10
    assert sorted(t.id for t in log.query(limit=100, status="no_reply")) == ["t00", "t05", "t10", "t15", "t20", "t25"]
    assert log.count(status="problems") == 6 and log.count(status="ok,no_reply") == 30
    assert [t.id for t in log.query(q="50%_off")] == ["t07"]           # % and _ are literal
    assert log.count(q="say 1") == 11
    assert [t.id for t in log.query(session="s3")] == ["t11", "t10", "t09"]
    sessions, total = log.sessions(limit=2, device="voice-left")
    assert total == 10 and [s["id"] for s in sessions] == ["s9", "s8"]
    assert sessions[0]["turns"] == 3                    # all its turns, not only voice-left's
    summary, turns = log.session("s0")
    assert summary["turns"] == 3 and [t.id for t in turns] == ["t00", "t01", "t02"]
    assert log.session("nope") == (None, [])
    assert log.export_jsonl(tmp_path / "x.jsonl", device="voice-right") == 15
    lines = (tmp_path / "x.jsonl").read_text().splitlines()
    assert json.loads(lines[0])["id"] == "t00" and json.loads(lines[-1])["id"] == "t28"


def test_query_string_filters():
    f = parse_filters({"device": "voice-left", "since": "100", "status": "problems", "q": " lamp ", "source": "all"})
    assert f == {"device": "voice-left", "since": 100.0, "status": "problems", "q": "lamp", "source": ""}
    assert parse_filters({})["source"] == "live" and parse_filters({"outcome": "error"})["status"] == "error"
    assert page_args({"limit": "5000", "offset": "-3"}) == (1000, 0) and page_args({}) == (50, 0)
    with pytest.raises(ValueError):
        parse_filters({"since": "yesterday"})
    with pytest.raises(ValueError):
        page_args({"limit": "lots"})


def test_conversation_history_is_kept_to_resume_within_its_window(tmp_path):
    log = TurnLog(tmp_path / "t.sqlite")
    hist = [{"role": "user", "text": "which lamp?"}, {"role": "assistant", "text": "The left one."}]
    log.save_conversation("voice-left", "s-1", "voice-left", 1000.0, hist, now=1000.0)
    again = TurnLog(tmp_path / "t.sqlite")
    got = again.load_conversation("voice-left", 90, now=1080.0)
    assert got["session"] == "s-1" and got["history"] == hist and got["started_at"] == 1000.0
    assert again.load_conversation("voice-left", 90, now=1091.0) is None       # past its window: a new one
    assert again.load_conversation("voice-right", 90, now=1000.0) is None
    assert again.prune_conversations(3600, now=1000.0 + 3601) == 1
    assert again.load_conversation("voice-left", 1e9, now=1000.0) is None


def test_timer_events_are_kept_newest_first(tmp_path):
    log = TurnLog(tmp_path / "t.sqlite")
    for i, ev in enumerate(("created", "rang", "stopped")):
        log.timer_event({"at": 100 + i, "kind": "timer", "item": "abc", "device": "voice-left", "event": ev,
                         "name": "pasta timer", "detail": {"duration_s": 60}})
    log.timer_event({"at": 200, "kind": "reminder", "item": "r1", "device": "voice-right", "event": "created",
                     "name": "bins", "detail": {}})
    evs, total = log.timer_events(device="voice-left")
    assert total == 3 and [e["event"] for e in evs] == ["stopped", "rang", "created"]
    assert evs[0]["detail"] == {"duration_s": 60} and evs[0]["name"] == "pasta timer"
    assert log.timer_events(since=150)[1] == 1 and log.timer_events(kind="reminder")[0][0]["item"] == "r1"


def test_session_ids_and_summary():
    a, b = new_session_id(), new_session_id()
    assert a != b and a.startswith("s-")
    turns = [TurnRecord(id="1", started_at=10, device="web", status="ok", heard="hi", reply="Hey.",
                        wake={"web": True, "user": "admin", "agent": "rocky"}, speaker={"as": "jordan"}),
             TurnRecord(id="2", started_at=20, device="web", status="error", heard="and", updated_at=25)]
    s = session_summary("s-x", turns)
    assert s["turns"] == 2 and s["problems"] == 1 and s["last_at"] == 25 and s["web_user"] == "admin"
    assert s["agents"] == ["rocky"] and s["people"] == ["jordan"]
