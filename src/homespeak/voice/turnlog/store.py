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
`timer_events` (set, rang, stopped, cancelled...): the timer stores delete what is over.

Retention (item 275): audio goes after `turns.keep_audio_days` (14), the text after `turns.keep_text_days` (90): a turn
row (what was heard, the reply, tool calls and results, the model's responses), its audio if still there, timer
history and kept follow-up history older than that are deleted, a batch at a time (retention.py). A turn promoted to an
eval case keeps its text and audio. What a pruned turn cost stays in `cost_ledger` (dollars, its conversation id, whom
it was charged to; no text), so the Cost and Monthly summary pages keep their months."""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping

from ..audio import wav_bytes
from ..brains.base import TurnEvent
from .cost import Prices, summarize, turn_cost, user_of, zone

COLUMNS = ["id", "started_at", "source", "device", "room", "brain", "models", "prompt_hash", "entities_hash",
           "toolset_version", "fw", "heard", "partials", "reply", "tool_calls", "llm", "latency", "audio_in",
           "audio_out", "error", "rating", "note", "promoted", "wake", "speaker", "session", "status", "ended",
           "updated_at", "usage", "user", "cost", "cost_usd", "hearing"]
JSON_COLS = {"models", "partials", "tool_calls", "llm", "latency", "wake", "speaker", "usage", "cost", "hearing"}
NUM_COLS = {"started_at", "rating", "promoted", "updated_at", "cost_usd"}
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
DAY_S = 86400.0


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
    # what the speech calls metered (cost.py): {metered: True, stt: [{model, seconds, keyterms}], tts: [{model,
    # chars}]}; {} on rows from before the meter
    usage: dict[str, Any] = field(default_factory=dict)
    user: str = ""                # whom the turn is charged to (cost.user_of), "" if nobody is known
    cost: dict[str, Any] = field(default_factory=dict)       # cost.turn_cost: dollars by part and model
    cost_usd: float = 0.0
    # how sure the STT was of what was heard (item 264), one entry per exchange: {words: [[text, logprob]], mean,
    # unsure: [words under the floor], weak, dropped: first words taken as the wake word's end}; text, like heard
    hearing: list[dict[str, Any]] = field(default_factory=list)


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


def metered_usage(tts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """A turn's `usage` with the meter on (cost.py): what its speech calls sent, filled in as it goes."""
    return {"metered": True, "stt": [], "tts": list(tts or [])}


class Recorder:
    """Collects a turn's events into a TurnRecord and derives per-stage latencies (ms)."""

    # events after which the row is written again at once; partial transcripts at most every PARTIAL_FLUSH_S
    FLUSH_ON = {"heard_final", "heard_scores", "llm_response", "tool_call", "tool_result", "reply_done", "error"}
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
        if not rec.usage.get("metered"):
            rec.usage = {**metered_usage(), **rec.usage, "metered": True}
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
                    break
            if isinstance(ev.data.get("usage"), dict):   # a paid call the tool made (a web search's model, #141)
                r.usage.setdefault("calls", []).append(dict(ev.data["usage"], tool=ev.data.get("name", "")))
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
        elif k == "heard_scores":
            r.hearing.append(dict(ev.data))
        elif k == "stt_usage":
            r.usage.setdefault("stt", []).append(dict(ev.data))
        elif k == "tts_usage":
            r.usage.setdefault("tts", []).append(dict(ev.data))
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
    def __init__(self, path: str | Path | None, audio_dir: str | Path | None = None, prices: Prices | None = None):
        self.prices = prices or Prices()
        self.db = sqlite3.connect(str(path) if path else ":memory:", check_same_thread=False)
        # a new file frees what the text retention deletes a step at a time (vacuum_step); an older one is converted
        # once at start (enable_incremental_vacuum). Before any table, or it only takes effect at a VACUUM.
        self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        # what the page shows of the retention (turns.keep_text_days and keep_audio_days; the server sets it)
        self.retention: dict[str, Any] = {}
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
        self.db.execute("CREATE INDEX IF NOT EXISTS turns_user ON turns(user, started_at)")
        self.db.execute("CREATE TABLE IF NOT EXISTS conversations (key TEXT PRIMARY KEY, session TEXT, device TEXT, "
                        "started_at REAL, last_at REAL, history TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS timer_events (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, "
                        "kind TEXT, item TEXT, device TEXT, event TEXT, name TEXT, detail TEXT)")
        self.db.execute("CREATE INDEX IF NOT EXISTS timer_events_at ON timer_events(at)")
        self.db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        # speech the page asked for outside any turn (a reply read out, a voice preview): what it was billed on
        # ({model, chars}), priced with the turns' list when summed (#141)
        self.db.execute("CREATE TABLE IF NOT EXISTS speech_spend (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, "
                        "kind TEXT, user TEXT, usage TEXT)")
        self.db.execute("CREATE INDEX IF NOT EXISTS speech_spend_at ON speech_spend(at)")
        # what turns pruned by the text retention cost (no text: when, which conversation, whom, the cost.py dict)
        self.db.execute("CREATE TABLE IF NOT EXISTS cost_ledger (id TEXT PRIMARY KEY, at REAL, source TEXT, "
                        "session TEXT, user TEXT, cost TEXT)")
        self.db.execute("CREATE INDEX IF NOT EXISTS cost_ledger_at ON cost_ledger(at)")
        self.db.commit()
        self._backfill()
        self.set_prices(self.prices)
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

    # ---------------------------------------------------------------- cost (cost.py)
    def set_prices(self, prices: Prices) -> int:
        """Use this price list from now on. Rows not priced yet (from before the cost columns), and every row when
        the list changed since they were priced, are priced again: the model's cost is what OpenRouter charged and
        stays; speech is priced by the list. Returns how many rows were priced."""
        self.prices = prices
        sig = prices.signature()
        row = self.db.execute("SELECT value FROM meta WHERE key = 'prices'").fetchone()
        where = "" if row is None or row[0] != sig else " WHERE cost_usd IS NULL"
        n = self.reprice(where)
        self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('prices', ?)", (sig,))
        self.db.commit()
        return n

    def reprice(self, where: str = "") -> int:
        cur = self.db.execute(f"SELECT {', '.join(COLUMNS)} FROM turns{where}")
        n = 0
        while True:
            rows = cur.fetchmany(500)
            if not rows:
                break
            out = []
            for rec in map(self._row, rows):
                c = turn_cost(rec, self.prices)
                out.append((json.dumps(c), c["usd"], user_of(rec), rec.id))
            self.db.executemany("UPDATE turns SET cost = ?, cost_usd = ?, user = ? WHERE id = ?", out)
            n += len(out)
        self.db.commit()
        return n

    def cost_summary(self, since: float | None = None, until: float | None = None, tz: str | None = None,
                     source: str = "live", user: str | None = None) -> dict[str, Any]:
        """The Cost and Monthly summary pages: the range in all, per user, per month (cost.summarize)."""
        where, args = self._where(source=source, since=since, until=until)
        if user is not None:
            where += (" AND " if where else " WHERE ") + "COALESCE(user, '') = ?"
            args.append(user)
        cur = self.db.execute(f"SELECT started_at, session, COALESCE(user, ''), cost FROM turns{where} "
                              "ORDER BY started_at", args)

        def rows():
            while True:
                chunk = cur.fetchmany(500)
                if not chunk:
                    break
                for started, session, u, cost in chunk:
                    try:
                        c = json.loads(cost) if cost else {}
                    except ValueError:
                        c = {}
                    yield float(started or 0), session or "", u, c
            yield from self._ledger_rows(source, since, until, user)
            if source in ("live", "", None):        # page speech is live; an eval run has none
                yield from self._spend_rows(since, until, user)
        return summarize(rows(), zone(tz))

    def add_speech_spend(self, kind: str, usage: list[dict[str, Any]], user: str = "",
                         at: float | None = None) -> None:
        """Speech the page asked for outside any turn (kind speak: a reply read out; preview: the agent editor's
        voice preview), as tts_usage entries. Summed with the turns (no turn, no conversation)."""
        if not usage:
            return
        self.db.execute("INSERT INTO speech_spend (at, kind, user, usage) VALUES (?,?,?,?)",
                        (at or time.time(), kind, user or "", json.dumps(usage)))
        self.db.commit()

    def _spend_rows(self, since: float | None, until: float | None,
                    user: str | None) -> Iterator[tuple[float, str, str, dict[str, Any]]]:
        conds, args = [], []
        if since is not None:
            conds.append("at >= ?")
            args.append(float(since))
        if until is not None:
            conds.append("at < ?")
            args.append(float(until))
        if user is not None:
            conds.append("COALESCE(user, '') = ?")
            args.append(user)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        for at, kind, u, usage in self.db.execute(
                f"SELECT at, kind, user, usage FROM speech_spend{where} ORDER BY at, id", args).fetchall():
            try:
                tts = json.loads(usage or "[]")
            except ValueError:
                tts = []
            rec = TurnRecord(id="", started_at=float(at or 0), device="web", brain=str(kind or "speak"),
                             usage={"metered": True, "stt": [], "tts": tts if isinstance(tts, list) else []})
            yield float(at or 0), "", u or "", turn_cost(rec, self.prices)

    def _ledger_rows(self, source: str | None, since: float | None, until: float | None,
                     user: str | None) -> Iterator[tuple[float, str, str, dict[str, Any]]]:
        """Pruned turns' costs, as cost_summary's rows (their conversations are gone, so not in cost_sessions)."""
        conds, args = [], []
        if source:
            conds.append("source = ?")
            args.append(source)
        if since is not None:
            conds.append("at >= ?")
            args.append(float(since))
        if until is not None:
            conds.append("at < ?")
            args.append(float(until))
        if user is not None:
            conds.append("COALESCE(user, '') = ?")
            args.append(user)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        cur = self.db.execute(f"SELECT at, session, COALESCE(user, ''), cost FROM cost_ledger{where} ORDER BY at", args)
        while True:
            chunk = cur.fetchmany(500)
            if not chunk:
                return
            for at, session, u, cost in chunk:
                try:
                    c = json.loads(cost) if cost else {}
                except ValueError:
                    c = {}
                yield float(at or 0), session or "", u, c if isinstance(c, dict) else {}

    def cost_sessions(self, since: float | None = None, until: float | None = None, source: str = "live",
                      user: str | None = None, sort: str = "recent", limit: int = 50,
                      offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        """Conversations with what they cost and whom: ([row], how many in all). sort: recent | cost. With `user`,
        each conversation's turns, cost and people are that person's only, so the rows add up to their total."""
        where, args = self._where(source=source, since=since, until=until)
        if user is not None:
            where += (" AND " if where else " WHERE ") + "COALESCE(user, '') = ?"
            args.append(user)
        base = (f"SELECT session, MIN(started_at) AS first, MAX(started_at) AS last, COUNT(*) AS n, "
                f"SUM(COALESCE(cost_usd, 0)) AS usd, MIN(device), GROUP_CONCAT(DISTINCT COALESCE(user, '')), "
                f"MAX(room) FROM turns{where} GROUP BY session")
        total = self.db.execute(f"SELECT COUNT(*) FROM ({base})", args).fetchone()[0]
        order = "usd DESC, last DESC" if sort == "cost" else "last DESC"
        out = []
        for sid, first, last, n, usd, device, users, room in self.db.execute(
                f"{base} ORDER BY {order} LIMIT ? OFFSET ?", (*args, int(limit), int(offset))):
            out.append({"id": sid, "started_at": first, "last_at": last, "turns": n, "usd": round(usd or 0, 6),
                        "device": device or "", "room": room or "",
                        "users": sorted(set((users or "").split(",")) - {""}),
                        "unattributed": "" in (users or "").split(",")})
        return out, total

    def cost_users(self, source: str = "live") -> list[str]:
        return [r[0] for r in self.db.execute(
            "SELECT DISTINCT COALESCE(user, '') FROM turns WHERE source = ? ORDER BY 1", (source,))]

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
        rec.updated_at = time.time()
        rec.user = user_of(rec)
        try:
            rec.cost = turn_cost(rec, self.prices)
        except Exception:  # noqa: BLE001 - a price can't fail the row
            import logging
            logging.getLogger(__name__).exception("turn cost")
            rec.cost = {}
        rec.cost_usd = float(rec.cost.get("usd") or 0)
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
                d[c] = {} if c in ("models", "latency", "wake", "speaker", "usage", "cost") else []
        for c in ("rating", "promoted"):
            d[c] = int(d[c] or 0)
        d["updated_at"] = float(d["updated_at"] or 0)
        d["cost_usd"] = float(d["cost_usd"] or 0)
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

    # ---------------------------------------------------------------- text retention (item 275; retention.py)
    @staticmethod
    def text_cutoff(keep_days: float, now: float | None = None) -> float | None:
        """Rows that started before this go; None: keep_days 0 or less keeps the text for good."""
        if not keep_days or keep_days <= 0:
            return None
        return (now or time.time()) - float(keep_days) * DAY_S

    def text_purge_counts(self, keep_days: float, now: float | None = None) -> dict[str, int]:
        """What purge_text_batch would delete, without deleting it (the dry-run line at start)."""
        cutoff = self.text_cutoff(keep_days, now)
        if cutoff is None:
            return {"turns": 0, "sessions": 0, "timer_events": 0, "promoted_kept": 0}
        turns, sessions = self.db.execute(
            "SELECT COUNT(*), COUNT(DISTINCT session) FROM turns WHERE started_at < ? AND COALESCE(promoted, 0) = 0",
            (cutoff,)).fetchone()
        gone = self.db.execute(
            "SELECT COUNT(DISTINCT session) FROM turns t WHERE started_at < ? AND COALESCE(promoted, 0) = 0 AND NOT "
            "EXISTS (SELECT 1 FROM turns k WHERE k.session = t.session AND (k.started_at >= ? OR "
            "COALESCE(k.promoted, 0) != 0))", (cutoff, cutoff)).fetchone()[0]
        timers = self.db.execute("SELECT COUNT(*) FROM timer_events WHERE at < ?", (cutoff,)).fetchone()[0]
        kept = self.db.execute("SELECT COUNT(*) FROM turns WHERE started_at < ? AND COALESCE(promoted, 0) != 0",
                               (cutoff,)).fetchone()[0]
        return {"turns": turns, "sessions": gone, "timer_events": timers, "promoted_kept": kept}

    def purge_text_batch(self, keep_days: float, now: float | None = None, limit: int = 500) -> dict[str, int]:
        """Delete up to `limit` turn rows that started more than keep_days ago (oldest first) and up to `limit` timer
        events from then, in one short transaction, so the voice path's writes wait for at most one batch. A
        promoted turn (an eval case) is kept, text and audio, as purge_audio keeps its audio. A deleted turn's audio
        files go with it; its cost goes to cost_ledger. A conversation is gone once none of its turns is left
        (conversations are their turns); kept follow-up history from before the cutoff goes too (it is dropped
        after an hour anyway, so a conversation still in its window is never touched). Returns what it deleted:
        {turns, sessions (conversations left with no turn), timer_events, audio_files}."""
        out = {"turns": 0, "sessions": 0, "timer_events": 0, "audio_files": 0}
        cutoff = self.text_cutoff(keep_days, now)
        if cutoff is None:
            return out
        rows = self.db.execute(
            "SELECT id, started_at, source, session, user, cost, audio_in, audio_out FROM turns WHERE started_at < ? "
            "AND COALESCE(promoted, 0) = 0 ORDER BY started_at, id LIMIT ?", (cutoff, int(limit))).fetchall()
        files = []
        with self.db:                       # one transaction: all of the batch or none of it
            if rows:
                self.db.executemany("INSERT OR REPLACE INTO cost_ledger (id, at, source, session, user, cost) "
                                    "VALUES (?,?,?,?,?,?)",
                                    [(tid, at, src, ses, u, cost or "{}") for tid, at, src, ses, u, cost, _, _ in rows])
                self.db.executemany("DELETE FROM turns WHERE id = ?", [(r[0],) for r in rows])
                sessions = {r[3] for r in rows if r[3]}
                out["turns"] = len(rows)
                out["sessions"] = sum(1 for sid in sessions if not self.db.execute(
                    "SELECT 1 FROM turns WHERE session = ? LIMIT 1", (sid,)).fetchone())
                files = [n for r in rows for n in (r[6], r[7]) if n]
            out["timer_events"] = self.db.execute(
                "DELETE FROM timer_events WHERE id IN (SELECT id FROM timer_events WHERE at < ? ORDER BY at LIMIT ?)",
                (cutoff, int(limit))).rowcount
            self.db.execute("DELETE FROM conversations WHERE last_at < ?", (cutoff,))
        if self.audio_dir:
            for name in files:              # after the commit: a file without its row can't be played anyway
                p = self.audio_dir / name
                if "/" not in name and p.exists():
                    p.unlink()
                    out["audio_files"] += 1
        return out

    def vacuum_mode(self) -> int:
        """SQLite's auto_vacuum: 0 none, 1 full, 2 incremental."""
        return int(self.db.execute("PRAGMA auto_vacuum").fetchone()[0])

    def enable_incremental_vacuum(self) -> bool:
        """Once, at start, before the server listens: a turn log made before retention has auto_vacuum off, so the
        space deleted rows leave is reused but never given back. A VACUUM (it rewrites the file, a moment for a few
        MB of text) turns incremental vacuum on. Returns whether it ran; a busy file is left for the next start."""
        if self.vacuum_mode() == 2:
            return False
        self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        self.db.execute("VACUUM")
        return self.vacuum_mode() == 2

    def vacuum_step(self, pages: int = 1000) -> int:
        """Give back up to `pages` free pages (4 KB each) to the file system. Returns the free pages left."""
        if self.vacuum_mode() != 2:
            return 0
        self.db.execute(f"PRAGMA incremental_vacuum({int(pages)})").fetchall()
        self.db.commit()
        return int(self.db.execute("PRAGMA freelist_count").fetchone()[0])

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
            "usd": round(sum(t.cost_usd or 0 for t in turns), 6), "users": sorted({t.user for t in turns} - {""}),
            "web_user": str(first.wake.get("user") or "") if first.device == "web" else ""}
