# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Run repo eval cases through the real runner with a scripted model, so a case's structured checks (tools, HA
calls and queries, timers, device messages, reply words) are tested against the real tools and the fake house
without a model. The model's part is given per utterance: the tool calls it would make, then its reply.
`judge:` rubrics are dropped (they need a model)."""
from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from typing import Any

from homespeak.voice.brains.llm import LLMEvent, ScriptedLLM
from homespeak.voice.config import load_config
from homespeak.voice.evals import runner
from homespeak.voice.evals.cases import load_cases
from homespeak.voice.evals.cli import add_extra_devices, load_fixtures
from homespeak.voice.ha.entities import EntityFile
from homespeak.voice.ha.snapshot import Snapshot

ROOT = Path(__file__).parent.parent


def turn(reply: str, *calls: tuple[str, dict[str, Any]]) -> list[list[LLMEvent]]:
    """The model's answer to one utterance: each tool call in its own round, then the reply."""
    rounds = [[LLMEvent("tool_call", tool_call={"id": f"c{i}", "name": n, "args": a}), LLMEvent("done")]
              for i, (n, a) in enumerate(calls)]
    return rounds + [[LLMEvent("text", text=reply), LLMEvent("done")] if reply else [LLMEvent("done")]]


def run_cases(monkeypatch, tmp_path, answers: dict[str, list[list[LLMEvent]]], ids: list[str]):
    """answers: utterance -> turn(...). Returns {case id: CaseResult}."""
    def fake_make_llm(cfg):
        class PerStep:
            model = "scripted"

            def __init__(self):
                self.s, self.key = None, None

            async def stream(self, system, messages, tools):
                last = [m for m in messages if m["role"] == "user"][-1]["text"].split("\n\n")[-1]
                if last != self.key:
                    if last not in answers:
                        raise AssertionError(f"no scripted answer for {last!r}")
                    self.key, self.s = last, ScriptedLLM(copy.deepcopy(answers[last]))
                async for e in self.s.stream(system, messages, tools):
                    yield e
        return PerStep()

    monkeypatch.setattr(runner, "make_llm", fake_make_llm)
    cfg = load_config(ROOT / "evals/house/voice.yaml", env={})
    snap, ef = add_extra_devices(Snapshot.load(ROOT / "evals/ha/snapshot.json"), EntityFile.load(ROOT / "evals/house/entities.yaml"),
                                 str(ROOT / "evals/ha/extra_devices.yaml"))
    ctx = runner.RunContext(cfg=cfg, snapshot=snap, entity_file=ef, catalog_path=cfg.sounds_path, cache_dir=tmp_path,
                            llm_mode="live", ha_data=load_fixtures(str(ROOT / "evals/ha/fixtures.yaml")))
    cases = [c for c in load_cases(ROOT / "evals/cases") if c.id in ids]
    assert sorted(c.id for c in cases) == sorted(ids), "unknown case id"
    for c in cases:
        for s in c.steps:
            s.expect.pop("judge", None)
    results = asyncio.run(runner.run(ctx, cases, "chain-haiku", concurrency=1))
    return {r.id: r for r in results}
