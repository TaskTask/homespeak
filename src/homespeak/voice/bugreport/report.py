# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Filing a bug by voice (#160, D123, D145): "report a bug" on any voice device drafts a GitHub issue about the turn
before it on that device and asks "Should I file it on GitHub?"; only "yes" (or "file it") posts it, and the device
says "Filed bug 150." "No", anything else said, or three minutes without an answer drops the draft unposted.

What is reported: the previous finished exchange on the device (the one being complained about: not one still
under way, a wake with nothing heard, a rejected wake, or an earlier bug report) and the "report a bug" exchange
itself, with what was said after the command as the description.

The issue repository is public, so by default (`transcripts: private`) the issue carries no words heard or said and
no tool arguments or results, and the spoken description stays private too (the title is a summary from the
turn's status and tools): only the device, room, firmware and server build, the
time, each turn's status, tool names and timings, the kind of error (`TimeoutError`, never its text), cost, and the
format strings of the server's log calls around the turn without their values (secrets and private details
stripped, redact.py). The whole of it, transcripts included, stays in the turn log:
the report turn's `report_bug` result holds the issue link and the private detail (the reported turn's id and the
log lines as they were, secrets stripped), shown on the Conversations page to a signed-in person only.
`transcripts: redacted` also puts the description (as the title), what was heard and said, the error text and
whole log lines (redacted, and without any text from the turns' tools) in the issue; tool arguments and results
never go. Everything spoken is made inert markdown (no @mentions, #references, links, images or HTML).

A stuck loop can't spam: at most `per_hour` and `per_day` attempts (a failed one counts, and one cut short by a
barge-in still finishes and counts), and the same reported turn or the same description within `dedupe_minutes`
gives back the issue already filed.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from ... import __version__
from .github import GitHubIssues, Issue, IssueError
from .logring import LogRing
from .redact import env_secrets, redact, strip_secrets

log = logging.getLogger(__name__)

TOKEN_ENV = "GITHUB_ISSUES_TOKEN"        # set under Settings > Integrations, GitHub; read at each report
NOT_SET_UP = "Bug reports aren't set up yet. Add GitHub under Settings, Integrations."
TOOL_NAME = "report_bug"            # how the report shows in the turn log (a server-handled tool call): the draft
FILE_TOOL = "file_bug"              # "yes": the draft posted
CANCEL_TOOL = "cancel_bug"          # "no": the draft dropped
REPORT_TOOLS = {TOOL_NAME, FILE_TOOL, CANCEL_TOOL}
DRAFT_TTL_S = 180.0                 # a draft not answered by then goes, unfiled
DRAFT_SAY = "I've drafted a bug report about the last turn. Should I file it on GitHub?"
CANCEL_SAY = "OK, I won't file it."
NO_DRAFT_SAY = "There's no bug report waiting to file."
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
class Draft:
    """A report written and not yet posted: what "yes" files, exactly as it was drafted (D145)."""
    at: float
    device: str
    desc: str
    prior: str               # the reported turn's id ("" if none was found)
    session: str
    turn: str                # the "report a bug" turn's id
    title: str
    body: str
    transcripts: str
    log: list[str] = field(default_factory=list)     # the private detail, for the turn log only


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
    return any(c.get("name") in REPORT_TOOLS for c in (rec.tool_calls or []))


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
_PLACEHOLDER = re.compile(r"\[[a-z]+\]")
_MD = re.compile(r"([\\`*_()!<>|~{}])")


def md_text(s: str) -> str:
    """Spoken or device text made inert in the issue's markdown: no links, images, HTML, tables broken, @mentions
    that notify anyone, or #123 cross-references."""
    s = _MD.sub(r"\\\1", str(s or "").replace("\r", " ").replace("\n", " "))
    return s.replace("@", "@\u200b").replace("#", "#\u200b")


def code(s: Any) -> str:
    """Text for inside a `code span`: markdown doesn't render there, so only backticks and line breaks go."""
    return str(s or "").replace("`", "'").replace("\r", " ").replace("\n", " ")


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
    """A log line for the public issue: redact() first (so a turn's word inside a phone number can't break the
    pattern), then the turns' words and anything quoted out, then redact() again. Short words only as whole words."""
    s = strip_secrets(m, known)
    for t in texts:                      # long texts as they were said, before redact() changes the line
        if len(t) >= 8 and t in s:
            s = s.replace(t, "[said]")
    s = redact(s, known)
    forms = {redact(t, known) for t in texts} | set(texts)    # and as redact() leaves them ("call Sam at [phone]")
    for t in sorted((f for f in forms if len(f.strip("[]. ")) >= 3 and not _PLACEHOLDER.fullmatch(f)),
                    key=len, reverse=True):
        if len(t) < 8:
            s = re.sub(r"(?<!\w)" + re.escape(t) + r"(?!\w)", "[said]", s)
        elif t in s:
            s = s.replace(t, "[said]")
    s = _QUOTED.sub(lambda q: q.group(1) + "[text]" + q.group(1), s)
    return redact(s, known)


def error_kind(error: str) -> str:
    """"RuntimeError: what went wrong" -> "RuntimeError": the kind only, never the text."""
    m = re.match(r"^\s*([A-Za-z_][\w.]{0,60})(?::|$)", error or "")
    return m.group(1) if m else "error"


def _tool_line(c: dict[str, Any]) -> str:
    """A tool call for the public issue: its name, time and whether it worked; never its error's text, which is
    part of its result (it can quote a name, a place, a calendar event)."""
    res = c.get("result")
    if "result" not in c:
        mark = "never returned"
    elif isinstance(res, dict) and res.get("error"):
        mark = "error"
    elif isinstance(res, dict) and res.get("ok") is False:
        mark = "not ok"
    else:
        mark = "ok"
    ms = c.get("ms")
    return f"- `{code(c.get('name'))}`" + (f" {ms} ms" if ms is not None else "") + f": {mark}"


def _latency(lat: dict[str, Any]) -> str:
    keep = [(k, v) for k, v in (lat or {}).items() if isinstance(v, (int, float))]
    return ", ".join(f"{k} {round(v)} ms" if not k.endswith("_pct") else f"{k} {v}" for k, v in keep[:14])


def _cost(rec: Any) -> str:
    usd = getattr(rec, "cost_usd", 0) or (rec.cost or {}).get("usd") or 0
    return f"${usd:.4f}" if usd else "not metered"


def _models(rec: Any) -> str:
    m = rec.models or {}
    return ", ".join(f"{k}: {v}" for k, v in m.items() if isinstance(v, str))[:300]


def _clean(s: str, known: list[str], n: int = 200) -> str:
    """A field from the device or the config (room, firmware, why it ended): cleaned, then made inert."""
    return md_text(redact(str(s or ""), known)[:n])


def _turn_section(title: str, rec: Any, cfg: BugReportsConfig, known: list[str], tz: str,
                  texts: list[str]) -> list[str]:
    out = [f"### {title}", "",
           f"- Turn `{code(rec.id)}` at {when_text(rec.started_at, tz)}, status **{md_text(rec.status or '?')}**"
           + (f", ended {_clean(rec.ended, known, 60)}" if rec.ended else ""),
           f"- Brain {_clean(rec.brain or '?', known, 60)}" + (f" ({_clean(_models(rec), known, 300)})"
                                                               if _models(rec) else ""),
           f"- Firmware {_clean(rec.fw, known, 80) if rec.fw else 'not reported'}"]
    if rec.error:
        err = public_line(rec.error, texts, known)[:300] if cfg.transcripts == "redacted" else error_kind(rec.error)
        out.append(f"- Error: {md_text(err)}")
    if cfg.transcripts == "redacted":
        out.append(f"- Heard: {md_text(redact(rec.heard or '(nothing)', known)[:500])}")
        out.append(f"- Said: {md_text(redact(rec.reply or '(nothing)', known)[:800])}")
    calls = [c for c in rec.tool_calls or [] if c.get("name") not in REPORT_TOOLS]
    if calls:
        out.append("- Tools:")
        out += ["  " + _tool_line(c) for c in calls[:20]]
    lat = _latency(rec.latency)
    if lat:
        out.append(f"- Timings: {lat}")
    out.append(f"- Cost: {_cost(rec)}")
    return out + [""]


def _title(desc: str, prior: Any | None, device: str, known: list[str], cfg: BugReportsConfig) -> str:
    if desc and cfg.transcripts == "redacted":
        d = redact(desc, known).strip()
        return ("Voice: " + d[0].upper() + d[1:])[:90]
    dev = redact(device, known)[:40]
    if prior is None:
        return f"Voice: bug reported on {dev} (no earlier turn found)"
    what = []
    if prior.error:
        what.append(error_kind(prior.error)[:40])
    elif prior.status and prior.status != "ok":
        what.append(prior.status.replace("_", " "))
    tools = [str(c.get("name")) for c in prior.tool_calls or [] if c.get("name")]
    if tools:
        what.append("after " + ", ".join(dict.fromkeys(tools))[:60])
    return (f"Voice: bug reported on {dev}" + (f" ({'; '.join(what)})" if what else ""))[:90]


def build_issue(*, cfg: BugReportsConfig, desc: str, device: str, device_name: str, room: str, fw: str, tz: str,
                now: float, current: Any, prior: Any | None, log_lines: list[tuple[float, str, str, str, str]],
                known: list[str] | None = None, build: str | None = None,
                texts: list[str] | None = None) -> tuple[str, str]:
    """(title, markdown body) for the public issue. Pure, so tests can read exactly what would be posted."""
    known = known if known is not None else []
    texts = texts if texts is not None else turn_texts([x for x in (prior, current) if x is not None])
    private = cfg.transcripts == "private"
    body = ["_Filed by voice from a Homespeak device with \"report a bug\", drafted and then confirmed._", ""]
    if desc and not private:
        body += ["> " + md_text(redact(desc, known)), ""]
    elif desc:
        body += ["A spoken description was given; it stays with the report turn on the Conversations page.", ""]
    body += ["| | |", "|---|---|",
             f"| When | {when_text(now, tz)} |",
             f"| Device | `{code(redact(device, known)[:60])}`" + (f" ({_clean(device_name, known, 60)})" if device_name else "") + " |",
             f"| Room | {_clean(room, known, 60) if room else 'none'} |",
             f"| Firmware | {_clean(fw, known, 80) if fw else 'not reported'} |",
             f"| Server | {md_text(build or server_build())} |",
             "| Reported turn | " + (f"`{code(prior.id)}`, {round(now - prior.started_at)} s before the report"
                                    if prior is not None else "none found on this device") + " |",
             f"| Report turn | `{code(current.id)}` |", ""]
    if prior is not None:
        body += _turn_section("The turn reported", prior, cfg, known, tz, texts)
    else:
        body += ["No earlier finished turn on this device in the last six hours.", ""]
    if log_lines:
        # private: each line's format string without its values (what the code logged, not what about);
        # redacted: the whole line. Both cleaned.
        body += [f"### Server log ({len(log_lines)} " + ("log calls, without their values)" if private else "lines)"),
                 "", "```"]
        body += [f"{dt.datetime.fromtimestamp(x[0], dt.timezone.utc):%H:%M:%S}Z {x[1][:4]} {x[2][:60]}: "
                 f"{public_line(x[4] if private else x[3], texts, known)[:400]}".replace("`", "'")
                 for x in log_lines]
        body += ["```", ""]
    body += ["---", "Transcripts, tool arguments and results stay on the server"
             + (" (here they are redacted)" if not private else "")
             + f": the full detail is turn `{code(current.id)}` on the Homespeak Conversations page. "
               "No audio is attached."]
    return _title(desc, prior, device, known, cfg), "\n".join(body)


def ring_line(t: float, level: str, name: str, message: str, template: str = "") -> tuple[float, str, str, str, str]:
    """A LogRing entry (tests build them by hand)."""
    return (t, level, name, message, template or message)


class BugReporter:
    """Files the reports, with the limits. `api` points the GitHub client at a fake (tests)."""

    def __init__(self, cfg: Callable[[], BugReportsConfig], turnlog: Any, logs: LogRing | None = None,
                 env: dict[str, str] | None = None, api: str | None = None,
                 now: Callable[[], float] = time.time, build: str | None = None, secrets: Path | None = None):
        self._cfg = cfg
        self.turnlog = turnlog
        self.logs = logs
        self.env = os.environ if env is None else env
        # core's secrets store (data/secrets.yaml): the token is read from it at each report, so one saved or removed
        # under Settings > Integrations counts at once with no restart; the server's own environment wins
        self.secrets = secrets
        self.api = api
        self.now = now
        self.build = build
        # {at, prior, desc, number, url, state}: every attempt (pending, filed, failed) counts toward the limits;
        # a filed one is what de-duplication gives back
        self.filed: list[dict[str, Any]] = []
        self.drafts: dict[str, Draft] = {}        # device -> the report it drafted, waiting for "yes" (D145)
        self._lock = asyncio.Lock()               # one report at a time, so a burst can't slip past the limits
        self._tasks: set[asyncio.Task] = set()

    def enabled(self) -> bool:
        """The words are the server's only while bug reports are on (with or without a token yet)."""
        cfg = self._cfg()
        return bool(cfg is not None and cfg.enabled)

    def token(self) -> str:
        """The environment's GITHUB_ISSUES_TOKEN, else the store's, read now. Never logged."""
        value = (self.env.get(TOKEN_ENV) or "").strip()
        if value or self.secrets is None:
            return value
        try:
            d = yaml.safe_load(Path(self.secrets).read_text()) or {}
        except (OSError, yaml.YAMLError):
            return ""
        return str(d.get(TOKEN_ENV) or "").strip() if isinstance(d, dict) else ""

    def configured(self) -> bool:
        return self.enabled() and bool(self.token())

    def _recent(self, within_s: float) -> list[dict[str, Any]]:
        t = self.now()
        return [f for f in self.filed if t - f["at"] <= within_s]

    def _duplicate(self, cfg: BugReportsConfig, prior_id: str, desc: str) -> dict[str, Any] | None:
        """The same reported turn, or the same description, within dedupe_minutes."""
        for f in reversed(self._recent(cfg.dedupe_minutes * 60)):
            if f["state"] == "failed":
                continue
            if (prior_id and f["prior"] == prior_id) or (desc and f["desc"].lower() == desc.lower()) \
                    or (not prior_id and not desc and not f["prior"]):
                return f
        return None

    # ---------------------------------------------------------------- the draft, then the answer (D145)
    def waiting(self, device: str) -> Draft | None:
        """The draft this device is waiting on an answer for, or None (none, or it has expired: then it goes)."""
        d = self.drafts.get(device)
        if d is not None and self.now() - d.at > DRAFT_TTL_S:
            self.drafts.pop(device, None)
            log.info("bug report draft on %s expired: not filed", device)
            return None
        return d

    def drop(self, device: str) -> Draft | None:
        """The draft goes, unfiled (something else was said, or the device's draft is replaced)."""
        d = self.drafts.pop(device, None)
        if d is not None:
            log.info("bug report draft on %s dropped: not filed", device)
        return d

    async def draft(self, *, desc: str, device: str, device_name: str, room: str, fw: str, tz: str,
                    current: Any) -> Filed:
        """"report a bug": write the issue (title and body exactly as they would be posted) and keep it for this
        device, waiting for "yes". Posts nothing (D145)."""
        async with self._lock:
            return self._draft(desc, device, device_name, room, fw, tz, current)

    def _draft(self, desc: str, device: str, device_name: str, room: str, fw: str, tz: str, current: Any) -> Filed:
        self.drafts.pop(device, None)        # a new report replaces the one waiting
        cfg = self._cfg()
        if cfg is None or not cfg.enabled:
            return Filed("Bug reports are off.", {"ok": False, "off": True})
        token = self.token()
        if not token:
            return Filed(NOT_SET_UP, {"ok": False, "not_set_up": True})
        now = self.now()
        prior = reported_turn(self.turnlog, device, current.id, now)
        prior_id = prior.id if prior is not None else ""
        early = self._refusal(cfg, prior_id, desc, device)
        if early is not None:
            return early
        known = sorted({*env_secrets(self.env), token}, key=len, reverse=True)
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
        # the private detail, for the Conversations page only (the turn log is never public)
        detail = [f"{dt.datetime.fromtimestamp(x[0], dt.timezone.utc):%H:%M:%S}Z {x[1]} {x[2]}: "
                  f"{strip_secrets(x[3], known)[:1000]}" for x in lines]
        d = Draft(at=now, device=device, desc=desc, prior=prior_id,
                  session=prior.session if prior is not None else "", turn=current.id, title=title, body=body,
                  transcripts=cfg.transcripts, log=detail)
        self.drafts[device] = d
        log.info("bug report drafted on %s: waiting for yes", device)
        return Filed(DRAFT_SAY, {"ok": True, "draft": True, "title": title, "body": body, "repo": cfg.repo,
                                 "reported_turn": prior_id, "reported_session": d.session,
                                 "transcripts": cfg.transcripts, "expires_s": round(DRAFT_TTL_S), "log": detail})

    def _refusal(self, cfg: BugReportsConfig, prior_id: str, desc: str, device: str) -> Filed | None:
        """Already filed (or being filed), or over the limits: what to say instead of drafting or posting."""
        dup = self._duplicate(cfg, prior_id, desc)
        if dup is not None:
            if dup["state"] == "pending":
                return Filed("That bug is being filed already.", {"ok": True, "duplicate": True, "pending": True,
                                                                  "reported_turn": prior_id})
            return Filed(f"Already filed as bug {dup['number']}.",
                         {"ok": True, "duplicate": True, "number": dup["number"], "url": dup["url"],
                          "reported_turn": prior_id})
        if len(self._recent(3600)) >= cfg.per_hour or len(self._recent(86400)) >= cfg.per_day:
            log.warning("bug report from %s not filed: over the limit (%s an hour, %s a day)", device,
                        cfg.per_hour, cfg.per_day)
            return Filed("Too many bug reports just now. Try again later.", {"ok": False, "limited": True,
                                                                             "reported_turn": prior_id})
        return None

    def cancel(self, device: str) -> Filed:
        """"no", "never mind": the draft goes and nothing is posted."""
        d = self.drop(device)
        return Filed(CANCEL_SAY, {"ok": True, "dropped": d is not None,
                                  **({"draft_turn": d.turn, "reported_turn": d.prior} if d is not None else {})})

    async def confirm(self, *, device: str) -> Filed:
        """"yes", "file it": post the draft this device is waiting on, as it was drafted. The only path that
        creates an issue."""
        async with self._lock:
            return await self._confirm(device)

    async def _confirm(self, device: str) -> Filed:
        d = self.waiting(device)
        if d is None:
            return Filed(NO_DRAFT_SAY, {"ok": False, "no_draft": True})
        self.drafts.pop(device, None)        # one answer per draft: a second "yes" can't post it again
        cfg = self._cfg()
        if cfg is None or not cfg.enabled:
            return Filed("Bug reports are off.", {"ok": False, "off": True})
        token = self.token()
        if not token:
            return Filed(NOT_SET_UP, {"ok": False, "not_set_up": True})
        early = self._refusal(cfg, d.prior, d.desc, device)
        if early is not None:
            return early
        known = sorted({*env_secrets(self.env), token}, key=len, reverse=True)
        # counted before the call, and the call shielded: a turn cut short (a barge-in, a new wake) can't leave an
        # issue filed but uncounted
        entry = {"at": self.now(), "prior": d.prior, "desc": d.desc, "number": None, "url": "", "state": "pending"}
        self.filed = [*self._recent(86400), entry]
        task = asyncio.ensure_future(self._create(entry, token, cfg, d.title, d.body, device, known))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        try:
            issue = await asyncio.shield(task)
        except (IssueError, ValueError) as e:
            return Filed("I couldn't file that bug.", {"ok": False, "error": strip_secrets(str(e), known)[:200],
                                                       "reported_turn": d.prior, "draft_turn": d.turn})
        return Filed(f"Filed bug {issue.number}.",
                     {"ok": True, "number": issue.number, "url": issue.url, "repo": cfg.repo, "title": d.title,
                      "reported_turn": d.prior, "reported_session": d.session, "draft_turn": d.turn,
                      "transcripts": d.transcripts, "log": d.log})

    async def _create(self, entry: dict[str, Any], token: str, cfg: BugReportsConfig, title: str, body: str,
                      device: str, known: list[str]) -> Issue:
        try:
            client = GitHubIssues(token, cfg.repo, **({"api": self.api} if self.api else {}))
            issue = await client.create(title, body, list(cfg.labels))
        except BaseException as e:
            entry["state"] = "failed"          # still counts toward the limits
            if isinstance(e, (IssueError, ValueError)):
                log.warning("bug report from %s not filed: %s", device, strip_secrets(str(e), known))
            raise
        entry.update(number=issue.number, url=issue.url, state="filed")
        log.info("bug report from %s filed as #%s", device, issue.number)
        return issue
