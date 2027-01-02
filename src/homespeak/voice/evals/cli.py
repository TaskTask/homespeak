# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""voice-eval: run the eval set against brains, compare runs, promote logged turns to cases.

  voice-eval run --brain chain-haiku                  one brain, all cases
  voice-eval run --brain chain-haiku,chain-sonnet     side by side
  voice-eval run --cases 'sounds*' --replay           a subset, cached model answers only (no keys)
  voice-eval run --text-only --replay                 what CI runs: answers and judge verdicts from evals/replay
  voice-eval run --text-only --agent rocky            as another voice agent (#27): its persona around the same base
  voice-eval run --text-only --live --agent-file CONFIG/agents/nova.yaml
                                                      an agent from a config directory, as the page runs it (#2)
  voice-eval diff RUN_A RUN_B
  voice-eval baseline RUN                             keep RUN as the baseline every later run is compared to
  voice-eval capture TURN_ID                          print a case skeleton from a logged turn

Every case is scored: its checks (tools, HA calls, state, timers, device messages, reply, a model `judge:` for
open-ended answers, `wer_max` for spoken steps) give pass or fail, and the reply latency is checked against a
budget as a soft fail. The run exits non-zero when a must_pass case fails (--strict: when any case fails).
A model answer or judge verdict missing under --replay skips the case instead of failing it.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from ..agents import Agent, AgentError
from ..config import load_config
from ..ha.entities import EntityFile
from ..ha.snapshot import Snapshot
from ..speech import mode as speech_mode
from .cases import load_cases
from .judge import DEFAULT_MODEL, Judge
from .report import diff, load_run, previous_run, save_run
from .runner import RunContext, new_run_id, run, summarize

BASELINES = Path("evals/baselines")


def add_extra_devices(snap: Snapshot, ef: EntityFile, path: str | None) -> tuple[Snapshot, EntityFile]:
    """Devices only the evals have (a lock, a garage door, an alarm: the house file doesn't list any yet), so the
    safe-mode cases have something to refuse. The house file's safe_mode still decides."""
    if not path or not Path(path).exists():
        return snap, ef
    import yaml
    data = yaml.safe_load(Path(path).read_text()) or {}
    for eid, d in (data.get("states") or {}).items():
        d = d or {}
        snap.states[eid] = {"state": str(d.get("state", "unknown")), "attributes": dict(d.get("attributes") or {})}
        snap.entities.setdefault(eid, {"entity_id": eid, "area_id": d.get("area")})
    return snap, ef.merged(EntityFile.parse(yaml.safe_dump(data["entities"])))


def load_agent_file(path: Path, brains: dict) -> tuple[Agent, str]:
    """An agent as the web page saves it (agents/<name>.yaml, its persona <name>.md beside it), to answer in the
    evals' house instead of that house's own agents. Its brain is kept only when the house has one by that name (the
    house's brain answers otherwise, and for a realtime brain, which the second value says); its llm overrides (model, effort) are kept."""
    import yaml
    from ..agents import AgentError, _agent
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise AgentError(f"{path.name}: must be a mapping")
    data = {**data, "persona": str(path.with_suffix(".md"))}
    note = ""
    if data.get("brain") and data["brain"] not in brains:
        note = f"its brain {data['brain']!r} isn't one of the evals' brains, so the house brain answers"
        data.pop("brain")
    elif data.get("brain") and brains[data["brain"]].get("kind") not in ("chain", "text"):
        note = f"its brain {data['brain']!r} is realtime, which the text evals don't run, so the house brain answers"
        data.pop("brain")
    agent = _agent(path.stem, data, Path, brains)
    agent.persona_text = agent.persona_path.read_text()
    return agent, note


def load_fixtures(path: str | None) -> dict:
    if not path or not Path(path).exists():
        return {}
    import yaml
    return yaml.safe_load(Path(path).read_text()) or {}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="voice-eval", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.environ.get("VOICE_CONFIG", "evals/house/voice.yaml"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--brain", help="comma-separated brain names (default: the live brain)")
    r.add_argument("--agent", help="the voice agent whose prompt answers (default: voice.yaml's agent:, i.e. default)")
    r.add_argument("--agent-file", help="an agent from a config directory (agents/<name>.yaml, persona <name>.md "
                   "beside it) answers, in place of the house's agent of that name")
    r.add_argument("--meta", action="append", default=[], metavar="KEY=VALUE",
                   help="kept in the run's meta (the web page: source=page, history=<save id>)")
    r.add_argument("--cases", help="comma-separated globs on case id or file, or tags")
    r.add_argument("--dir", default="evals/cases")
    r.add_argument("--snapshot", default="evals/ha/snapshot.json")
    r.add_argument("--extra-devices", default="evals/ha/extra_devices.yaml",
                   help="eval-only devices added to the snapshot and the entity file ('' for none)")
    r.add_argument("--ha-fixtures", default="evals/ha/fixtures.yaml",
                   help="the fake house's weather, calendars and lists, and which entities voice uses for them")
    r.add_argument("--replay", action="store_true", help="only cached model answers; needs no keys")
    r.add_argument("--live", action="store_true", help="don't use or fill the cache")
    r.add_argument("--search", choices=["fake", "live"], default="fake")
    r.add_argument("--text-only", action="store_true", help="skip audio (say:/audio:) cases")
    r.add_argument("--say-all", action="store_true",
                   help="speak every text step (TTS -> STT) too: the whole set as an audio test")
    r.add_argument("--speech", choices=["batch", "live"], default="batch",
                   help="audio cases: batch Scribe STT and no TTS, or the brain's streaming STT and TTS in real time")
    r.add_argument("--local-speech", action="store_true",
                   help="local speech only (D155): Parakeet hears and Supertonic says; no ElevenLabs or Scribe")
    r.add_argument("-j", "--concurrency", type=int, default=4)
    r.add_argument("--out", help="where runs go (default <data_dir>/evals)")
    r.add_argument("--replay-dir", default="evals/replay",
                   help="cached model answers and judge verdicts (committed, so CI can run --replay)")
    r.add_argument("--judge-model", default=None, help=f"OpenRouter model for judge: checks (default {DEFAULT_MODEL})")
    r.add_argument("--strict", action="store_true", help="exit non-zero when any case fails, not only must_pass")
    bl = sub.add_parser("baseline")
    bl.add_argument("run")
    d = sub.add_parser("diff")
    d.add_argument("a")
    d.add_argument("b")
    c = sub.add_parser("capture")
    c.add_argument("turn")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)

    if args.cmd == "baseline":
        p = Path(args.run) if Path(args.run).exists() else cfg.data_dir / "evals" / args.run
        data = load_run(p)
        BASELINES.mkdir(parents=True, exist_ok=True)
        dst = BASELINES / f"{data['meta']['brain']}.json"
        dst.write_text(json.dumps(data, indent=1))
        print(f"baseline for {data['meta']['brain']}: {data['run']} ({data['summary']['passed']}/"
              f"{data['summary']['ran']} passed) -> {dst}")
        return
    if args.cmd == "diff":
        base = cfg.data_dir / "evals"
        a, b = (Path(x) if Path(x).exists() else base / x for x in (args.a, args.b))
        print(diff(load_run(a), load_run(b)))
        return
    if args.cmd == "capture":
        from ..turnlog.store import TurnLog
        log = TurnLog(cfg.data_dir / "turns.sqlite", cfg.data_dir / "audio")
        t = log.get(args.turn)
        if not t:
            sys.exit("no such turn")
        log.promote(t.id)
        calls = [{c["name"]: c.get("args", {})} for c in t.tool_calls]
        print(f"- id: captured-{t.id}\n  device: {t.device}\n  audio: ../../data/audio/{t.audio_in}  # copy into evals/audio/"
              f"\n  # heard: {t.heard!r}\n  # reply: {t.reply!r}\n  expect:\n    tools: {calls}")
        return

    agent_brain = None
    if args.agent_file:
        try:
            a, note = load_agent_file(Path(args.agent_file), cfg.brains)
        except (OSError, ValueError, AgentError) as e:
            sys.exit(f"agent file {args.agent_file}: {e}")
        if note:
            print(f"{a.name}: {note}")
        cfg.agents.agents[a.name] = a
        args.agent, agent_brain = a.name, a.brain
    if args.agent:
        if args.agent not in cfg.agents.agents:
            sys.exit(f"no agent {args.agent!r} (agents: {', '.join(cfg.agents.agents)})")
        cfg.agents.default = args.agent
    agent = cfg.agents.default
    cases = load_cases(args.dir, args.cases.split(",") if args.cases else None)
    if args.text_only:
        cases = [c for c in cases if not c.needs_audio]
    if args.say_all:
        for c in cases:
            for st in c.steps:
                if st.text and not (st.say or st.audio):
                    st.say, st.text = st.text, None
    if not cases:
        sys.exit("no cases matched")
    if args.local_speech:
        os.environ[speech_mode.ENV] = "1"
    out = Path(args.out) if args.out else cfg.data_dir / "evals"
    mode = "replay" if args.replay else ("live" if args.live else "record")
    judge_model = args.judge_model or (cfg.raw.get("evals") or {}).get("judge_model") or DEFAULT_MODEL
    snapshot, entity_file = add_extra_devices(Snapshot.load(args.snapshot), EntityFile.load(cfg.entities_path),
                                              args.extra_devices)
    ctx = RunContext(cfg=cfg, snapshot=snapshot, entity_file=entity_file,
                     catalog_path=cfg.sounds_path, cache_dir=Path("evals/cache"), llm_mode=mode, search=args.search,
                     speech=args.speech, replay_dir=Path(args.replay_dir),
                     judge=Judge(Path(args.replay_dir) / "judge", mode, judge_model),
                     ha_data=load_fixtures(args.ha_fixtures))
    worst = 0
    extra_meta = {}
    for kv in args.meta:
        k, sep, v = kv.partition("=")
        if not sep or not k.strip():
            sys.exit(f"--meta {kv!r}: expected KEY=VALUE")
        extra_meta[k.strip()] = v.strip()
    for brain in (args.brain or agent_brain or cfg.brain).split(","):
        brain = brain.strip()
        results = asyncio.run(run(ctx, cases, brain, args.concurrency))
        s = summarize(results)
        b = cfg.agent().brain_cfg(cfg.brain_config(brain))     # with the agent's llm overrides, as it ran
        # runs and baselines of another agent are kept apart: "chain-haiku@rocky"
        label = brain if agent == "default" else f"{brain}@{agent}"
        meta = {"brain": label, "agent": agent, "models": b.get("llm", {}).get("model") or b.get("model"),
                "prompt_hash": cfg.prompt_hash, "entities_hash": ctx.entity_file.text_hash,
                "llm_mode": ctx.llm_mode, "search": args.search, "speech": args.speech, "say_all": args.say_all,
                "cases": len(cases), "judge_model": judge_model, **extra_meta}
        run_id = new_run_id(label)
        compare = []
        prev = previous_run(out, label)
        if prev:
            compare.append(("previous run", prev))
        base = BASELINES / f"{label}.json"
        if base.exists():
            compare.append(("baseline", load_run(base)))
        d = save_run(out, run_id, meta, s, results, compare)
        rate = f" ({100 * s['pass_rate']:.0f}%)" if s["pass_rate"] is not None else ""
        print(f"{label}: {s['passed']}/{s['ran']} passed{rate}, {s['skipped']} skipped, ${s['cost_usd']}"
              f"  ->  {d}/report.md")
        if s["skipped"]:
            print(f"  {s['skipped']} skipped (e.g. not in the replay cache: run once without --replay to fill it)")
        for r in sorted(results, key=lambda r: not r.must_pass):
            if not r.passed and not r.skipped:
                print(f"  FAIL{' (must pass)' if r.must_pass else ''} {r.id}: {'; '.join(r.fails)[:300]}")
        if s["over_budget"]:
            print(f"  over the latency budget: {', '.join(s['over_budget'])}")
        for k in ("response", "llm_first", "end_of_speech_to_action", "end_of_speech_to_audio",
                  "end_of_speech_to_done", "stt_wer_pct"):
            if k in s["latency"]:
                print(f"  {k}: p50 {s['latency'][k]['p50']}, p90 {s['latency'][k]['p90']}")
        for what, other in compare:
            print(f"  vs {what}: " + diff(other, load_run(d)).split("\n", 1)[1].replace("\n", "\n    "))
        if s["must_pass_failed"] or (args.strict and s["passed"] < s["ran"]):
            worst = 1
    sys.exit(worst)


if __name__ == "__main__":
    main()
