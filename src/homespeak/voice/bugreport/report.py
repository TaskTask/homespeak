# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Filing a bug by voice (#160, D122): "report a bug" on any voice device opens a GitHub issue about the turn
before it on that device, and the device says "Filed bug 150."

What is reported: the previous finished exchange on the device (the one being complained about: not one still
under way, a wake with nothing heard, a rejected wake, or an earlier bug report) and the "report a bug" exchange
itself, with what was said after the command as the description.

The issue repository is public, so by default (`transcripts: private`) the issue carries no words heard or said and
no tool arguments or results: only the description (redacted), the device, room, firmware and server build, the
time, each turn's status, tool names and timings, the kind of error (`TimeoutError`, never its text), cost, and the
format strings of the server's log calls around the turn without their values (secrets and private details
stripped, redact.py). The whole of it, transcripts included, stays in the turn log:
the report turn's `report_bug` result holds the issue link and the private detail (the reported turn's id and the
log lines as they were, secrets stripped), shown on the Conversations page to a signed-in person only.
`transcripts: redacted` also puts what was heard and said, error text and whole log lines (redacted, and without
any text from the turns' tools) in the issue; tool arguments and results never go.

A stuck loop can't spam: at most `per_hour` and `per_day` issues, and the same reported turn (or the same
description within `dedupe_minutes`) gives back the issue already filed.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ... import __version__
from .github import GitHubIssues, Issue, IssueError
from .logring import LogRing
from .redact import env_secrets, redact, strip_secrets

log = logging.getLogger(__name__)

TOKEN_ENV = "GITHUB_ISSUES_TOKEN"
TOOL_NAME = "report_bug"            # how the report shows in the turn log (a server-handled tool call)
TRANSCRIPTS = ("private", "redacted")
SKIP_STATUSES = {"in_progress", "no_speech", "false_wake"}
LOG_BEFORE_S = 30.0                 # log lines from this long before the reported turn started
MAX_LOOKBACK_S = 6 * 3600.0         # a turn longer ago than this is not "the one before"


class BugReportsError(ValueError):
    pass


@dataclass
class BugReportsConfig:
    """`bug_reports:` in voice.yaml (docs/config.md)."""
    enabled: bool = True
    repo: str = "TaskTask/homespeak"
    labels: list[str] = field(default_factory=lambda: ["bug", "voice-assistant"])
    transcripts: str = "private"
    log_lines: int = 80
    per_hour: int = 4
    per_day: int = 12
    dedupe_minutes: float = 5.0

    @classmethod
    def parse(cls, d: Any) -> "BugReportsConfig":
        if d in (None, True):
            return cls()
        if d is False:
            return cls(enabled=False)
        if not isinstance(d, dict):
            raise BugReportsError("bug_reports: must be a mapping (or false)")
        c = cls()
        unknown = set(d) - set(cls.__dataclass_fields__)
        if unknown:
            raise BugReportsError(f"bug_reports: unknown keys {sorted(unknown)}")
        if "enabled" in d:
            c.enabled = bool(d["enabled"])
        if "repo" in d:
            from .github import REPO_RE
            c.repo = str(d["repo"]).strip()
            if not REPO_RE.match(c.repo):
                raise BugReportsError(f"bug_reports.repo must be owner/name (got {d['repo']!r})")
        if "labels" in d:
            labels = d["labels"] or []
            if isinstance(labels, str):
                labels = [x.strip() for x in labels.split(",")]
            c.labels = [str(x).strip() for x in labels if str(x).strip()][:10]
        if "transcripts" in d:
            c.transcripts = str(d["transcripts"]).strip().lower()
            if c.transcripts not in TRANSCRIPTS:
                raise BugReportsError(f"bug_reports.transcripts must be private or redacted (got {d['transcripts']!r})")
        for k, lo, hi in (("log_lines", 0, 500), ("per_hour", 0, 60), ("per_day", 0, 200)):
            if k in d:
                try:
                    v = int(d[k])
                except (TypeError, ValueError):
                    raise BugReportsError(f"bug_reports.{k} must be a whole number") from None
                if not lo <= v <= hi:
                    raise BugReportsError(f"bug_reports.{k} must be from {lo} to {hi} (got {v})")
                setattr(c, k, v)
        if "dedupe_minutes" in d:
            try:
                c.dedupe_minutes = max(0.0, min(120.0, float(d["dedupe_minutes"])))
            except (TypeError, ValueError):
                raise BugReportsError("bug_reports.dedupe_minutes must be a number") from None
        return c


@dataclass
class Filed:
    """What a report came to: what to say, and the `report_bug` result for the turn log (private)."""
    say: str
    result: dict[str, Any]


def server_build(env: dict[str, str] | None = None) -> str:
    """The image's tag (sha-xxxxxxx, set at build: deploy/Dockerfile), else the package version."""
    env = os.environ if env is None else env
    b = (env.get("HOMESPEAK_BUILD") or "").strip()
    return f"{b} ({__version__})" if b else __version__


def _zone(name: str) -> Any:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return dt.timezone.utc


def when_text(t: float, tz: str) -> str:
    local = dt.datetime.fromtimestamp(t, _zone(tz))
    utc = dt.datetime.fromtimestamp(t, dt.timezone.utc)
    return f"{local:%Y-%m-%d %H:%M:%S %Z} ({utc:%Y-%m-%d %H:%M:%S} UTC)"


def is_report(rec: Any) -> bool:
    return any(c.get("name") == TOOL_NAME for c in (rec.tool_calls or []))


def reported_turn(turnlog: Any, device: str, current_id: str, now: float) -> Any | None:
    """The previous finished exchange on this device (see the module doc), or None."""
    for r in turnlog.query(limit=20, device=device, source="live"):
        if r.id == current_id or r.status in SKIP_STATUSES or is_report(r):
            continue
        if now - r.started_at > MAX_LOOKBACK_S:
            return None
        return r
    return None


_QUOTED = re.compile(r"(['\"])[^'\"\n]+?\1")


def _strings(v: Any, out: list[str], depth: int = 0) -> None:
    if depth > 6:
        return
    if isinstance(v, str):
        if len(v.strip()) >= 3:
            out.append(v.strip())
    elif isinstance(v, dict):
        for x in v.values():
            _strings(x, out, depth + 1)
    elif isinstance(v, (list, tuple)):
        for x in v:
            _strings(x, out, depth + 1)


def turn_texts(turns: list[Any]) -> list[str]:
    """What people said and heard in these turns, and the text their tools saw: what a log line must not repeat
    in a public issue (an announcement, a search query, a reminder are logged as they are said)."""
    out: list[str] = []
    for r in turns:
        for t in [r.heard, r.reply, *(r.partials or [])]:
            for part in re.split(r"\s+/\s+|(?<=[.!?])\s+", t or ""):
                if len(part.strip()) >= 3:
                    out.append(part.strip())
        for c in r.tool_calls or []:
            _strings(c.get("args"), out)
            _strings(c.get("result"), out)
    return sorted({t for t in out if t}, key=len, reverse=True)


def public_line(m: str, texts: list[str], known: list[str]) -> str:
    """A log line for the public issue: the turns' words out, anything quoted out, then redact()."""
    s = strip_secrets(m, known)
    for t in texts:
        if t in s:
            s = s.replace(t, "[said]")
    s = _QUOTED.sub(lambda q: q.group(1) + "[text]" + q.group(1), s)
    return redact(s, known)


def error_kind(error: str) -> str:
    """"RuntimeError: what went wrong" -> "RuntimeError": the kind only, for a private-mode issue."""
    m = re.match(r"^\s*([A-Za-z_][\w.]{0,60})(?::|$)", error or "")
    return m.group(1) if m else "error"


def _tool_line(c: dict[str, Any], cfg: "BugReportsConfig", texts: list[str], known: list[str]) -> str:
    """A tool call for the public issue: its name, time and whether it worked. The error's text only with
    transcripts redacted: it can quote the call's arguments (a name, a place, a calendar event)."""
    res = c.get("result")
    if "result" not in c:
        mark = "never returned"
    elif isinstance(res, dict) and res.get("error"):
        mark = "error" + (": " + public_line(str(res["error"])[:200], texts, known)
                          if cfg.transcripts == "redacted" else "")
    elif isinstance(res, dict) and res.get("ok") is False:
        mark = "not ok"
    else:
        mark = "ok"
    ms = c.get("ms")
    return f"- `{c.get('name')}`" + (f" {ms} ms" if ms is not None else "") + f": {mark}"


def _latency(lat: dict[str, Any]) -> str:
    keep = [(k, v) for k, v in (lat or {}).items() if isinstance(v, (int, float))]
    return ", ".join(f"{k} {round(v)} ms" if not k.endswith("_pct") else f"{k} {v}" for k, v in keep[:14])


def _cost(rec: Any) -> str:
    usd = getattr(rec, "cost_usd", 0) or (rec.cost or {}).get("usd") or 0
    return f"${usd:.4f}" if usd else "not metered"


def _models(rec: Any) -> str:
    m = rec.models or {}
    return ", ".join(f"{k}: {v}" for k, v in m.items() if isinstance(v, str))[:300]


def _turn_section(title: str, rec: Any, cfg: BugReportsConfig, known: list[str], tz: str,
                  texts: list[str]) -> list[str]:
    out = [f"### {title}", "",
           f"- Turn `{rec.id}` at {when_text(rec.started_at, tz)}, status **{rec.status or '?'}**"
           + (f", ended {rec.ended}" if rec.ended else ""),
           f"- Brain {rec.brain or '?'}" + (f" ({_models(rec)})" if _models(rec) else ""),
           f"- Firmware {rec.fw or 'not reported'}"]
    if rec.error:
        err = public_line(rec.error[:300], texts, known) if cfg.transcripts == "redacted" else error_kind(rec.error)
        out.append(f"- Error: `{err}`")
    if cfg.transcripts == "redacted":
        out.append(f"- Heard: {redact(rec.heard or '(nothing)', known)[:500]!r}")
        out.append(f"- Said: {redact(rec.reply or '(nothing)', known)[:800]!r}")
    calls = [c for c in rec.tool_calls or [] if c.get("name") != TOOL_NAME]
    if calls:
        out.append("- Tools:")
        out += ["  " + _tool_line(c, cfg, texts, known) for c in calls[:20]]
    lat = _latency(rec.latency)
    if lat:
        out.append(f"- Timings: {lat}")
    out.append(f"- Cost: {_cost(rec)}")
    return out + [""]


def _title(desc: str, prior: Any | None, device: str, known: list[str]) -> str:
    if desc:
        d = redact(desc, known).strip()
        return ("Voice: " + d[0].upper() + d[1:])[:90]
    if prior is None:
        return f"Voice: bug reported on {device} (no earlier turn found)"
    what = []
    if prior.error:
        what.append(error_kind(prior.error)[:40])
    elif prior.status and prior.status != "ok":
        what.append(prior.status.replace("_", " "))
    tools = [c.get("name") for c in prior.tool_calls or [] if c.get("name")]
    if tools:
        what.append("after " + ", ".join(dict.fromkeys(tools))[:60])
    return (f"Voice: bug reported on {device}" + (f" ({'; '.join(what)})" if what else ""))[:90]


def build_issue(*, cfg: BugReportsConfig, desc: str, device: str, device_name: str, room: str, fw: str, tz: str,
                now: float, current: Any, prior: Any | None, log_lines: list[tuple[float, str, str, str, str]],
                known: list[str] | None = None, build: str | None = None,
                texts: list[str] | None = None) -> tuple[str, str]:
    """(title, markdown body) for the public issue. Pure, so tests can read exactly what would be posted."""
    known = known if known is not None else []
    texts = texts if texts is not None else turn_texts([x for x in (prior, current) if x is not None])
    body = ["_Filed by voice from a Homespeak device with \"report a bug\"._", ""]
    if desc:
        body += ["> " + redact(desc, known).replace("\n", " "), ""]
    body += ["| | |", "|---|---|",
             f"| When | {when_text(now, tz)} |",
             f"| Device | `{device}`" + (f" ({redact(device_name, known)})" if device_name else "") + " |",
             f"| Room | {room or 'none'} |",
             f"| Firmware | {fw or 'not reported'} |",
             f"| Server | {build or server_build()} |",
             f"| Reported turn | " + (f"`{prior.id}`, {round(now - prior.started_at)} s before the report"
                                     if prior is not None else "none found on this device") + " |",
             f"| Report turn | `{current.id}` |", ""]
    if prior is not None:
        body += _turn_section("The turn reported", prior, cfg, known, tz, texts)
    else:
        body += ["No earlier finished turn on this device in the last six hours.", ""]
    if log_lines:
        # private: each line's format string without its values (what the code logged, not what about);
        # redacted: the whole line. Both cleaned.
        private = cfg.transcripts == "private"
        body += [f"### Server log ({len(log_lines)} " + ("log calls, without their values)" if private else "lines)"),
                 "", "```"]
        body += [f"{dt.datetime.fromtimestamp(x[0], dt.timezone.utc):%H:%M:%S}Z {x[1][:4]} {x[2]}: "
                 f"{public_line(x[4] if private else x[3], texts, known)[:400]}".replace("```", "'''")
                 for x in log_lines]
        body += ["```", ""]
    body += ["---", "Transcripts, tool arguments and results stay on the server"
             + (" (here they are redacted)" if cfg.transcripts == "redacted" else "")
             + f": the full detail is turn `{current.id}` on the Homespeak Conversations page. No audio is attached."]
    return _title(desc, prior, device, known), "\n".join(body)


def ring_line(t: float, level: str, name: str, message: str, template: str = "") -> tuple[float, str, str, str, str]:
    """A LogRing entry (tests build them by hand)."""
    return (t, level, name, message, template or message)


class BugReporter:
    """Files the reports, with the limits. `client` makes the GitHubIssues for a token (tests give a fake API)."""

    def __init__(self, cfg: Callable[[], BugReportsConfig], turnlog: Any, logs: LogRing | None = None,
                 env: dict[str, str] | None = None, api: str | None = None,
                 now: Callable[[], float] = time.time, build: str | None = None):
        self._cfg = cfg
        self.turnlog = turnlog
        self.logs = logs
        self.env = os.environ if env is None else env
        self.api = api
        self.now = now
        self.build = build
        self.filed: list[dict[str, Any]] = []     # {at, prior, desc, number, url}: the limits and the de-duplication
        self._lock = asyncio.Lock()               # one report at a time, so a burst can't slip past the limits

    def configured(self) -> bool:
        return bool(self._cfg().enabled and (self.env.get(TOKEN_ENV) or "").strip())

    def _recent(self, within_s: float) -> list[dict[str, Any]]:
        t = self.now()
        return [f for f in self.filed if t - f["at"] <= within_s]

    def _duplicate(self, cfg: BugReportsConfig, prior_id: str, desc: str) -> dict[str, Any] | None:
        for f in reversed(self._recent(cfg.dedupe_minutes * 60)):
            if (f["desc"].lower() == desc.lower()) and (f["prior"] == prior_id or desc):
                return f
        return None

    async def file(self, *, desc: str, device: str, device_name: str, room: str, fw: str, tz: str,
                   current: Any) -> Filed:
        async with self._lock:
            return await self._file(desc, device, device_name, room, fw, tz, current)

    async def _file(self, desc: str, device: str, device_name: str, room: str, fw: str, tz: str,
                    current: Any) -> Filed:
        cfg = self._cfg()
        token = (self.env.get(TOKEN_ENV) or "").strip()
        if not cfg.enabled:
            return Filed("Bug reports are off.", {"ok": False, "off": True})
        if not token:
            return Filed("Bug reports aren't set up yet.", {"ok": False, "not_set_up": True})
        now = self.now()
        prior = reported_turn(self.turnlog, device, current.id, now)
        prior_id = prior.id if prior is not None else ""
        dup = self._duplicate(cfg, prior_id, desc)
        if dup is not None:
            return Filed(f"Already filed as bug {dup['number']}.",
                         {"ok": True, "duplicate": True, "number": dup["number"], "url": dup["url"],
                          "reported_turn": prior_id})
        if len(self._recent(3600)) >= cfg.per_hour or len(self._recent(86400)) >= cfg.per_day:
            log.warning("bug report from %s not filed: over the limit (%s an hour, %s a day)", device,
                        cfg.per_hour, cfg.per_day)
            return Filed("Too many bug reports just now. Try again later.", {"ok": False, "limited": True,
                                                                             "reported_turn": prior_id})
        known = env_secrets(self.env)
        since = (prior.started_at if prior is not None else now) - LOG_BEFORE_S
        lines = self.logs.between(since, now, cfg.log_lines) if self.logs is not None else []
        try:        # every turn in the log's window, on any device: an announcement elsewhere is logged too
            around = self.turnlog.query(limit=500, since=since - 60, source="live")
        except Exception:  # noqa: BLE001
            around = []
        texts = turn_texts([*around, *([prior] if prior is not None else []), current])
        title, body = build_issue(cfg=cfg, desc=desc, device=device, device_name=device_name, room=room, fw=fw,
                                  tz=tz, now=now, current=current, prior=prior, log_lines=lines, known=known,
                                  build=self.build, texts=texts)
        try:
            client = GitHubIssues(token, cfg.repo, **({"api": self.api} if self.api else {}))
            issue: Issue = await client.create(title, body, list(cfg.labels))
        except (IssueError, ValueError) as e:
            log.warning("bug report from %s not filed: %s", device, strip_secrets(str(e), known))
            return Filed("I couldn't file that bug.", {"ok": False, "error": strip_secrets(str(e), known)[:200],
                                                       "reported_turn": prior_id})
        self.filed.append({"at": now, "prior": prior_id, "desc": desc, "number": issue.number, "url": issue.url})
        self.filed = self._recent(86400)
        log.info("bug report from %s filed as #%s", device, issue.number)
        # the private detail, for the Conversations page only (the turn log is never public)
        detail_lines = [f"{dt.datetime.fromtimestamp(x[0], dt.timezone.utc):%H:%M:%S}Z {x[1]} {x[2]}: "
                        f"{strip_secrets(x[3], known)[:1000]}" for x in lines]
        return Filed(f"Filed bug {issue.number}.",
                     {"ok": True, "number": issue.number, "url": issue.url, "repo": cfg.repo, "title": title,
                      "reported_turn": prior_id, "reported_session": prior.session if prior is not None else "",
                      "transcripts": cfg.transcripts, "log": detail_lines})
