# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The turn log: one record per exchange (live or eval), SQLite plus audio files, JSONL export."""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..audio import wav_bytes
from ..brains.base import TurnEvent

COLUMNS = ["id", "started_at", "source", "device", "room", "brain", "models", "prompt_hash", "entities_hash",
           "toolset_version", "fw", "heard", "partials", "reply", "tool_calls", "llm", "latency", "audio_in",
           "audio_out", "error", "rating", "note", "promoted", "wake", "speaker"]
JSON_COLS = {"models", "partials", "tool_calls", "llm", "latency", "wake", "speaker"}


@dataclass
class TurnRecord:
    id: str
    started_at: float
    source: str = "live"          # live | eval:<run>
    device: str = ""
    room: str = ""
    brain: str = ""
    models: dict[str, Any] = field(default_factory=dict)
    prompt_hash: str = ""
    entities_hash: str = ""
    toolset_version: str = ""
    fw: str = ""
    heard: str = ""
    partials: list[str] = field(default_factory=list)
    reply: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    llm: list[dict[str, Any]] = field(default_factory=list)
    latency: dict[str, float] = field(default_factory=dict)
    audio_in: str = ""
    audio_out: str = ""
    error: str = ""
    rating: int = 0
    note: str = ""
    promoted: int = 0
    wake: dict[str, Any] = field(default_factory=dict)
    speaker: dict[str, Any] = field(default_factory=dict)    # who was talking: {person, score, reason, ...}, no audio


class Recorder:
    """Collects a turn's events into a TurnRecord and derives per-stage latencies (ms)."""

    def __init__(self, rec: TurnRecord, t0: float | None = None):
        self.rec = rec
        self.t0 = t0 if t0 is not None else time.monotonic()     # listening started
        self.marks: dict[str, float] = {}
        self.mic = bytearray()
        self.spk = bytearray()
        self._reply = []
        self.keep_audio = True     # False: this exchange keeps no audio at all (a rejected wake, #81)

    def drop_audio(self) -> None:
        """Keep no audio for this exchange, from now on and what was recorded so far."""
        self.keep_audio = False
        self.mic.clear()
        self.spk.clear()

    def mark(self, name: str, t: float | None = None) -> None:
        self.marks.setdefault(name, t if t is not None else time.monotonic())

    def add_mic(self, pcm: bytes) -> None:
        if self.keep_audio and len(self.mic) < 16000 * 2 * 60:
            self.mic += pcm

    async def __call__(self, ev: TurnEvent) -> None:
        self.event(ev)

    def event(self, ev: TurnEvent) -> None:
        r = self.rec
        k = ev.kind
        if k == "heard_partial":
            if not r.partials or r.partials[-1] != ev.data.get("text"):
                r.partials.append(ev.data.get("text", ""))
            self.mark("first_partial", ev.t)
        elif k == "end_of_speech":
            self.mark("end_of_speech", ev.t)
        elif k == "heard_final":
            r.heard = (r.heard + " / " if r.heard else "") + ev.data.get("text", "")
            self.mark("heard_final", ev.t)
        elif k == "llm_request":
            self.mark("llm_request", ev.t)
        elif k == "llm_response":
            r.llm.append({"text": ev.data.get("text", ""), "tool_calls": ev.data.get("tool_calls", []),
                          "usage": ev.data.get("usage", {})})
        elif k == "reply_text":
            self.mark("first_text", ev.t)
            self._reply.append(ev.data.get("delta", ""))
        elif k == "tool_call":
            r.tool_calls.append({"id": ev.data.get("id"), "name": ev.data["name"], "args": ev.data.get("args", {})})
            self.mark("first_tool_call", ev.t)
        elif k == "tool_result":
            for c in reversed(r.tool_calls):
                if c.get("id") == ev.data.get("id") and "result" not in c:
                    c["result"] = ev.data.get("result")
                    c["ms"] = round(ev.data.get("ms", 0), 1)
                    break
            if ev.data.get("name") == "ha_control":
                self.mark("first_ha_done", ev.t)
        elif k == "tool_wait":
            self.mark("tool_wait", ev.t)
        elif k == "reply_audio":
            self.mark("filler_audio" if ev.data.get("filler") else "first_audio", ev.t)
            if self.keep_audio and len(self.spk) < 16000 * 2 * 60:
                self.spk += ev.audio
        elif k == "reply_done":
            self.mark("reply_done", ev.t)
            if ev.data.get("text"):
                r.reply = (r.reply + " / " if r.reply else "") + ev.data["text"]
            elif self._reply and not r.reply:
                r.reply = "".join(self._reply).strip()
            self._reply = []
        elif k == "error":
            r.error = (r.error + "; " if r.error else "") + str(ev.data.get("message", ""))

    def finish(self) -> TurnRecord:
        m, lat = self.marks, {}
        eos = m.get("end_of_speech") or m.get("heard_final")

        def d(a: float | None, b: float | None, name: str) -> None:
            if a is not None and b is not None:
                lat[name] = round((b - a) * 1000, 1)

        d(self.t0, eos, "listen_to_end_of_speech")
        d(eos, m.get("heard_final"), "stt_final")
        firsts = [m[k] for k in ("first_text", "first_tool_call") if k in m]
        d(m.get("llm_request"), min(firsts) if firsts else None, "llm_first")
        d(eos, m.get("first_ha_done"), "end_of_speech_to_action")
        d(eos, m.get("first_audio"), "end_of_speech_to_audio")
        d(eos, m.get("first_text"), "end_of_speech_to_text")
        d(eos, m.get("reply_done"), "end_of_speech_to_done")
        self.rec.latency = lat
        return self.rec


class TurnLog:
    def __init__(self, path: str | Path | None, audio_dir: str | Path | None = None):
        self.db = sqlite3.connect(str(path) if path else ":memory:", check_same_thread=False)
        cols = ", ".join(f"{c} TEXT" if c not in ("started_at", "rating", "promoted") else f"{c} REAL"
                         for c in COLUMNS[1:])
        self.db.execute(f"CREATE TABLE IF NOT EXISTS turns (id TEXT PRIMARY KEY, {cols})")
        self.db.execute("CREATE INDEX IF NOT EXISTS turns_started ON turns(started_at)")
        have = {r[1] for r in self.db.execute("PRAGMA table_info(turns)")}
        for c in COLUMNS[1:]:
            if c not in have:                      # a turn log from before the column (speaker: #14)
                self.db.execute(f"ALTER TABLE turns ADD COLUMN {c} TEXT")
        self.db.commit()
        self.audio_dir = Path(audio_dir) if audio_dir else None
        if self.audio_dir:
            self.audio_dir.mkdir(parents=True, exist_ok=True)

    def save(self, rec: TurnRecord, mic: bytes = b"", spk: bytes = b"") -> None:
        if self.audio_dir:
            if mic:
                p = self.audio_dir / f"{rec.id}.in.wav"
                p.write_bytes(wav_bytes(mic))
                rec.audio_in = p.name
            if spk:
                p = self.audio_dir / f"{rec.id}.out.wav"
                p.write_bytes(wav_bytes(spk))
                rec.audio_out = p.name
        row = asdict(rec)
        vals = [json.dumps(row[c]) if c in JSON_COLS else row[c] for c in COLUMNS]
        self.db.execute(f"INSERT OR REPLACE INTO turns ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})",
                        vals)
        self.db.commit()

    def _row(self, row) -> TurnRecord:
        d = dict(zip(COLUMNS, row))
        for c in JSON_COLS:
            d[c] = json.loads(d[c]) if d[c] else ({} if c in ("models", "latency", "wake", "speaker") else [])
        d["rating"] = int(d["rating"] or 0)
        d["promoted"] = int(d["promoted"] or 0)
        return TurnRecord(**d)

    def get(self, turn_id: str) -> TurnRecord | None:
        row = self.db.execute(f"SELECT {', '.join(COLUMNS)} FROM turns WHERE id = ?", (turn_id,)).fetchone()
        return self._row(row) if row else None

    def recent(self, limit: int = 50, source: str | None = "live") -> list[TurnRecord]:
        q = f"SELECT {', '.join(COLUMNS)} FROM turns"
        args: tuple = ()
        if source:
            q += " WHERE source = ?"
            args = (source,)
        rows = self.db.execute(q + " ORDER BY started_at DESC LIMIT ?", (*args, limit)).fetchall()
        return [self._row(r) for r in rows]

    def rate(self, turn_id: str, rating: int | None = None, note: str | None = None) -> None:
        if rating is not None:
            self.db.execute("UPDATE turns SET rating = ? WHERE id = ?", (int(rating), turn_id))
        if note is not None:
            self.db.execute("UPDATE turns SET note = ? WHERE id = ?", (note, turn_id))
        self.db.commit()

    def promote(self, turn_id: str) -> None:
        self.db.execute("UPDATE turns SET promoted = 1 WHERE id = ?", (turn_id,))
        self.db.commit()

    def purge_audio(self, keep_days: float, now: float | None = None) -> int:
        """Delete turn audio older than keep_days unless promoted to an eval case."""
        if not self.audio_dir:
            return 0
        cutoff = (now or time.time()) - keep_days * 86400
        rows = self.db.execute("SELECT id, audio_in, audio_out FROM turns WHERE started_at < ? AND promoted = 0 "
                               "AND (audio_in != '' OR audio_out != '')", (cutoff,)).fetchall()
        n = 0
        for tid, ain, aout in rows:
            for name in (ain, aout):
                if name and (self.audio_dir / name).exists():
                    (self.audio_dir / name).unlink()
                    n += 1
            self.db.execute("UPDATE turns SET audio_in = '', audio_out = '' WHERE id = ?", (tid,))
        self.db.commit()
        return n

    def export_jsonl(self, path: str | Path, since: float = 0) -> int:
        rows = self.db.execute(f"SELECT {', '.join(COLUMNS)} FROM turns WHERE started_at >= ? ORDER BY started_at",
                               (since,)).fetchall()
        with open(path, "w") as f:
            for r in rows:
                f.write(json.dumps(asdict(self._row(r))) + "\n")
        return len(rows)
