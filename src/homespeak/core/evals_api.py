# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Run the text evals for an agent from its page (#2, D145). The answers are live, through OpenRouter, and a run
costs a few cents. The report shows next to the history entry for the save it ran against.

    GET  /api/agents/{name}/evals           the run going now (any agent's: one at a time), and this agent's runs
                                            from the page, newest first. Each run has its save (`history`), the
                                            passed, ran and must-pass counts, and its cost.
    POST /api/agents/{name}/evals           start a run against what is saved now. 409 while one is going, 422
                                            with no OpenRouter key. Not for a scoped token: it spends money.
    GET  /api/agents/{name}/evals/{run}     the run's HTML report

A run is `voice-eval run --text-only --live --agent-file <config>/agents/<name>.yaml`, in the evals' own house
(evals/house, its fake Home Assistant, calendars and web search; the image ships them). The agent's persona, name
and llm settings answer. Nothing in the real house is reached: the child gets only the OpenRouter key and no other
secret, and the cases are text, so no audio is sent anywhere. Runs go in <data>/voice/evals, which the voice
engine's /debug page lists too. The newest KEEP_RUNS page runs are kept."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from aiohttp import web

from ..paths import APP_DIR, data_dir

log = logging.getLogger(__name__)

RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,120}$")
TIMEOUT_S = 30 * 60
KEEP_RUNS = 30
TAIL = 20                      # lines of the command's output kept for a failed run's message
ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "PYTHONPATH", "PYTHONUNBUFFERED", "HOMESPEAK_APP_DIR")
KEYS = ("OPENROUTER_API_KEY", "OPENROUTER_KEY")


def runs_dir() -> Path:
    return data_dir() / "voice" / "evals"


class AgentEvals:
    def __init__(self, core: Any, out: Path | None = None, app_dir: Path | None = None,
                 command: list[str] | None = None):
        self.core = core
        self.out = out or runs_dir()
        self.app = app_dir or APP_DIR
        self.command = command          # tests: something cheap in place of voice-eval
        self.running: dict[str, Any] | None = None
        self.last: dict[str, dict[str, Any]] = {}     # agent -> how its last run ended, when it failed
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------------ helpers
    def _key(self) -> str:
        for k in KEYS:
            v = os.environ.get(k) or self.core.secrets.get(k)
            if v:
                return v
        return ""

    def _check_agent(self, name: str) -> None:
        if name not in self.core.store.agent_names():
            raise web.HTTPNotFound(text=f"no agent {name!r}")

    def _latest_save(self, name: str) -> str | None:
        rows = self.core.store.history(f"agents/{name}.", limit=1)
        return rows[0]["id"] if rows else None

    def _argv(self, name: str, history: str | None, work: Path) -> list[str]:
        ev = self.app / "evals"
        argv = [sys.executable, "-m", "homespeak.voice.evals.cli", "--config", str(ev / "house" / "voice.yaml"),
                "run", "--text-only", "--live", "--agent-file", str(self.core.store.root / "agents" / f"{name}.yaml"),
                "--dir", str(ev / "cases"), "--snapshot", str(ev / "ha" / "snapshot.json"),
                "--extra-devices", str(ev / "ha" / "extra_devices.yaml"),
                "--ha-fixtures", str(ev / "ha" / "fixtures.yaml"),
                "--replay-dir", str(work / "replay"), "--out", str(self.out), "--meta", "source=page"]
        if history:
            argv += ["--meta", f"history={history}"]
        return (self.command + argv[3:]) if self.command else argv

    def _env(self, work: Path) -> dict[str, str]:
        env = {k: os.environ[k] for k in ENV_KEEP if os.environ.get(k)}
        env["OPENROUTER_API_KEY"] = self._key()
        env["VOICE_DATA"] = str(work / "data")     # the evals' house keeps nothing in the real data directory
        env["VOICE_AGENT"] = "default"
        return env

    def runs(self, name: str) -> list[dict[str, Any]]:
        out = []
        if not self.out.exists():
            return out
        for d in sorted((p for p in self.out.iterdir() if (p / "summary.json").exists()), reverse=True):
            try:
                data = json.loads((d / "summary.json").read_text())
            except (OSError, ValueError):
                continue
            meta, s = data.get("meta") or {}, data.get("summary") or {}
            if meta.get("source") != "page" or meta.get("agent") != name:
                continue
            out.append({"run": data.get("run") or d.name, "history": meta.get("history"), "brain": meta.get("brain"),
                        "models": meta.get("models"), "cases": s.get("cases"), "ran": s.get("ran"),
                        "passed": s.get("passed"), "skipped": s.get("skipped"), "pass_rate": s.get("pass_rate"),
                        "must_pass_failed": s.get("must_pass_failed") or [], "cost_usd": s.get("cost_usd"),
                        "report": f"api/agents/{name}/evals/{d.name}"})
        return out

    def _prune(self) -> None:
        page = []
        for d in sorted((p for p in self.out.iterdir() if (p / "summary.json").exists()), reverse=True):
            try:
                if (json.loads((d / "summary.json").read_text()).get("meta") or {}).get("source") == "page":
                    page.append(d)
            except (OSError, ValueError):
                continue
        for d in page[KEEP_RUNS:]:
            shutil.rmtree(d, ignore_errors=True)

    async def _run(self, name: str, history: str | None) -> None:
        work = Path(tempfile.mkdtemp(prefix="homespeak-evals-"))
        tail: list[str] = []
        code: int | None = None
        try:
            self.out.mkdir(parents=True, exist_ok=True)
            p = await asyncio.create_subprocess_exec(*self._argv(name, history, work), cwd=str(work),
                                                     env=self._env(work), stdout=asyncio.subprocess.PIPE,
                                                     stderr=asyncio.subprocess.STDOUT)
            assert p.stdout is not None

            async def read() -> None:
                async for line in p.stdout:
                    tail.append(line.decode(errors="replace").rstrip())
                    del tail[:-TAIL]
            try:
                await asyncio.wait_for(asyncio.gather(read(), p.wait()), TIMEOUT_S)
                code = p.returncode
            except asyncio.TimeoutError:
                p.kill()
                await p.wait()
                tail.append(f"stopped after {TIMEOUT_S // 60} minutes")
            # exit 1 is a must-pass case failing: the run finished and its report says which
            if code in (0, 1):
                self.last.pop(name, None)
            else:
                self.last[name] = {"ended": time.time(), "error": "\n".join(tail[-8:]) or f"exit {code}"}
                log.warning("evals for %s ended with %s: %s", name, code, " | ".join(tail[-3:]))
            self._prune()
        except Exception as e:  # noqa: BLE001 - say it on the page, never take core down
            log.exception("evals for %s", name)
            self.last[name] = {"ended": time.time(), "error": str(e)}
        finally:
            self.running = None
            shutil.rmtree(work, ignore_errors=True)

    # ------------------------------------------------------------------ routes
    async def status(self, req: web.Request) -> web.Response:
        name = req.match_info["name"]
        self._check_agent(name)
        running = dict(self.running) if self.running else None
        return web.json_response({"running": running, "failed": self.last.get(name), "runs": self.runs(name),
                                  "key": bool(self._key())}, headers={"Cache-Control": "no-store"})

    async def start(self, req: web.Request) -> web.Response:
        from .web import _scoped_token
        if _scoped_token(req):
            raise web.HTTPForbidden(text="a scoped token can't start an eval run")
        name = req.match_info["name"]
        self._check_agent(name)
        if self.running:
            return web.json_response({"ok": False, "error": f"evals for {self.running['agent']} are running",
                                      "running": self.running}, status=409)
        if not self._key():
            return web.json_response({"ok": False, "error": "There's no OpenRouter key: add it under Integrations."},
                                     status=422)
        history = self._latest_save(name)
        self.running = {"agent": name, "history": history, "started": time.time(), "who": req.get("user")}
        self.last.pop(name, None)
        log.info("evals for %s started by %s (save %s)", name, req.get("user"), history)
        self._task = asyncio.create_task(self._run(name, history))
        return web.json_response({"ok": True, "running": self.running}, status=202)

    async def report(self, req: web.Request) -> web.Response:
        name, run = req.match_info["name"], req.match_info["run"]
        self._check_agent(name)
        if not RUN_ID.match(run):
            raise web.HTTPNotFound(text="no such run")
        d = self.out / run
        try:
            meta = json.loads((d / "summary.json").read_text()).get("meta") or {}
            body = (d / "report.html").read_text()
        except (OSError, ValueError):
            raise web.HTTPNotFound(text="no such run") from None
        if meta.get("agent") != name:
            raise web.HTTPNotFound(text="no such run")
        return web.Response(text=body, content_type="text/html",
                            headers={"Cache-Control": "no-store", "Content-Security-Policy":
                                     "default-src 'none'; style-src 'unsafe-inline'"})

    def routes(self, r: web.UrlDispatcher) -> None:
        r.add_get("/api/agents/{name}/evals", self.status)
        r.add_post("/api/agents/{name}/evals", self.start)
        r.add_get("/api/agents/{name}/evals/{run}", self.report)
