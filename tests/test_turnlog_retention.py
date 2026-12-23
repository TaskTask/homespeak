# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The turn log's text retention (item 275): turns.keep_text_days, 90 by default."""
import json
import logging

import pytest

from homespeak.voice.config import ConfigError, load_config
from homespeak.voice.turnlog import api as turns_api
from homespeak.voice.turnlog.retention import describe, purge_text
from homespeak.voice.turnlog.store import DAY_S, TurnLog, TurnRecord

NOW = 1_800_000_000.0
BRAINS = {"brain": "t", "brains": {"t": {"kind": "chain", "llm": {"vendor": "openrouter", "model": "m"}}}}


def turn(log, tid, age_days, session=None, audio=False, **kw):
    rec = TurnRecord(id=tid, started_at=NOW - age_days * DAY_S, device="voice-left", session=session or f"s-{tid}",
                     heard=f"words of {tid}", reply="Done.", tool_calls=[{"id": "a", "name": "ha_control",
                                                                          "args": {}, "result": {"ok": True}}],
                     llm=[{"text": "Done.", "usage": {"cost": 0.01}}], **kw)
    log.save(rec, b"\1\0" * 32 if audio else b"", b"\1\0" * 32 if audio else b"")
    return rec


def test_the_text_goes_after_90_days_just_inside_stays(tmp_path):
    log = TurnLog(tmp_path / "t.sqlite", tmp_path / "audio")
    turn(log, "inside", 90 - 1 / 86400)           # a second younger than the cutoff
    turn(log, "outside", 90 + 1 / 86400)          # a second older
    turn(log, "new", 1)
    n = log.purge_text_batch(90, now=NOW)
    assert n["turns"] == 1 and n["sessions"] == 1
    assert log.get("outside") is None and log.get("inside").heard == "words of inside" and log.get("new")
    assert log.session("s-outside") == (None, [])
    assert log.purge_text_batch(90, now=NOW)["turns"] == 0


def test_promoted_turns_keep_their_text_and_audio(tmp_path):
    log = TurnLog(tmp_path / "t.sqlite", tmp_path / "audio")
    turn(log, "evalcase", 200, audio=True)
    turn(log, "old", 200, audio=True)
    log.promote("evalcase")
    assert log.text_purge_counts(90, now=NOW) == {"turns": 1, "sessions": 1, "timer_events": 0, "promoted_kept": 1}
    n = log.purge_text_batch(90, now=NOW)
    assert n["turns"] == 1 and n["audio_files"] == 2
    kept = log.get("evalcase")
    assert kept.heard == "words of evalcase" and kept.tool_calls and kept.llm
    assert (tmp_path / "audio" / kept.audio_in).exists() and (tmp_path / "audio" / kept.audio_out).exists()
    assert not list((tmp_path / "audio").glob("old.*"))


def test_a_conversation_goes_only_when_all_its_turns_are_gone(tmp_path):
    log = TurnLog(tmp_path / "t.sqlite")
    turn(log, "a1", 100, session="s-a")
    turn(log, "a2", 100, session="s-a")
    turn(log, "b1", 100, session="s-b")          # a conversation across the cutoff keeps its newer turn
    turn(log, "b2", 89.99, session="s-b")
    turn(log, "c1", 100, session="s-c")          # one with a promoted turn keeps that turn
    turn(log, "c2", 100, session="s-c")
    log.promote("c2")
    counts = log.text_purge_counts(90, now=NOW)
    assert (counts["turns"], counts["sessions"]) == (4, 1)
    n = log.purge_text_batch(90, now=NOW)
    assert (n["turns"], n["sessions"]) == (4, 1)
    assert log.session("s-a")[0] is None
    assert [t.id for t in log.session("s-b")[1]] == ["b2"]
    assert [t.id for t in log.session("s-c")[1]] == ["c2"]
    page = turns_api.sessions_page(log, {"source": "all"})
    assert {s["id"] for s in page["sessions"]} == {"s-b", "s-c"}


def test_batches_and_timer_history(tmp_path):
    log = TurnLog(tmp_path / "t.sqlite")
    for i in range(7):
        turn(log, f"t{i}", 120 + i)
    for i in range(5):
        log.timer_event({"at": NOW - (91 + i) * DAY_S, "kind": "reminder", "item": f"r{i}", "event": "rang",
                         "name": "call the vet", "detail": {}})
    log.timer_event({"at": NOW - 89 * DAY_S, "kind": "timer", "item": "x", "event": "rang", "name": "tea"})
    first = log.purge_text_batch(90, now=NOW, limit=3)
    assert first["turns"] == 3 and first["timer_events"] == 3
    assert log.get("t6") is None and log.get("t4") is None and log.get("t3") is not None     # oldest first
    rest = [log.purge_text_batch(90, now=NOW, limit=3) for _ in range(3)]
    assert sum(r["turns"] for r in rest) == 4 and sum(r["timer_events"] for r in rest) == 2
    assert log.count(source="") == 0
    evs, total = log.timer_events()
    assert total == 1 and evs[0]["name"] == "tea"


def test_follow_up_history_in_its_window_is_never_touched(tmp_path):
    log = TurnLog(tmp_path / "t.sqlite")
    turn(log, "old", 100)
    log.save_conversation("voice-left", "s-now", "voice-left", NOW - 30, [{"role": "user", "text": "hi"}], now=NOW)
    log.save_conversation("voice-old", "s-old", "voice-left", NOW - 100 * DAY_S, [], now=NOW - 100 * DAY_S)
    log.purge_text_batch(90, now=NOW)
    assert log.load_conversation("voice-left", 90, now=NOW + 10)["history"] == [{"role": "user", "text": "hi"}]
    assert log.db.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 1


def test_a_pruned_turn_still_counts_in_the_monthly_cost(tmp_path):
    log = TurnLog(tmp_path / "t.sqlite")
    turn(log, "old", 100, speaker={"person": "sam"})
    turn(log, "new", 1, speaker={"person": "sam"})
    before = log.cost_summary(source="live", tz="UTC")
    log.purge_text_batch(90, now=NOW)
    after = log.cost_summary(source="live", tz="UTC")
    assert after["total"] == before["total"] and after["months"] == before["months"]
    assert after["total"]["turns"] == 2 and after["total"]["usd"] > 0
    assert log.cost_summary(source="live", tz="UTC", user="sam")["total"]["turns"] == 2
    assert log.cost_summary(source="live", tz="UTC", since=NOW - 2 * DAY_S)["total"]["turns"] == 1
    assert log.cost_summary(source="eval:x", tz="UTC")["total"]["turns"] == 0
    row = log.db.execute("SELECT * FROM cost_ledger").fetchone()
    assert "words of" not in json.dumps(row)             # no text in the ledger


def test_zero_keeps_the_text_for_good(tmp_path):
    log = TurnLog(tmp_path / "t.sqlite")
    turn(log, "ancient", 5000)
    assert log.purge_text_batch(0, now=NOW)["turns"] == 0 and log.get("ancient")
    assert log.text_purge_counts(0, now=NOW)["turns"] == 0


async def test_purge_text_logs_a_dry_run_count_then_deletes_in_batches(tmp_path, caplog):
    log = TurnLog(tmp_path / "t.sqlite")
    for i in range(5):
        turn(log, f"t{i}", 100 + i)
    turn(log, "keep", 10)
    with caplog.at_level(logging.INFO):
        total = await purge_text(log, 90, dry_run_log=True, batch=2, pause_s=0, now=NOW)
    assert total["turns"] == 5 and total["sessions"] == 5
    assert "text is kept 90 days: 5 turns (5 conversations) and 0 timer events are older" in caplog.text
    assert "deleted 5 turns" in caplog.text
    assert [t.id for t in log.query(source="")] == ["keep"]
    with caplog.at_level(logging.INFO):
        assert (await purge_text(log, 0, dry_run_log=True, pause_s=0, now=NOW))["turns"] == 0
    assert "kept for good" in caplog.text


def test_space_is_given_back(tmp_path):
    p = tmp_path / "t.sqlite"
    log = TurnLog(p)
    assert log.vacuum_mode() == 2                      # a new file: incremental vacuum from the start
    for i in range(300):
        turn(log, f"t{i}", 100)
    log.db.execute("UPDATE turns SET partials = ?", (json.dumps(["x" * 2000]),))
    log.db.commit()
    log.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    big = p.stat().st_size
    log.purge_text_batch(90, now=NOW, limit=1000)
    while log.vacuum_step(100) > 0:
        pass
    log.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert p.stat().st_size < big / 2


def test_an_older_file_is_converted_once(tmp_path):
    import sqlite3
    p = tmp_path / "t.sqlite"
    db = sqlite3.connect(p)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE turns (id TEXT PRIMARY KEY, started_at REAL)")
    db.commit()
    db.close()
    log = TurnLog(p)
    assert log.vacuum_mode() == 0 and log.vacuum_step() == 0
    assert log.enable_incremental_vacuum() is True and log.vacuum_mode() == 2
    assert log.enable_incremental_vacuum() is False
    assert TurnLog(p).vacuum_mode() == 2


def test_config_keep_text_days(tmp_path):
    p = tmp_path / "v.yaml"
    p.write_text("x: 1\n")
    c = load_config(p, env={}, raw=dict(BRAINS))
    assert (c.turns.keep_text_days, c.turns.keep_audio_days) == (90, 14)
    c = load_config(p, env={}, raw={**BRAINS, "turns": {"keep_text_days": 30, "keep_audio_days": 7}})
    assert (c.turns.keep_text_days, c.turns.keep_audio_days) == (30, 7)
    for bad in (-1, "soon"):
        with pytest.raises(ConfigError, match="keep_text_days"):
            load_config(p, env={}, raw={**BRAINS, "turns": {"keep_text_days": bad}})


def test_the_page_is_told_the_retention(tmp_path):
    log = TurnLog(tmp_path / "t.sqlite")
    log.retention = describe(90, 14)
    assert turns_api.sessions_page(log, {})["retention"] == {"text_days": 90, "audio_days": 14, "promoted_kept": True}
    assert describe(0, 14)["text_days"] is None
