# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Reading the turn log over HTTP: the voice page's /api/turns (admin sign-in or Basic) and the control API's
/turns, /conversations, /timer-history and /costs, which core's Reports pages read (a signed-in person only). The
same filters everywhere: device, room, session, since/until (epoch seconds), status (comma separated, or
`problems`), q (text in what was heard, the reply, tool calls, errors), source (live by default; `all`)."""
from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any, Mapping

from aiohttp import web

from .store import STATUSES, TurnLog, page_args, parse_filters

# timer events shown with a conversation: from a little before its first turn to a while after its last
TIMERS_BEFORE_S = 5.0
TIMERS_AFTER_S = 60.0


def bad_request(e: Exception) -> web.Response:
    return web.json_response({"ok": False, "error": f"bad query: {e}"}, status=400)


def turns_page(log: TurnLog, q: Mapping[str, Any]) -> dict[str, Any]:
    f = parse_filters(q)
    limit, offset = page_args(q)
    turns = log.query(limit=limit, offset=offset, **f)
    total = log.count(**f)
    nxt = offset + len(turns)
    return {"ok": True, "turns": [asdict(t) for t in turns], "total": total, "limit": limit, "offset": offset,
            "next_offset": nxt if nxt < total else None}


def sessions_page(log: TurnLog, q: Mapping[str, Any]) -> dict[str, Any]:
    f = parse_filters(q)
    limit, offset = page_args(q, default=30)
    limit = min(limit, 200)          # each conversation brings all its turns
    sessions, total = log.sessions(limit=limit, offset=offset, **f)
    nxt = offset + len(sessions)
    devices = [r[0] for r in log.db.execute("SELECT DISTINCT device FROM turns WHERE device != '' ORDER BY device")]
    rooms = [r[0] for r in log.db.execute("SELECT DISTINCT room FROM turns WHERE room != '' ORDER BY room")]
    return {"ok": True, "sessions": sessions, "total": total, "limit": limit, "offset": offset,
            "next_offset": nxt if nxt < total else None, "devices": devices, "rooms": rooms, "statuses": STATUSES,
            "retention": log.retention}


def session_detail(log: TurnLog, sid: str) -> dict[str, Any] | None:
    summary, turns = log.session(sid)
    if summary is None:
        return None
    timers, _ = log.timer_events(device=summary["device"], since=summary["started_at"] - TIMERS_BEFORE_S,
                                 until=summary["last_at"] + TIMERS_AFTER_S, limit=200)
    return {"ok": True, "session": summary, "turns": [asdict(t) for t in turns], "timers": timers[::-1]}


def timers_page(log: TurnLog, q: Mapping[str, Any]) -> dict[str, Any]:
    limit, offset = page_args(q, default=100)
    since = float(q["since"]) if q.get("since") else None
    until = float(q["until"]) if q.get("until") else None
    events, total = log.timer_events(device=str(q.get("device") or ""), kind=str(q.get("kind") or ""),
                                     item=str(q.get("item") or ""), since=since, until=until,
                                     limit=limit, offset=offset)
    nxt = offset + len(events)
    return {"ok": True, "events": events, "total": total, "limit": limit, "offset": offset,
            "next_offset": nxt if nxt < total else None}


async def export(req: web.Request, log: TurnLog) -> web.StreamResponse:
    """Every matching turn, oldest first, one JSON object a line (no audio: its file names only)."""
    try:
        f = parse_filters(req.query)
    except ValueError as e:
        return bad_request(e)
    resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson", "Cache-Control": "no-store",
                                       "Content-Disposition": 'attachment; filename="turns.jsonl"'})
    await resp.prepare(req)
    buf: list[str] = []
    for t in log.iter_turns(**f):
        buf.append(json.dumps(asdict(t), default=str))
        if len(buf) >= 100:
            await resp.write(("\n".join(buf) + "\n").encode())
            buf = []
    if buf:
        await resp.write(("\n".join(buf) + "\n").encode())
    await resp.write_eof()
    return resp


def audio_file(log: TurnLog, name: str) -> Path | None:
    """A turn's WAV by its name (<id>.in.wav / <id>.out.wav), never a path outside the audio folder."""
    if not log.audio_dir or "/" in name or "\\" in name or ".." in name or not name.endswith(".wav"):
        return None
    p = log.audio_dir / name
    return p if p.is_file() else None


def _range(q: Mapping[str, Any], tz: str | None = None) -> dict[str, Any]:
    """?range= (month, last-month, 7d, 30d, year, all: worked out in the house's time zone, #141) or
    ?since=&until=; ?source=; ?user=."""
    from .cost import range_bounds, zone
    out: dict[str, Any] = {}
    for k in ("since", "until"):
        v = str(q.get(k) or "").strip()
        if v:
            out[k] = float(v)
    if str(q.get("range") or "").strip():
        since, until = range_bounds(str(q["range"]).strip(), zone(tz))
        out.update({k: v for k, v in (("since", since), ("until", until)) if v is not None})
    src = q.get("source")
    out["source"] = "live" if src is None else ("" if str(src) in ("", "all", "*") else str(src))
    if "user" in q:
        out["user"] = str(q.get("user") or "")[:200]
    return out


def cost_page(log: TurnLog, q: Mapping[str, Any], tz: str | None = None) -> dict[str, Any]:
    """The Cost and Monthly summary pages: the range's total, per user, per part and model, and per month (in
    the house's time zone). ?since=&until= (epoch seconds), ?user= (one person; "" is nobody known)."""
    f = _range(q, tz)
    out = log.cost_summary(tz=tz, **f)
    return {"ok": True, **out, "people": log.cost_users(f["source"] or "live"), "timezone": tz or "UTC"}


def cost_sessions_page(log: TurnLog, q: Mapping[str, Any], tz: str | None = None) -> dict[str, Any]:
    """Conversations with what each cost and whom it was for: ?sort=recent|cost, the range and ?user=, paged."""
    f = _range(q, tz)
    limit, offset = page_args(q, default=50)
    limit = min(limit, 200)
    sort = "cost" if q.get("sort") == "cost" else "recent"
    rows, total = log.cost_sessions(sort=sort, limit=limit, offset=offset, **f)
    nxt = offset + len(rows)
    return {"ok": True, "sessions": rows, "total": total, "limit": limit, "offset": offset,
            "next_offset": nxt if nxt < total else None}
