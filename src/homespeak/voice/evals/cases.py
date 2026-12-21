# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Eval cases: YAML files of cases, each one or more spoken steps against a fake house, with structured checks."""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class Step:
    text: str | None = None          # text-only: skips STT
    say: str | None = None           # synthesised with TTS, then through STT
    audio: str | None = None         # a recording (16-bit WAV)
    expect: dict[str, Any] = field(default_factory=dict)
    advance_s: float = 0.0           # move the fake clock before this step
    ref: str | None = None           # the words of an audio: step, for its word error rate


@dataclass
class Case:
    id: str
    file: str
    steps: list[Step]
    device: str = "voice-jordan"
    state: dict[str, Any] = field(default_factory=dict)        # fake HA starting states
    sound: dict[str, Any] = field(default_factory=dict)        # device sleep-sound state at start
    holds: list[str] | None = None                             # sounds the device has (default: the pinned one)
    timers: list[dict[str, Any]] = field(default_factory=list)   # {minutes|seconds, label, ringing} or {alarm: "7 AM"}
    now: str | None = None           # local start time "2026-10-31 22:00" (default: a Thursday, 22:30)
    latency_max_s: float | None = None   # reply budget per step; default by kind (LATENCY_BUDGET_S in runner)
    ha_data: dict[str, Any] = field(default_factory=dict)      # replaces parts of evals/ha/fixtures.yaml
    reminders: list[dict[str, Any]] = field(default_factory=list)   # {text, time, day?} set before the first step
    alerts: list[dict[str, Any]] = field(default_factory=list)   # /api/events bodies up on the screens at the start
    ha_down: bool = False
    calendar_down: bool = False                                # the calendar server can't be reached
    travel_down: bool = False                                  # the routing provider doesn't answer (#30)
    fetch_fails: bool = False
    sound_server_down: bool = False
    background: str | None = None    # e.g. "ocean@3": mixed under audio steps
    tags: list[str] = field(default_factory=list)
    must_pass: bool = False
    speaker: str | None = None       # who is talking, as speaker recognition would say it (#14): a phones: people key
    # how the server knows who is talking (speakers/identity.py): {via: sign-in|voice|none, person, score}. sign-in
    # is a typed turn on the web page signed in as `person`; voice a clear match (score 0.7 unless given); none a
    # weak match (closest `person`, score 0.5 unless given). Without it, `speaker:` is a clear voice match.
    identity: dict[str, Any] | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def needs_audio(self) -> bool:
        return any(s.say or s.audio for s in self.steps)


STEP_KEYS = {"text", "say", "audio", "expect", "advance_s", "ref"}


def parse_case(d: dict[str, Any], file: str) -> Case:
    if "id" not in d:
        raise ValueError(f"{file}: a case needs an id")
    if "steps" in d:
        steps = [Step(**{k: v for k, v in s.items() if k in STEP_KEYS}) for s in d["steps"]]
    else:
        steps = [Step(text=d.get("text"), say=d.get("say"), audio=d.get("audio"), expect=d.get("expect") or {},
                      ref=d.get("ref"))]
    for s in steps:
        if sum(x is not None for x in (s.text, s.say, s.audio)) != 1:
            raise ValueError(f"{file}:{d['id']}: each step needs exactly one of text, say, audio")
    known = {"id", "steps", "text", "say", "audio", "expect", "device", "state", "sound", "holds", "timers", "ha_down", "calendar_down", "travel_down",
             "fetch_fails", "sound_server_down", "background", "tags", "must_pass", "note", "now", "ref",
             "latency_max_s", "ha_data", "reminders", "speaker", "identity", "alerts"}
    unknown = set(d) - known
    if unknown:
        raise ValueError(f"{file}:{d['id']}: unknown keys {sorted(unknown)}")
    ident = d.get("identity")
    if ident is not None and (not isinstance(ident, dict) or ident.get("via") not in ("sign-in", "voice", "none")
                              or set(ident) - {"via", "person", "score"}
                              or (ident["via"] != "none" and not ident.get("person"))):
        raise ValueError(f"{file}:{d['id']}: identity is {{via: sign-in|voice|none, person, score}}")
    if ident is not None and d.get("speaker"):
        raise ValueError(f"{file}:{d['id']}: give identity or speaker, not both")
    return Case(id=d["id"], file=file, steps=steps, device=d.get("device", "voice-jordan"), state=d.get("state") or {},
                sound=d.get("sound") or {}, holds=d.get("holds"), timers=d.get("timers") or [], now=d.get("now"),
                latency_max_s=d.get("latency_max_s"), ha_data=d.get("ha_data") or {},
                reminders=list(d.get("reminders") or []), alerts=list(d.get("alerts") or []),
                ha_down=bool(d.get("ha_down")), calendar_down=bool(d.get("calendar_down")),
                travel_down=bool(d.get("travel_down")), fetch_fails=bool(d.get("fetch_fails")),
                sound_server_down=bool(d.get("sound_server_down")), background=d.get("background"),
                tags=list(d.get("tags") or []), must_pass=bool(d.get("must_pass")),
                speaker=str(d["speaker"]) if d.get("speaker") else None, identity=ident, raw=d)


def load_cases(root: str | Path, patterns: list[str] | None = None) -> list[Case]:
    root = Path(root)
    out: list[Case] = []
    seen: set[str] = set()
    for f in sorted(root.glob("*.yaml")):
        for d in yaml.safe_load(f.read_text()) or []:
            c = parse_case(d, f.name)
            if c.id in seen:
                raise ValueError(f"duplicate case id {c.id}")
            seen.add(c.id)
            out.append(c)
    if patterns:
        out = [c for c in out if any(fnmatch.fnmatch(c.id, p) or fnmatch.fnmatch(c.file, p)
                                     or p in c.tags for p in patterns)]
    return out
