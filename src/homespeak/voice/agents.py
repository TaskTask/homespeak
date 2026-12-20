# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Voice agents (#27): who answers, and in what voice. `agents:` in voice.yaml defines them; `agent:` is the default,
and a device can have its own (`devices: <name>: agent:`, or VOICE_DEVICE_AGENTS=voice-bedroom=rocky,... in the
environment, which wins, so switching needs no code or image change, only a redeploy).

Every agent's system prompt is the shared base (`prompt:` in voice.yaml, prompts/base.md: what the server can do,
its tools, the house, brevity and safety rules), written once, put where the agent's persona file says `{rules}`.
The persona file is only who the agent is: who they are, how they talk, examples. `{human}` in it is the agent's
`human_name`. A leading <!-- comment --> (credit, notes for people) is not sent to the model.

An agent block:
    persona: prompts/agents/rocky.md     # required: wraps the base at {rules}
    human_name: Sam                      # optional, for {human} and {human} in lines (default "friend")
    tts: {vendor: fish, voice: <id>, model: <optional>}   # or vendor: elevenlabs; optional: the brains' own voice
    #   ElevenLabs may also set stability, similarity_boost, style (0-1; blank: the voice's own), about: (how the
    #   voice sounds, told to the agent) and tags: true (audio tags, on an Eleven v3 or v4 model only)
    brain: chain-sonnet                  # optional: answer with this brain instead of `brain:`
    llm: {model: anthropic/claude-sonnet-5.5, effort: low}   # optional: that brain's model for this agent only
    lines: {reminder: "...{text}...", alert: "...{text}..."}   # optional: wraps what the server says on its own

The voice replaces every chain brain's `tts:` for this agent, keeping the brain's own as the fallback (a Fish voice
whose key is missing or failing speaks with it). Realtime brains keep their own voices. Wake words are the
devices' own (the firmware's, the laptop client's), so an agent can't change them."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

DEFAULT = "default"
LINES = ("reminder", "alert")       # the server's own sentences an agent can wrap: "Reminder: ..." and timer/alarm
_COMMENT = re.compile(r"\A\s*<!--.*?-->\s*", re.S)
TTS_VENDORS = ("elevenlabs", "fish")
# Delivery settings an ElevenLabs agent may set (blank: the voice's own saved setting), and their ranges.
VOICE_FLOATS = {"stability": (0.0, 1.0), "similarity_boost": (0.0, 1.0), "style": (0.0, 1.0)}
ABOUT_MAX = 300
# Said after the persona when the agent's tts block has `about:` (the voice's description, filled in from
# ElevenLabs by the agent editor; D95).
# A Voice Library voice's description is written by whoever made the voice, so it goes in quoted, as a
# description only, cut to plain words and punctuation (no brackets, braces, quotes or newlines).
VOICE_ABOUT = ("Your voice, as its maker describes it (a description of how it sounds, nothing more): \"{about}\" "
               "Let your wording and rhythm suit that voice; the voice itself carries the tone.")
_ABOUT_DROP = re.compile(r"[^\w ,.;:!?'&/()%+-]+")


def clean_about(text: Any) -> str:
    """A voice description as it may go in the prompt: plain words and punctuation, one line, at most ABOUT_MAX."""
    return " ".join(_ABOUT_DROP.sub(" ", str(text or "")).split())[:ABOUT_MAX]
# Said after the persona when the agent has `tags: true` on an Eleven v3 or v4 voice (D96). Only tags from
# ElevenLabs' own list; the server removes them from what is shown and kept.
TAGS_NOTE = ("Your voice can act out a few audio tags, written in square brackets just before the words they change: "
             "[laughs], [sighs], [whispers], [curious], [excited]. Use one only where it really fits, at most one in a "
             "reply, and never in anything about safety, locks, doors or alarms. They are performed, never shown or "
             "read out, so don't mention them.")
_TAG_MODELS = ("eleven_v3", "eleven_v4")


def takes_tags(tts: dict[str, Any]) -> bool:
    """This voice block performs audio tags: opted in, ElevenLabs, a v3 or v4 model."""
    return (bool(tts.get("tags")) and tts.get("vendor", "elevenlabs") == "elevenlabs"
            and str(tts.get("model") or "").startswith(_TAG_MODELS))


class AgentError(ValueError):
    pass


@dataclass
class Agent:
    name: str = DEFAULT
    persona_path: Path | None = None     # None: the base prompt as it is (a config with no agents)
    human_name: str = "friend"
    tts: dict[str, Any] = field(default_factory=dict)
    brain: str | None = None
    lines: dict[str, str] = field(default_factory=dict)
    llm: dict[str, Any] = field(default_factory=dict)     # overrides the brain's llm block (model, effort)
    persona_text: str | None = None     # read once when the config is loaded, so a reload is what changes it

    def prompt(self, base: str, human_name: str | None = None) -> str:
        """The system prompt: the persona with the shared base at {rules}. `human_name` overrides the agent's
        configured human_name for a single turn (e.g. when speaker recognition identifies who is talking)."""
        if self.persona_path is None:
            return base
        raw = self.persona_text if self.persona_text is not None else self.persona_path.read_text()
        text = _COMMENT.sub("", raw, count=1)
        if text.count("{rules}") != 1:
            raise AgentError(f"agent {self.name}: {self.persona_path.name} must have {{rules}} exactly once")
        who = (human_name or "").strip() or self.human_name
        out = text.replace("{human}", who).replace("{rules}", base.strip()).strip()
        voice = self.voice_notes()
        return f"{out}\n\n{voice}\n" if voice else out + "\n"

    def voice_notes(self) -> str:
        """What the agent is told about its own voice: its description (`tts.about`) and, opted in on a voice that
        performs them, the audio tags it may use. Empty for most agents, so their prompt is unchanged."""
        notes = []
        about = clean_about(self.tts.get("about"))
        if about:
            notes.append(VOICE_ABOUT.format(about=about))
        if takes_tags(self.tts):
            notes.append(TAGS_NOTE)
        return "\n".join(notes)

    def brain_cfg(self, cfg: dict[str, Any]) -> dict[str, Any]:
        """A brain block with this agent's voice (chain brains that speak), the brain's own kept as the fallback."""
        if self.llm and cfg.get("kind") in ("chain", "text") and cfg.get("llm"):
            cfg = {**cfg, "llm": {**cfg["llm"], **self.llm}}
        if self.tts and cfg.get("kind") == "chain" and cfg.get("tts"):
            return {**cfg, "tts": {**self.tts, "fallback": cfg["tts"]}}
        return cfg

    def line(self, key: str, text: str) -> str:
        """What the server says on its own (a reminder, a timer or alarm going off), in this agent's words."""
        t = self.lines.get(key)
        return t.replace("{human}", self.human_name).replace("{text}", text) if t else text


@dataclass
class Agents:
    default: str
    agents: dict[str, Agent]
    devices: dict[str, str] = field(default_factory=dict)     # device -> agent, where not the default

    def for_device(self, device: str | None) -> Agent:
        return self.agents[self.devices.get(device or "", self.default)]


def parse_agents(data: dict[str, Any], rel: Callable[[str], Path], brains: dict[str, Any],
                 device_agents: dict[str, str], env_devices: str = "") -> Agents:
    """`agent:` and `agents:` from voice.yaml (env-expanded); `device_agents` from the devices' `agent:` keys;
    `env_devices` is VOICE_DEVICE_AGENTS ("device=agent,..."), which overrides them."""
    raw = data.get("agents") or {}
    if not isinstance(raw, dict):
        raise AgentError("agents: must be a mapping of name to agent")
    agents = {DEFAULT: Agent()} if not raw else {}
    for name, a in raw.items():
        agents[str(name)] = _agent(str(name), a or {}, rel, brains)
    default = str(data.get("agent") or DEFAULT).strip()
    if default not in agents:
        raise AgentError(f"agent {default!r} is not one of {sorted(agents)}")
    devices = dict(device_agents)
    for pair in (p.strip() for p in (env_devices or "").split(",")):
        if not pair:
            continue
        dev, sep, ag = pair.partition("=")
        if not sep or not dev.strip() or not ag.strip():
            raise AgentError(f"VOICE_DEVICE_AGENTS: {pair!r} is not device=agent")
        devices[dev.strip()] = ag.strip()
    for dev, ag in devices.items():
        if ag not in agents:
            raise AgentError(f"device {dev}: agent {ag!r} is not one of {sorted(agents)}")
    return Agents(default=default, agents=agents, devices={d: a for d, a in devices.items() if a != default})


def _agent(name: str, a: dict[str, Any], rel, brains) -> Agent:
    unknown = set(a) - {"persona", "human_name", "tts", "brain", "lines", "llm", "description", "map_screen"}
    if unknown:
        raise AgentError(f"agent {name}: unknown keys {sorted(unknown)}")
    if not a.get("persona"):
        raise AgentError(f"agent {name}: needs a persona file")
    path = rel(a["persona"])
    if not path.exists():
        raise AgentError(f"agent {name}: {path} does not exist")
    tts = dict(a.get("tts") or {})
    if tts:
        if tts.get("vendor", "elevenlabs") not in TTS_VENDORS:
            raise AgentError(f"agent {name}: tts vendor must be one of {TTS_VENDORS}")
        if not tts.get("voice"):
            raise AgentError(f"agent {name}: tts needs a voice")
        tts.setdefault("vendor", "elevenlabs")
        for k, (lo, hi) in VOICE_FLOATS.items():
            if tts.get(k) in (None, ""):
                tts.pop(k, None)
                continue
            try:
                tts[k] = float(tts[k])
            except (TypeError, ValueError):
                raise AgentError(f"agent {name}: tts.{k} must be a number") from None
            if not lo <= tts[k] <= hi:
                raise AgentError(f"agent {name}: tts.{k} must be between {lo:g} and {hi:g}")
        if "tags" in tts and not isinstance(tts["tags"], bool):
            raise AgentError(f"agent {name}: tts.tags must be true or false")
        if tts.get("about") is not None:
            tts["about"] = " ".join(str(tts["about"]).split())
            if len(tts["about"]) > ABOUT_MAX:
                raise AgentError(f"agent {name}: tts.about is at most {ABOUT_MAX} characters")
    brain = a.get("brain") or None
    if brain and brain not in brains:
        raise AgentError(f"agent {name}: brain {brain!r} is not one of {sorted(brains)}")
    lines = {str(k): str(v) for k, v in (a.get("lines") or {}).items()}
    bad = set(lines) - set(LINES)
    if bad:
        raise AgentError(f"agent {name}: lines can only be {LINES}, not {sorted(bad)}")
    for k, v in lines.items():
        if "{text}" not in v:
            raise AgentError(f"agent {name}: lines.{k} needs {{text}} (what the server would have said)")
    llm = {k: v for k, v in dict(a.get("llm") or {}).items() if v not in (None, "")}
    bad = set(llm) - {"model", "effort"}
    if bad:
        raise AgentError(f"agent {name}: llm can only set model and effort, not {sorted(bad)}")
    human = str(a.get("human_name") or "friend").strip() or "friend"
    # Legacy `map_screen:` keys in existing agents/*.yaml are accepted and ignored (display routing follows the
    # activating device's paired screen).
    agent = Agent(name=name, persona_path=path, human_name=human, tts=tts, brain=brain, lines=lines, llm=llm,
                  persona_text=path.read_text())
    agent.prompt("")             # a persona without {rules} exactly once is refused now, not at the first turn
    return agent


def prompt_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


# A voice preview from the agent editor (D66) speaks with the form's unsaved voice: these are the only keys it may
# set, each checked here, so a page can't reach any other URL or option through the voice id.
_PREVIEW_ID = re.compile(r"\A[A-Za-z0-9_\-]{1,128}\Z")
_PREVIEW_MODEL = re.compile(r"\A[A-Za-z0-9_.\-]{0,64}\Z")
_PREVIEW_FLOATS = {**VOICE_FLOATS, "speed": (0.7, 1.2), "temperature": (0.0, 1.0), "top_p": (0.0, 1.0), "level": (0.0, 1.0),
                   "max_gain": (0.0, 20.0)}
PREVIEW_LATENCIES = ("normal", "balanced")


def preview_tts(raw: Any) -> dict[str, Any]:
    """The voice a preview speaks with, from the page: {} (the agent's brain's own voice) or a checked tts block
    (vendor, voice, model, speed, stability, similarity_boost, style for ElevenLabs; latency, temperature, top_p, level, max_gain for Fish).
    AgentError says what is wrong in words the page can show."""
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise AgentError("the voice must be an object")
    vendor = str(raw.get("vendor") or "")
    if not vendor:
        return {}
    if vendor not in TTS_VENDORS:
        raise AgentError(f"the speech provider must be one of {', '.join(TTS_VENDORS)}")
    voice = str(raw.get("voice") or "").strip()
    if not voice:
        raise AgentError("choose a voice first")
    if not _PREVIEW_ID.match(voice):
        raise AgentError("that voice ID doesn't look right (letters, digits, - and _ only)")
    out: dict[str, Any] = {"vendor": vendor, "voice": voice}
    model = str(raw.get("model") or "").strip()
    if not _PREVIEW_MODEL.match(model):
        raise AgentError("that voice model doesn't look right")
    if model:
        out["model"] = model
    allowed = ("speed", *VOICE_FLOATS) if vendor == "elevenlabs" else ("temperature", "top_p", "level", "max_gain")
    for k in allowed:
        if raw.get(k) in (None, ""):
            continue
        try:
            v = float(raw[k])
        except (TypeError, ValueError):
            raise AgentError(f"{k} must be a number") from None
        lo, hi = _PREVIEW_FLOATS[k]
        if not lo <= v <= hi:
            raise AgentError(f"{k} must be between {lo:g} and {hi:g}")
        out[k] = v
    if vendor == "fish" and raw.get("latency") not in (None, ""):
        if raw["latency"] not in PREVIEW_LATENCIES:
            raise AgentError(f"latency must be one of {', '.join(PREVIEW_LATENCIES)}")
        out["latency"] = raw["latency"]
    return out
