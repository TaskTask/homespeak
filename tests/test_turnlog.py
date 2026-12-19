# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
import time

from homespeak.voice.brains.base import TurnEvent
from homespeak.voice.turnlog.store import Recorder, TurnLog, TurnRecord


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
