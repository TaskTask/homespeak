# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Build brains from voice.yaml blocks."""
from __future__ import annotations

from typing import Any

from ..speech.base import STT, TTS
from .base import Brain
from .chain import ChainBrain
from .llm import make_llm


def make_stt(cfg: dict[str, Any] | None) -> STT | None:
    if not cfg:
        return None
    from ..speech import elevenlabs
    v, model = cfg.get("vendor", "elevenlabs"), cfg.get("model", "scribe_v3_live")
    if v != "elevenlabs":
        raise ValueError(f"unknown stt vendor {v}")
    if cfg.get("mode") == "batch":
        return elevenlabs.ScribeBatchSTT(model=model)
    return elevenlabs.ScribeRealtimeSTT(model=model, silence_s=float(cfg.get("silence_s", 0.5)),
                                        keyterms=cfg.get("keyterms"))


def make_tts(cfg: dict[str, Any] | None) -> TTS | None:
    if not cfg:
        return None
    vendor = cfg.get("vendor", "elevenlabs")
    if vendor == "fish":                      # a persona's voice (#27); its fallback is the brain's own tts
        from ..speech.fish import FishTTS
        opts = {k: cfg[k] for k in ("model", "latency", "temperature", "top_p", "level", "max_gain") if k in cfg}
        return FishTTS(voice=cfg["voice"], fallback=make_tts(cfg.get("fallback")), **opts)
    if vendor != "elevenlabs":
        raise ValueError(f"unknown tts vendor {vendor}")
    from ..speech import elevenlabs
    return elevenlabs.ElevenLabsTTS(voice=cfg["voice"], model=cfg.get("model") or "eleven_flash_v2_5",
                                    speed=cfg.get("speed"), stability=cfg.get("stability"),
                                    similarity_boost=cfg.get("similarity_boost"), style=cfg.get("style"),
                                    tags=bool(cfg.get("tags")))


def make_brain(name: str, cfg: dict[str, Any], system_prompt: str) -> Brain:
    kind = cfg.get("kind")
    if kind in ("chain", "text"):
        return ChainBrain(name, system_prompt, make_llm(cfg["llm"]), make_stt(cfg.get("stt")),
                          make_tts(cfg.get("tts")))
    if kind == "realtime":
        from .realtime import make_realtime
        return make_realtime(name, cfg, system_prompt)
    raise ValueError(f"brain {name}: unknown kind {kind}")


class BrainCache:
    """Brains made on first use. A name is a brain from voice.yaml ("chain-haiku": the default agent's) or
    "agent/brain" ("rocky/chain-haiku": that brain with the agent's prompt and voice, #27)."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._made: dict[str, Brain] = {}

    def __call__(self, name: str) -> Brain:
        if name not in self._made:
            agent, _, brain = name.rpartition("/")
            a = self.cfg.agent(agent or None)
            self._made[name] = make_brain(brain, a.brain_cfg(self.cfg.brains[brain]), self.cfg.prompt_for(a.name))
        return self._made[name]

    def clear(self) -> None:
        """Forget the brains made so far: the next turn makes them again from the (reloaded) config. A turn under
        way keeps the brain it has."""
        self._made.clear()
