# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The turn log: one record per exchange (live or eval), SQLite plus audio files, JSONL export.

An exchange's row is written when it starts (status `in_progress`) and again as it goes (the final transcript,
each tool call and result, the reply, an error), so a turn that crashes, is cut off or never finishes still shows,
with how far it got. At start the server marks the rows a stopped server left in progress `interrupted`.

`session` ties the exchanges of one conversation together: the turns a device's follow-up history covers
(HISTORY_KEEP_S, 90 s) or a web chat's (CONV_KEEP_S, 30 min). Rows from before sessions existed are grouped by
device and time gap once, when the column is added. The follow-up history itself is kept in `conversations`, so a
conversation still in its window resumes after a restart. Timers, alarms and reminders keep a history in
`timer_events` (set, rang, stopped, cancelled...): the timer stores delete what is over."""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from ..audio import wav_bytes
from ..brains.base import TurnEvent

COLUMNS = ["id", "started_at", "source", "device", "room", "brain", "models", "prompt_hash", "entities_hash",
           "toolset_version", "fw", "heard", "partials", "reply", "tool_calls", "llm", "latency", "audio_in",
           "audio_out", "error", "rating", "note", "promoted", "wake", "speaker", "session", "status", "ended",
           "updated_at", "cost"]
JSON_COLS = {"models", "partials", "tool_calls", "llm", "latency", "wake", "speaker", "cost"}
NUM_COLS = {"started_at", "rating", "promoted", "updated_at"}
# set by hand on the page, never by a save of the exchange's progress
KEEP_ON_SAVE = {"rating", "note", "promoted"}

# Why a turn's row says what it does (`status`): in_progress while it runs, then one of these.
OK_STATUSES = {"ok", "announce"}
STATUSES = ["ok", "announce", "in_progress", "interrupted", "error", "no_reply", "no_speech", "false_wake", "ended",
            "cancelled"]
# the windows the hub (HISTORY_KEEP_S) and the web chat (CONV_KEEP_S) keep follow-up history for: old rows are
# grouped into sessions by them
DEVICE_SESSION_GAP_S = 90.0
WEB_SESSION_GAP_S = 30 * 60.0
MAX_PAGE = 1000


def new_turn_id() -> str:
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


def new_session_id() -> str:
    return f"s-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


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
    session: str = ""             # the conversation it belongs to (new_session_id)
    status: str = ""              # in_progress, or how it went (outcome())
    # why it stopped early, when something else ended it: "cancelled (screen)" and the like (someone stopped it),
    # disconnected, taken_over, muted, barge_in, task_cancelled, server_stopped
    ended: str = ""
    updated_at: float = 0.0       # when the row was last written
    # what it cost in USD (costs.turn_cost: llm, stt, tts, total, by_model), worked out at each save (#141)
    cost: dict[str, Any] = field(default_factory=dict)


def outcome(r: TurnRecord) -> str:
    """How an exchange went, for the page to sort the failures from the rest."""
    v = (r.wake or {}).get("verify") or {}
    heard, reply = (r.heard or "").strip(), (r.reply or "").strip()
    if v.get("passed") is False and v.get("mode") == "enforce":
        return "false_wake"
    if r.error and r.error not in ("cancelled", "no speech"):
        return "error"
    if r.ended.startswith("cancelled") or (r.error == "cancelled" and not r.ended):
        return "cancelled"
    if r.ended:
        return "ended"
    if r.brain == "announce":
        return "announce"
    if r.error == "no speech" or (not heard and not reply and not r.tool_calls):
        return "no_speech"
    if heard and not reply and not r.tool_calls:
        return "no_reply"
    return "ok"


class Recorder:
    """Collects a turn's events into a TurnRecord and derives per-stage latencies (ms)."""

    # events after which the row is written again at once; partial transcripts at most every PARTIAL_FLUSH_S
    FLUSH_ON = {"heard_final", "llm_response", "tool_call", "tool_result", "reply_done", "error"}
    PARTIAL_FLUSH_S = 1.0

    def __init__(self, rec: TurnRecord, t0: float | None = None, log: "TurnLog | None" = None):
        self.rec = rec
        self.t0 = t0 if t0 is not None else time.monotonic()     # listening started
        self.marks: dict[str, float] = {}
        self.mic = bytearray()
        self.spk = bytearray()
        self._reply = []
        self.keep_audio = True     # False: this exchange keeps no audio at all (a rejected wake, #81)
        self.log = log             # given: the row is written now and as the exchange goes (progress)
        self._flushed = 0.0
        if log is not None:
            self.progress()
            self._flushed = 0.0    # the first words heard are written at once

    def progress(self) -> None:
        """Write the row as it is so far (status in_progress), without audio. Never fails the turn."""
        if self.log is None:
            return
        self._flushed = time.monotonic()
        self._latencies()
        try:
            self.log.save(self.rec, progress=True)
        except Exception:  # noqa: BLE001 - the log is for looking at later; the turn goes on
            import logging
            logging.getLogger(__name__).exception("turn log progress")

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
                    if ev.data.get("usage"):        # a paid call the tool made (a web search's model, #141)
                        c["usage"] = ev.data["usage"]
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
        if self.log is not None and (k in self.FLUSH_ON or (
                k == "heard_partial" and time.monotonic() - self._flushed >= self.PARTIAL_FLUSH_S)):
            self.progress()

    def finish(self) -> TurnRecord:
        self._latencies()
        return self.rec

    def _latencies(self) -> None:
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


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def parse_filters(q: Mapping[str, Any]) -> dict[str, Any]:
    """A query string's filters for query()/sessions()/export (device, room, session, since, until, status, q,
    source). Bad numbers are an error (ValueError), so a script finds out."""
    f: dict[str, Any] = {}
    for k in ("device", "room", "session", "q"):
        v = str(q.get(k) or "").strip()
        if v:
            f[k] = v[:200]
    for k in ("since", "until"):
        v = str(q.get(k) or "").strip()
        if v:
            f[k] = float(v)
    v = str(q.get("status") or q.get("outcome") or "").strip()
    if v:
        f["status"] = v
    src = q.get("source")
    f["source"] = "live" if src is None else ("" if str(src) in ("", "all", "*") else str(src))
    return f


def page_args(q: Mapping[str, Any], default: int = 50) -> tuple[int, int]:
    """(limit, offset) from ?limit=&offset=; limit 1..MAX_PAGE."""
    limit = max(1, min(MAX_PAGE, int(q.get("limit") or default)))
    offset = max(0, int(q.get("offset") or 0))
    return limit, offset


class TurnLog:
    def __init__(self, path: str | Path | None, audio_dir: str | Path | None = None,
                 pricer: Callable[[TurnRecord], dict[str, Any]] | None = None):
        self.pricer = pricer       # costs.Pricer: each save works out the row's cost (#141)
        self.db = sqlite3.connect(str(path) if path else ":memory:", check_same_thread=False)
        if path:
            # each exchange is written several times as it goes: WAL keeps those writes cheap
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
        cols = ", ".join(f"{c} REAL" if c in NUM_COLS else f"{c} TEXT" for c in COLUMNS[1:])
        self.db.execute(f"CREATE TABLE IF NOT EXISTS turns (id TEXT PRIMARY KEY, {cols})")
        have = {r[1] for r in self.db.execute("PRAGMA table_info(turns)")}
        for c in COLUMNS[1:]:
            if c not in have:                      # a turn log from before the column (speaker: #14; session...)
                self.db.execute(f"ALTER TABLE turns ADD COLUMN {c} {'REAL' if c in NUM_COLS else 'TEXT'}")
        self.db.execute("CREATE INDEX IF NOT EXISTS turns_started ON turns(started_at)")
        self.db.execute("CREATE INDEX IF NOT EXISTS turns_session ON turns(session, started_at)")
        self.db.execute("CREATE INDEX IF NOT EXISTS turns_device ON turns(device, started_at)")
        self.db.execute("CREATE TABLE IF NOT EXISTS conversations (key TEXT PRIMARY KEY, session TEXT, device TEXT, "
                        "started_at REAL, last_at REAL, history TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS timer_events (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, "
                        "kind TEXT, item TEXT, device TEXT, event TEXT, name TEXT, detail TEXT)")
        self.db.execute("CREATE INDEX IF NOT EXISTS timer_events_at ON timer_events(at)")
        # paid calls outside any turn (the page reading a reply out, a voice preview; #141)
        self.db.execute("CREATE TABLE IF NOT EXISTS extra_costs (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, "
                        "kind TEXT, device TEXT, person TEXT, model TEXT, units REAL, cost REAL)")
        self.db.execute("CREATE INDEX IF NOT EXISTS extra_costs_at ON extra_costs(at)")
        self.db.commit()
        self._backfill()
        self.audio_dir = Path(audio_dir) if audio_dir else None
        if self.audio_dir:
            self.audio_dir.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- migration
    def _backfill(self) -> None:
        """Rows from before sessions and statuses: a status from what the row holds, and sessions by device (and web
        conversation) and time gap: a gap over the window the history was kept for starts a new one."""
        if self.db.execute("SELECT 1 FROM turns WHERE status IS NULL OR status = '' LIMIT 1").fetchone():
            rows = self.db.execute(f"SELECT {', '.join(COLUMNS)} FROM turns WHERE status IS NULL OR status = ''")
            self.db.executemany("UPDATE turns SET status = ? WHERE id = ?",
                                [(outcome(r), r.id) for r in map(self._row, rows.fetchall())])
        if not self.db.execute("SELECT 1 FROM turns WHERE session IS NULL OR session = '' LIMIT 1").fetchone():
            self.db.commit()
            return
        rows = self.db.execute("SELECT id, started_at, source, device, wake FROM turns "
                               "WHERE session IS NULL OR session = '' ORDER BY started_at, id").fetchall()
        last: dict[tuple, tuple[float, str]] = {}      # (source, device, web conversation) -> (last start, session)
        out = []
        for tid, started, source, device, wake in rows:
            try:
                w = json.loads(wake) if wake else {}
            except ValueError:
                w = {}
            web = bool(w.get("web"))
            key = (source or "", device or "", str(w.get("conversation") or "") if web else "")
            gap = WEB_SESSION_GAP_S if web else DEVICE_SESSION_GAP_S
            prev = last.get(key)
            sid = prev[1] if prev and (started or 0) - prev[0] <= gap else f"m-{tid}"
            last[key] = (started or 0, sid)
            out.append((sid, tid))
        self.db.executemany("UPDATE turns SET session = ? WHERE id = ?", out)
        self.db.commit()

    def backfill_costs(self, pricer: Callable[[TurnRecord], dict[str, Any]] | None = None) -> int:
        """Rows from before costs were kept (#141): their cost from what they hold, at today's rates. Returns how
        many."""
        pricer = pricer or self.pricer
        if pricer is None:
            return 0
        n = 0
        while True:
            rows = self.db.execute(f"SELECT {', '.join(COLUMNS)} FROM turns WHERE cost IS NULL OR cost = '' "
                                   "OR cost = '{}' LIMIT 500").fetchall()
            if not rows:
                break
            out = []
            for r in map(self._row, rows):
                try:
                    c = pricer(r)
                except Exception:  # noqa: BLE001 - one odd row must not stop the rest
                    c = {"total": 0.0, "error": "not priced"}
                out.append((json.dumps(c), r.id))
            self.db.executemany("UPDATE turns SET cost = ? WHERE id = ?", out)
            self.db.commit()
            n += len(out)
        return n

    def add_cost(self, kind: str, model: str, usd: float, units: float = 0, person: str = "", device: str = "",
                 at: float | None = None) -> None:
        """A paid call outside any turn: speech the page asked for (kind speak or preview, units the characters)."""
        self.db.execute("INSERT INTO extra_costs (at, kind, device, person, model, units, cost) VALUES (?,?,?,?,?,?,?)",
                        (at or time.time(), kind, device, person, model, float(units), float(usd)))
        self.db.commit()

    def cost_rows(self, **filters: Any) -> Iterator[tuple[float, str, str, str, dict[str, Any]]]:
        """(started_at, session, device, person, cost) of every row the filters match, oldest first (costs.report),
        then the paid calls outside any turn (session ""; only when no filter but device and time is set: they
        have no words, status or session)."""
        from .costs import person_of
        where, args = self._where(**filters)
        cur = self.db.execute(f"SELECT started_at, session, device, speaker, wake, cost FROM turns{where} "
                              "ORDER BY started_at, id", args)

        def js(v: str | None) -> dict[str, Any]:
            try:
                d = json.loads(v) if v else {}
            except ValueError:
                d = {}
            return d if isinstance(d, dict) else {}

        while rows := cur.fetchmany(500):
            for started, session, device, speaker, wake, cost in rows:
                who = person_of(TurnRecord(id="", started_at=0, speaker=js(speaker), wake=js(wake)))
                yield float(started or 0), session or "", device or "", who, js(cost)
        if any(filters.get(k) for k in ("room", "session", "status", "q")) or \
                filters.get("source", "live") not in ("live", "", None):
            return
        conds, args = [], []
        if filters.get("device"):
            conds.append("device = ?")
            args.append(filters["device"])
        for col, op in (("since", ">="), ("until", "<")):
            if filters.get(col) is not None:
                conds.append(f"at {op} ?")
                args.append(float(filters[col]))
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        for at, kind, device, person, model, usd in self.db.execute(
                f"SELECT at, kind, device, person, model, cost FROM extra_costs{where} ORDER BY at, id", args):
            usd = float(usd or 0)
            yield float(at or 0), "", device or "", person or "", {
                "llm": 0.0, "stt": 0.0, "tts": usd, "total": usd, "by_model": {model or kind: usd}, "extra": kind}

    def mark_interrupted(self) -> int:
        """At start: exchanges a stopped or crashed server left in progress. Returns how many."""
        n = self.db.execute("UPDATE turns SET status = 'interrupted', ended = CASE WHEN ended IS NULL OR ended = '' "
                            "THEN 'server_stopped' ELSE ended END WHERE status = 'in_progress'").rowcount
        self.db.commit()
        return n

    # ---------------------------------------------------------------- turns
    def save(self, rec: TurnRecord, mic: bytes = b"", spk: bytes = b"", progress: bool = False) -> None:
        """Write the row (insert or update; a rating or note set on the page stays). progress: the exchange is
        still going (status in_progress); else the status is worked out from the row."""
        if self.audio_dir:
            if mic:
                p = self.audio_dir / f"{rec.id}.in.wav"
                p.write_bytes(wav_bytes(mic))
                rec.audio_in = p.name
            if spk:
                p = self.audio_dir / f"{rec.id}.out.wav"
                p.write_bytes(wav_bytes(spk))
                rec.audio_out = p.name
        if not rec.session:
            rec.session = f"m-{rec.id}"
        rec.status = "in_progress" if progress else outcome(rec)
        if self.pricer is not None:
            try:
                rec.cost = self.pricer(rec)
            except Exception:  # noqa: BLE001 - a cost that can't be worked out never loses the row
                import logging
                logging.getLogger(__name__).exception("turn cost")
        rec.updated_at = time.time()
        row = asdict(rec)
        vals = [json.dumps(row[c], default=str) if c in JSON_COLS else row[c] for c in COLUMNS]
        upd = ", ".join(f"{c} = excluded.{c}" for c in COLUMNS[1:] if c not in KEEP_ON_SAVE)
        self.db.execute(f"INSERT INTO turns ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))}) "
                        f"ON CONFLICT(id) DO UPDATE SET {upd}", vals)
        self.db.commit()

    def _row(self, row) -> TurnRecord:
        d = dict(zip(COLUMNS, row))
        for c in JSON_COLS:
            try:
                d[c] = json.loads(d[c]) if d[c] else None
            except ValueError:
                d[c] = None
            if d[c] is None:
                d[c] = {} if c in ("models", "latency", "wake", "speaker", "cost") else []
        for c in ("rating", "promoted"):
            d[c] = int(d[c] or 0)
        d["updated_at"] = float(d["updated_at"] or 0)
        for c in COLUMNS:
            if d[c] is None:
                d[c] = ""
        return TurnRecord(**d)

    def get(self, turn_id: str) -> TurnRecord | None:
        row = self.db.execute(f"SELECT {', '.join(COLUMNS)} FROM turns WHERE id = ?", (turn_id,)).fetchone()
        return self._row(row) if row else None

    def recent(self, limit: int = 50, source: str | None = "live") -> list[TurnRecord]:
        return self.query(limit=limit, source=source or "")

    @staticmethod
    def _where(source: str | None = "live", device: str = "", room: str = "", session: str = "",
               since: float | None = None, until: float | None = None, status: str = "", q: str = "",
               ) -> tuple[str, list[Any]]:
        conds: list[str] = []
        args: list[Any] = []
        for col, v in (("source", source), ("device", device), ("room", room), ("session", session)):
            if v:
                conds.append(f"{col} = ?")
                args.append(v)
        if since is not None:
            conds.append("started_at >= ?")
            args.append(float(since))
        if until is not None:
            conds.append("started_at < ?")
            args.append(float(until))
        if status:
            want = [x.strip() for x in status.split(",") if x.strip()]
            if "problems" in want:     # everything that didn't simply work
                conds.append(f"status NOT IN ({', '.join('?' * len(OK_STATUSES))})")
                args += sorted(OK_STATUSES)
                want = [x for x in want if x != "problems"]
            if want:
                conds.append(f"status IN ({', '.join('?' * len(want))})")
                args += want
        if q:
            cols = ("heard", "partials", "reply", "tool_calls", "error", "speaker", "id", "session")
            conds.append("(" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in cols) + ")")
            args += [_like(q)] * len(cols)
        return (" WHERE " + " AND ".join(conds)) if conds else "", args

    def query(self, limit: int = 50, offset: int = 0, **filters: Any) -> list[TurnRecord]:
        """Newest first, filtered (see _where), a page at a time."""
        where, args = self._where(**filters)
        rows = self.db.execute(f"SELECT {', '.join(COLUMNS)} FROM turns{where} ORDER BY started_at DESC, id DESC "
                               "LIMIT ? OFFSET ?", (*args, int(limit), int(offset))).fetchall()
        return [self._row(r) for r in rows]

    def count(self, **filters: Any) -> int:
        where, args = self._where(**filters)
        return self.db.execute(f"SELECT COUNT(*) FROM turns{where}", args).fetchone()[0]

    def iter_turns(self, **filters: Any) -> Iterator[TurnRecord]:
        """Oldest first, every row the filters match (the export)."""
        where, args = self._where(**filters)
        cur = self.db.execute(f"SELECT {', '.join(COLUMNS)} FROM turns{where} ORDER BY started_at, id", args)
        while True:
            rows = cur.fetchmany(200)
            if not rows:
                return
            for r in rows:
                yield self._row(r)

    # ---------------------------------------------------------------- sessions (conversations)
    def sessions(self, limit: int = 50, offset: int = 0, **filters: Any) -> tuple[list[dict[str, Any]], int]:
        """Conversations with a turn the filters match, the latest first: ([summary], how many in all). A summary
        counts all of the conversation's turns, not only the matching ones."""
        where, args = self._where(**filters)
        total = self.db.execute(f"SELECT COUNT(DISTINCT session) FROM turns{where}", args).fetchone()[0]
        ids = [r[0] for r in self.db.execute(
            f"SELECT session, MAX(started_at) AS last FROM turns{where} GROUP BY session ORDER BY last DESC "
            "LIMIT ? OFFSET ?", (*args, int(limit), int(offset)))]
        if not ids:
            return [], total
        by: dict[str, list[TurnRecord]] = {i: [] for i in ids}
        rows = self.db.execute(f"SELECT {', '.join(COLUMNS)} FROM turns WHERE session IN ({', '.join('?' * len(ids))}) "
                               "ORDER BY started_at, id", ids).fetchall()
        for r in map(self._row, rows):
            by[r.session].append(r)
        return [session_summary(sid, by[sid]) for sid in ids if by[sid]], total

    def session(self, sid: str) -> tuple[dict[str, Any] | None, list[TurnRecord]]:
        rows = self.db.execute(f"SELECT {', '.join(COLUMNS)} FROM turns WHERE session = ? ORDER BY started_at, id",
                               (sid,)).fetchall()
        turns = [self._row(r) for r in rows]
        return (session_summary(sid, turns) if turns else None), turns

    # ---------------------------------------------------------------- follow-up history (resume after a restart)
    def save_conversation(self, key: str, session: str, device: str, started_at: float, history: list[Any],
                          now: float | None = None) -> None:
        self.db.execute("INSERT OR REPLACE INTO conversations (key, session, device, started_at, last_at, history) "
                        "VALUES (?,?,?,?,?,?)", (key, session, device, started_at, now or time.time(),
                                                 json.dumps(history, default=str)))
        self.db.commit()

    def load_conversation(self, key: str, keep_s: float, now: float | None = None) -> dict[str, Any] | None:
        """The conversation kept for `key` if its last exchange was at most keep_s ago."""
        row = self.db.execute("SELECT session, device, started_at, last_at, history FROM conversations WHERE key = ?",
                              (key,)).fetchone()
        if not row or (now or time.time()) - (row[3] or 0) > keep_s:
            return None
        try:
            history = json.loads(row[4] or "[]")
        except ValueError:
            history = []
        return {"session": row[0], "device": row[1], "started_at": row[2], "last_at": row[3],
                "history": history if isinstance(history, list) else []}

    def prune_conversations(self, keep_s: float, now: float | None = None) -> int:
        """Kept history is only for resuming: drop what is past every window."""
        n = self.db.execute("DELETE FROM conversations WHERE last_at < ?", ((now or time.time()) - keep_s,)).rowcount
        self.db.commit()
        return n

    # ---------------------------------------------------------------- timers, alarms and reminders
    def timer_event(self, ev: dict[str, Any]) -> None:
        """One thing that happened to a timer, alarm or reminder (the stores' on_history)."""
        self.db.execute("INSERT INTO timer_events (at, kind, item, device, event, name, detail) VALUES (?,?,?,?,?,?,?)",
                        (float(ev.get("at") or time.time()), str(ev.get("kind") or ""), str(ev.get("item") or ""),
                         str(ev.get("device") or ""), str(ev.get("event") or ""), str(ev.get("name") or ""),
                         json.dumps(ev.get("detail") or {}, default=str)))
        self.db.commit()

    def timer_events(self, device: str = "", since: float | None = None, until: float | None = None,
                     kind: str = "", item: str = "", limit: int = 200, offset: int = 0) -> tuple[list[dict], int]:
        """Newest first: ([event], how many in all)."""
        conds, args = [], []
        for col, v in (("device", device), ("kind", kind), ("item", item)):
            if v:
                conds.append(f"{col} = ?")
                args.append(v)
        if since is not None:
            conds.append("at >= ?")
            args.append(float(since))
        if until is not None:
            conds.append("at < ?")
            args.append(float(until))
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        total = self.db.execute(f"SELECT COUNT(*) FROM timer_events{where}", args).fetchone()[0]
        rows = self.db.execute(f"SELECT id, at, kind, item, device, event, name, detail FROM timer_events{where} "
                               "ORDER BY at DESC, id DESC LIMIT ? OFFSET ?", (*args, int(limit), int(offset)))
        out = []
        for i, at, kind_, it, dev, event, name, detail in rows.fetchall():
            try:
                d = json.loads(detail or "{}")
            except ValueError:
                d = {}
            out.append({"id": i, "at": at, "kind": kind_, "item": it, "device": dev, "event": event, "name": name,
                        "detail": d})
        return out, total

    # ---------------------------------------------------------------- the rest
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

    def export_jsonl(self, path: str | Path, since: float = 0, **filters: Any) -> int:
        n = 0
        with open(path, "w") as f:
            for r in self.iter_turns(source=filters.pop("source", ""), since=since, **filters):
                f.write(json.dumps(asdict(r), default=str) + "\n")
                n += 1
        return n


def session_summary(sid: str, turns: list[TurnRecord]) -> dict[str, Any]:
    """A conversation at a glance: where, when, how many turns, and what went wrong in it."""
    counts: dict[str, int] = {}
    for t in turns:
        counts[t.status or "ok"] = counts.get(t.status or "ok", 0) + 1
    first = turns[0]
    heard = next((t.heard for t in turns if (t.heard or "").strip()), "")
    reply = next((t.reply for t in reversed(turns) if (t.reply or "").strip()), "")
    people = sorted({str(t.speaker.get("person") or t.speaker.get("as") or "") for t in turns} - {""})
    agents = sorted({str(t.wake.get("agent") or "") for t in turns} - {""})
    return {"id": sid, "device": first.device, "room": next((t.room for t in turns if t.room), ""),
            "source": first.source, "started_at": first.started_at,
            "last_at": max(t.updated_at or t.started_at for t in turns), "turns": len(turns), "statuses": counts,
            "problems": sum(n for s, n in counts.items() if s not in OK_STATUSES),
            "in_progress": counts.get("in_progress", 0) > 0, "first_heard": heard[:200], "last_reply": reply[:200],
            "brains": sorted({t.brain for t in turns} - {""}), "people": people, "agents": agents,
            "web_user": str(first.wake.get("user") or "") if first.device == "web" else "",
            "cost": round(sum(float((t.cost or {}).get("total") or 0) for t in turns), 6)}
