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
            "next_offset": nxt if nxt < total else None, "devices": devices, "rooms": rooms, "statuses": STATUSES}


def session_detail(log: TurnLog, sid: str) -> dict[str, Any] | None:
    summary, turns = log.session(sid)
    if summary is None:
        return None
    timers, _ = log.timer_events(device=summary["device"], since=summary["started_at"] - TIMERS_BEFORE_S,
                                 until=summary["last_at"] + TIMERS_AFTER_S, limit=200)
    return {"ok": True, "session": summary, "turns": [asdict(t) for t in turns], "timers": timers[::-1]}


def costs_page(log: TurnLog, q: Mapping[str, Any], timezone: str = "") -> dict[str, Any]:
    """What the exchanges the filters match cost (#141): in all, by month, person, model, device and day, and the
    costliest conversations (costs.report). Live turns only unless ?source= says otherwise. ?range= (month,
    last-month, 30d, year, all) is worked out in the house's time zone."""
    from .costs import range_bounds, report
    f = parse_filters(q)
    if q.get("range"):                  # a range in the house's time zone, whatever the browser's (#141)
        since, until = range_bounds(str(q["range"]), timezone)
        f.update({k: v for k, v in (("since", since), ("until", until)) if v is not None})
    top = max(1, min(100, int(q.get("top") or 20)))
    return {"ok": True, **report(log.cost_rows(**f), timezone, top=top)}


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
