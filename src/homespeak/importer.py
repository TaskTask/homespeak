# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Make a Homespeak config directory from a nightstand-voice config (its voice.yaml, entities.yaml and persona
files) and the environment it ran with (VOICE_SCREEN, VOICE_DEVICE_AGENTS, HUMAN_NAME, ...): what the old stack set
in the stack's environment becomes plain config the web page edits.

    homespeak import --from /path/to/nightstand-voice --out config/

voice/voice.yaml keeps the old file's text and comments, without the blocks that now live elsewhere (agents:,
agent:, devices: go to agents/ and devices.yaml; prompt: and sounds: ship with the code; server.data_dir is the
app's data directory). ${VAR} stays as it is there (HA_URL, TZ, ...: still the environment's)."""
from __future__ import annotations

import os
import re
from pathlib import Path

import yaml

from .core.store import HEADER, _write, clean_agent
from .voice.agents import _COMMENT
from .voice.config import expand_env, load_home

MOVED = ("agent", "agents", "devices", "prompt", "sounds")


def strip_blocks(text: str, keys: tuple[str, ...] = MOVED) -> str:
    """Remove top-level `key:` blocks (and the comment lines just above each) and server's data_dir line."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    skipping = False
    for ln in lines:
        top = re.match(r"^([A-Za-z_][\w-]*):", ln)
        if top:
            skipping = top.group(1) in keys
            if skipping:
                while out and out[-1].startswith("#"):
                    out.pop()
        elif skipping and (ln.startswith((" ", "\t")) or not ln.strip()):
            continue
        elif skipping and ln.startswith("#"):
            continue
        if skipping:
            continue
        if re.match(r"^\s+data_dir:", ln):
            continue
        out.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "".join(out))


def import_voice(src: Path, out: Path, env: dict[str, str] | None = None, voice_yaml: str = "voice.yaml",
                 entities: str = "entities.yaml") -> dict[str, list[str]]:
    env = dict(os.environ if env is None else env)
    src, out = Path(src), Path(out)
    text = (src / voice_yaml).read_text()
    raw = yaml.safe_load(text) or {}
    data = expand_env(raw, env)
    if (out / "voice" / "voice.yaml").exists():
        raise SystemExit(f"{out} already has voice/voice.yaml; import into an empty directory")
    _write(out / "voice" / "voice.yaml", "# Voice settings for this house (imported from nightstand-voice). No secrets: "
           "${VAR} comes from the environment.\n" + strip_blocks(text))
    _write(out / "voice" / "entities.yaml", (src / entities).read_text())
    agents = data.get("agents") or {}
    for name, a in agents.items():
        persona = (src / a["persona"]).read_text()
        settings = clean_agent({k: v for k, v in a.items() if k != "persona"})
        _write(out / "agents" / f"{name}.yaml", HEADER + yaml.safe_dump(settings, sort_keys=False, allow_unicode=True))
        _write(out / "agents" / f"{name}.md", persona)
    devmap = {}
    for pair in (p.strip() for p in env.get("VOICE_DEVICE_AGENTS", "").split(",")):
        if "=" in pair:
            d, _, ag = pair.partition("=")
            devmap[d.strip()] = ag.strip()
    devices = {}
    for name, d in (data.get("devices") or {}).items():
        # side (which side of the bed) is not carried over: a device's area is the only place it has
        dev = {"capabilities": ["voice"], **{k: v for k, v in (d or {}).items() if v not in (None, "") and k != "side"}}
        if devmap.get(name):
            dev["agent"] = devmap[name]
        devices[name] = dev
    for name, d in list(devices.items()):        # each paired screen: a display device of its own (phase 2 drives it)
        scr = d.get("screen")
        if scr and scr not in devices:
            devices[scr] = {"capabilities": ["display"], "room": d.get("room"),
                            "note": "voice overlay over the voice link; its pages stay on the NSPanel add-on until phase 2"}
    _write(out / "devices.yaml", HEADER + yaml.safe_dump(
        {"default_agent": str(data.get("agent") or "default"), "devices": devices}, sort_keys=False))
    load_home(out, env)          # the result must load, or the import failed
    return {"agents": sorted(agents), "devices": sorted(devices)}


def persona_body(text: str) -> str:
    return _COMMENT.sub("", text, count=1)
