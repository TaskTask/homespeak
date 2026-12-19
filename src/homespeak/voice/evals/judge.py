# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The `judge:` check: a cheap model grades an open-ended reply against a short rubric, through OpenRouter only.

Verdicts are cached on disk (like the replay cache) by model, rubric, question, tools and reply, so a rerun with
the same answers costs nothing, and --replay grades from the cache without a key."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..brains.llm import OpenAIChatLLM

DEFAULT_MODEL = "anthropic/claude-haiku-5.5"
TRIES = 3        # an empty or unparsed verdict is asked again, and never cached

SYSTEM = """You grade one reply from a bedside voice assistant. You get what the user said, the tools the assistant
called (with short results), the reply it spoke, and a rubric. Decide whether the reply meets the rubric.
- Judge the meaning, not the wording; spoken replies are short and may round numbers or spell them out.
- A reply that says it couldn't find out, couldn't reach something, or asks the user to try again does not meet a
  rubric that asks for an answer, unless the rubric says that is acceptable.
- Ignore style unless the rubric is about style.
Answer with JSON only: {"pass": true or false, "reason": "<one short sentence>"}"""


class JudgeMissing(Exception):
    """--replay and no cached verdict for this reply."""


@dataclass
class Verdict:
    passed: bool
    reason: str
    cached: bool = False
    parsed: bool = True


def _tools_summary(tool_calls: list[dict[str, Any]]) -> str:
    out = []
    for c in tool_calls:
        r = json.dumps(c.get("result"), default=str)
        out.append(f"{c['name']}({json.dumps(c.get('args') or {})}) -> {r[:300]}")
    return "; ".join(out) or "none"


def parse_verdict(text: str) -> Verdict:
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            d = json.loads(m.group(0))
            return Verdict(bool(d.get("pass")), str(d.get("reason") or "").strip())
        except json.JSONDecodeError:
            pass
    low = text.lower()
    return Verdict('"pass": true' in low or low.strip().startswith("pass"), f"unparsed verdict: {text[:120]}",
                   parsed=False)


class Judge:
    def __init__(self, cache_dir: Path, mode: str = "record", model: str = DEFAULT_MODEL, llm: Any = None):
        self.dir = Path(cache_dir)
        self.mode = mode            # live | record | replay, as for the answer cache
        self.model = model
        self._llm = llm
        self.calls = 0

    def key(self, rubric: str, said: str, reply: str, tools: str) -> str:
        blob = json.dumps({"m": self.model, "s": SYSTEM, "r": rubric, "q": said, "a": reply, "t": tools},
                          sort_keys=True)
        return hashlib.sha256(blob.encode()).hexdigest()[:24]

    def llm(self):
        if self._llm is None:
            # OpenRouter only: OPENROUTER_API_KEY / OPENROUTER_KEY, never a provider's own key
            # reasoning tokens count against max_tokens: at 400 a long reply (cal-this-week, 2026-12-13) left
            # nothing for the verdict, three times over
            self._llm = OpenAIChatLLM(self.model, max_tokens=1500, effort="low")
        return self._llm

    async def grade(self, rubric: str, said: str, reply: str, tool_calls: list[dict[str, Any]]) -> Verdict:
        tools = _tools_summary(tool_calls)
        p = self.dir / f"{self.key(rubric, said, reply, tools)}.json"
        if self.mode in ("record", "replay") and p.exists():
            d = json.loads(p.read_text())
            return Verdict(d["pass"], d["reason"], cached=True)
        if self.mode == "replay":
            raise JudgeMissing("judge verdict not in the replay cache")
        user = (f"User said: {said}\nTools: {tools}\nReply spoken: {reply or '(nothing)'}\nRubric: {rubric}")
        for _ in range(TRIES):
            text = ""
            async for ev in self.llm().stream(SYSTEM, [{"role": "user", "text": user}], []):
                if ev.kind == "text":
                    text += ev.text
            self.calls += 1
            v = parse_verdict(text)
            if v.parsed:
                break
        if self.mode == "record" and v.parsed:
            self.dir.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"pass": v.passed, "reason": v.reason, "model": self.model, "rubric": rubric,
                                     "said": said, "reply": reply}, indent=1))
        return v
