# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Run evals on the agent page (#2, D150): voice-eval's --agent-file and --meta, and core's /api/agents/{name}/evals
(one run at a time, its save, the report, no scoped token, no key)."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
import yaml

from homespeak.core.auth import Sessions
from homespeak.core.secretstore import Secrets
from homespeak.core.store import Store
from homespeak.core.web import Core
from homespeak.voice.auth import hash_token
from homespeak.voice.evals import cli

from test_homespeak import H, S, SCOPED_TOKEN, cfgdir, signin  # noqa: F401 (fixtures)

ROOT = Path(__file__).parent.parent
EV = ROOT / "evals"


def _cli(argv: list[str]) -> int:
    try:
        cli.main(argv)
    except SystemExit as e:
        return int(e.code or 0)
    return 0


def _run_args(agent_file: Path, out: Path, *extra: str) -> list[str]:
    return ["--config", str(EV / "house" / "voice.yaml"), "run", "--text-only", "--replay", "--cases", "sounds*",
            "--agent-file", str(agent_file), "--out", str(out), "--replay-dir", str(EV / "replay"), *extra]


def test_agent_file_answers_as_saved_and_meta_is_kept(cfgdir, tmp_path):
    """The page's saved default agent is the evals' own, so its answers are all in the replay cache."""
    out = tmp_path / "runs"
    assert _cli(_run_args(cfgdir / "agents" / "default.yaml", out, "--meta", "source=page", "--meta", "history=h1")) == 0
    (run,) = list(out.iterdir())
    s = json.loads((run / "summary.json").read_text())
    assert s["meta"]["agent"] == "default" and s["meta"]["source"] == "page" and s["meta"]["history"] == "h1"
    assert s["summary"]["ran"] > 5 and s["summary"]["passed"] == s["summary"]["ran"]
    assert "results" not in s and (run / "results.json").exists() and (run / "report.html").exists()


def test_agent_file_with_a_new_name_and_a_brain_the_evals_lack(cfgdir, tmp_path, capsys):
    agents = cfgdir / "agents"
    (agents / "nova.md").write_text((agents / "default.md").read_text())
    (agents / "nova.yaml").write_text(yaml.safe_dump({**yaml.safe_load((agents / "default.yaml").read_text()),
                                                      "brain": "chain-nonesuch"}))
    out = tmp_path / "runs"
    assert _cli(_run_args(agents / "nova.yaml", out)) == 0
    assert "isn't one of the evals' brains" in capsys.readouterr().out
    (run,) = list(out.iterdir())
    meta = json.loads((run / "summary.json").read_text())["meta"]
    assert meta["agent"] == "nova" and meta["brain"] == "chain-haiku@nova"


def test_bad_meta_and_missing_agent_file(cfgdir, tmp_path):
    assert "expected KEY=VALUE" in str(pytest.raises(SystemExit, cli.main,
                                                    _run_args(cfgdir / "agents" / "default.yaml", tmp_path, "--meta", "x")).value)
    assert "agent file" in str(pytest.raises(SystemExit, cli.main, _run_args(tmp_path / "none.yaml", tmp_path)).value)


# ---------------------------------------------------------------- core's API, with a stand-in for voice-eval
FAKE = '''
import json, sys, time, pathlib
a = sys.argv[1:]
out = pathlib.Path(a[a.index("--out") + 1])
meta = dict(m.split("=", 1) for i, m in enumerate(a) if i and a[i - 1] == "--meta")
agent = pathlib.Path(a[a.index("--agent-file") + 1]).stem
time.sleep(float(__import__("os").environ.get("FAKE_SLEEP", "0")))
d = out / f"20261230-120000-chain-haiku@{agent}-abcd"
d.mkdir(parents=True)
s = {"cases": 3, "ran": 3, "passed": 2, "skipped": 0, "pass_rate": 0.667, "must_pass_failed": ["x"], "cost_usd": 0.01}
(d / "summary.json").write_text(json.dumps({"run": d.name, "meta": {"agent": agent, **meta}, "summary": s}))
(d / "report.html").write_text("<p>report</p>")
print("done")
sys.exit(1)
'''


@pytest.fixture
async def evals_client(cfgdir, tmp_path, aiohttp_client, monkeypatch):
    monkeypatch.setattr("homespeak.core.web.read_token", lambda: "tok")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_KEY", raising=False)
    secrets = Secrets(tmp_path / "data" / "secrets.yaml",
                      env={"ADMIN_PASSWORD": "pw", "API_TOKENS": f"scoped={hash_token(SCOPED_TOKEN)}:screens+agents"})
    core = Core(Store(cfgdir), secrets, Sessions(tmp_path / "data" / "key", lambda: secrets.get("ADMIN_PASSWORD")),
                control_url="http://127.0.0.1:9")
    fake = tmp_path / "fake_eval.py"
    fake.write_text(FAKE)
    core.evals.command = [sys.executable, str(fake)]
    client = await aiohttp_client(core.app())
    client.core = core
    return client


async def _wait(core) -> None:
    for _ in range(200):
        if not core.evals.running:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the run never ended")


async def test_page_runs_evals_against_the_latest_save(evals_client, tmp_path):
    c = evals_client
    w = await signin(c)
    r = await c.post("/api/agents/default/evals", headers=w)
    assert r.status == 422 and "OpenRouter" in (await r.json())["error"]          # no key yet
    assert (await (await c.get("/api/agents/default/evals", headers=w)).json())["key"] is False
    c.core.secrets.env["OPENROUTER_API_KEY"] = "sk-test"

    saved = (await (await c.put("/api/agents/default", headers=w, json={
        "settings": {"description": "changed"}, "persona": (c.core.store.root / "agents" / "default.md").read_text()})).json())
    hid = saved["saved"]["id"]
    assert hid
    r = await c.post("/api/agents/default/evals", headers=w)
    assert r.status == 202 and (await r.json())["running"]["history"] == hid
    await _wait(c.core)
    d = await (await c.get("/api/agents/default/evals", headers=w)).json()
    assert d["running"] is None and d["failed"] is None             # exit 1 (a must-pass failed) still finished
    (run,) = d["runs"]
    assert run["history"] == hid and run["passed"] == 2 and run["must_pass_failed"] == ["x"]
    rep = await c.get("/" + run["report"], headers=w)
    assert rep.status == 200 and "report" in await rep.text() and "default-src 'none'" in rep.headers["Content-Security-Policy"]
    # another agent doesn't list it or serve it, and odd run names are refused
    assert (await (await c.get("/api/agents/rocky/evals", headers=w)).json())["runs"] == []
    assert (await c.get(f"/api/agents/rocky/evals/{run['run']}", headers=w)).status == 404
    assert (await c.get("/api/agents/default/evals/..%2F..%2Fsecrets.yaml", headers=w)).status == 404
    assert (await c.get("/api/agents/nobody/evals", headers=w)).status == 404


async def test_one_run_at_a_time_and_no_scoped_token(evals_client, monkeypatch):
    c = evals_client
    w = await signin(c)
    c.core.secrets.env["OPENROUTER_API_KEY"] = "sk-test"
    monkeypatch.setenv("PYTHONUNBUFFERED", "1")
    c.core.evals.running = {"agent": "rocky", "history": None, "started": 0}
    r = await c.post("/api/agents/default/evals", headers=w)
    assert r.status == 409 and "rocky" in (await r.json())["error"]
    c.core.evals.running = None
    assert (await c.post("/api/agents/default/evals", headers=S)).status == 403
    assert (await c.get("/api/agents/default/evals", headers=S)).status == 200      # reading is fine


async def test_a_run_that_breaks_says_why(evals_client):
    c = evals_client
    w = await signin(c)
    c.core.secrets.env["OPENROUTER_API_KEY"] = "sk-test"
    c.core.evals.command = [sys.executable, "-c", "import sys; print('no cases matched'); sys.exit(2)"]
    assert (await c.post("/api/agents/default/evals", headers=w)).status == 202
    await _wait(c.core)
    d = await (await c.get("/api/agents/default/evals", headers=w)).json()
    assert d["runs"] == [] and "no cases matched" in d["failed"]["error"]


async def test_exit_1_without_a_report_is_a_failed_run(evals_client):
    """voice-eval exits 1 for a must-pass failure (a finished run) and also for a crash or a refusal (no report)."""
    c = evals_client
    w = await signin(c)
    c.core.secrets.env["OPENROUTER_API_KEY"] = "sk-test"
    c.core.evals.command = [sys.executable, "-c", "import sys; sys.exit('agent file x: no persona')"]
    assert (await c.post("/api/agents/default/evals", headers=w)).status == 202
    await _wait(c.core)
    d = await (await c.get("/api/agents/default/evals", headers=w)).json()
    assert d["runs"] == [] and "no persona" in d["failed"]["error"]


async def test_core_stopping_ends_the_run_and_its_child(evals_client, tmp_path):
    c = evals_client
    w = await signin(c)
    c.core.secrets.env["OPENROUTER_API_KEY"] = "sk-test"
    pid_file = tmp_path / "pid"
    c.core.evals.command = [sys.executable, "-c",
                            f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"]
    assert (await c.post("/api/agents/default/evals", headers=w)).status == 202
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text():
            break
        await asyncio.sleep(0.05)
    pid = int(pid_file.read_text())
    await c.core.evals.stop()
    assert c.core.evals.running is None
    import os
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_child_gets_only_the_openrouter_key(evals_client, monkeypatch, tmp_path):
    ev = evals_client.core.evals
    monkeypatch.setenv("HA_TOKEN", "secret-ha")
    monkeypatch.setenv("TZ", "UTC")
    ev.core.secrets.env["OPENROUTER_API_KEY"] = "sk-env"
    env = ev._env(tmp_path)
    assert env["OPENROUTER_API_KEY"] == "sk-env" and "HA_TOKEN" not in env and env["VOICE_DATA"].startswith(str(tmp_path))
    assert "TZ" not in env            # the evals' house keeps its own time zone (its calendar and DST cases)
    argv = ev._argv("default", "h9", tmp_path)
    assert "--live" in argv and "--text-only" in argv and "history=h9" in argv
