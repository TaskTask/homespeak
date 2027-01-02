# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Build brains from voice.yaml blocks."""
from __future__ import annotations

import logging
from typing import Any

from ..speech.base import MAX_KEYTERM_CHARS, MAX_KEYTERMS, STT, TTS, merge_keyterms  # noqa: F401 (tests)
from .base import Brain
from .chain import ChainBrain
from .llm import make_llm

log = logging.getLogger(__name__)


def make_stt(cfg: dict[str, Any] | None, extra_keyterms: list[str] | None = None) -> STT | None:
    """`extra_keyterms`: words every live session should catch (the sleep sounds' names); `sound_keyterms: false`
    in the stt block leaves them out, keeping only the block's own `keyterms`."""
    if not cfg:
        return None
    from ..speech import elevenlabs
    from ..speech.base import UNSURE_MEAN_LOGPROB, UNSURE_WORD_LOGPROB
    v, model = cfg.get("vendor", "elevenlabs"), cfg.get("model", "scribe_v3_live")
    if v != "elevenlabs":
        raise ValueError(f"unknown stt vendor {v}")
    if cfg.get("mode") == "batch":
        return elevenlabs.ScribeBatchSTT(model=model)
    stt = elevenlabs.ScribeRealtimeSTT(model=model, silence_s=float(cfg.get("silence_s", 0.5)),
                                        keyterms=merge_keyterms(cfg.get("keyterms"),
                                                                None if cfg.get("sound_keyterms") is False
                                                                else extra_keyterms),
                                        unsure_word_logprob=float(cfg.get("unsure_word_logprob",
                                                                          UNSURE_WORD_LOGPROB)),
                                        unsure_mean_logprob=float(cfg.get("unsure_mean_logprob",
                                                                          UNSURE_MEAN_LOGPROB)))
    return with_fallback(stt, cfg.get("fallback", True))


_FALLBACK_NOTED: set[str] = set()


def with_fallback(stt: STT, setting: Any) -> STT:
    """Scribe with the local engine behind it (#34, speech/fallback.py), when the model is installed and the stt
    block doesn't say `fallback: false`. Without the model the STT is Scribe alone, as before."""
    if setting is False:
        return stt
    from ..speech import local
    ok, why = local.available()
    if not ok:
        if why not in _FALLBACK_NOTED:
            _FALLBACK_NOTED.add(why)
            log.info("speech to text: no local fallback (%s)", why)
        return stt
    from ..speech.fallback import FallbackSTT
    return FallbackSTT(stt, local.LocalSTT())


_TTS_FALLBACK_NOTED: set[str] = set()


def with_tts_fallback(tts: TTS, setting: Any = True) -> TTS:
    """An ElevenLabs voice with the local one behind it (D154, speech/tts_fallback.py), when the model is installed
    and the tts block doesn't say `local_fallback: false`. Without the model the voice is ElevenLabs alone."""
    if setting is False:
        return tts
    from ..speech import local_tts
    ok, why = local_tts.available()
    if not ok:
        if why not in _TTS_FALLBACK_NOTED:
            _TTS_FALLBACK_NOTED.add(why)
            log.info("text to speech: no local fallback (%s)", why)
        return tts
    from ..speech.tts_fallback import FallbackTTS
    return FallbackTTS(tts, local_tts.LocalTTS())


def make_tts(cfg: dict[str, Any] | None, local_fallback: bool = True) -> TTS | None:
    """`local_fallback=False`: no local voice behind it (the agent editor's preview of a voice, D66)."""
    if not cfg:
        return None
    vendor = cfg.get("vendor", "elevenlabs")
    if vendor == "fish":                      # a persona's voice (#27); its fallback is the brain's own tts
        from ..speech.fish import FishTTS
        opts = {k: cfg[k] for k in ("model", "latency", "temperature", "top_p", "level", "max_gain") if k in cfg}
        return FishTTS(voice=cfg["voice"], fallback=make_tts(cfg.get("fallback"),
                                                                  local_fallback and cfg.get("local_fallback", True)
                                                                  is not False), **opts)
    if vendor != "elevenlabs":
        raise ValueError(f"unknown tts vendor {vendor}")
    from ..speech import elevenlabs
    tts = elevenlabs.ElevenLabsTTS(voice=cfg["voice"], model=cfg.get("model") or "eleven_flash_v2_5",
                                   speed=cfg.get("speed"), stability=cfg.get("stability"),
                                   similarity_boost=cfg.get("similarity_boost"), style=cfg.get("style"),
                                   tags=bool(cfg.get("tags")))
    return with_tts_fallback(tts, cfg.get("local_fallback", True) if local_fallback else False)


def make_brain(name: str, cfg: dict[str, Any], system_prompt: str, keyterms: list[str] | None = None) -> Brain:
    kind = cfg.get("kind")
    if kind in ("chain", "text"):
        return ChainBrain(name, system_prompt, make_llm(cfg["llm"]), make_stt(cfg.get("stt"), keyterms),
                          make_tts(cfg.get("tts")))
    if kind == "realtime":
        from .realtime import make_realtime
        return make_realtime(name, cfg, system_prompt)
    raise ValueError(f"brain {name}: unknown kind {kind}")


class BrainCache:
    """Brains made on first use. A name is a brain from voice.yaml ("chain-haiku": the default agent's) or
    "agent/brain" ("rocky/chain-haiku": that brain with the agent's prompt and voice, #27)."""

    def __init__(self, cfg, keyterms: list[str] | None = None):
        self.cfg = cfg
        self.keyterms = keyterms or []      # for every brain's speech-to-text: the sleep sounds' names
        self._made: dict[str, Brain] = {}

    def __call__(self, name: str) -> Brain:
        if name not in self._made:
            agent, _, brain = name.rpartition("/")
            a = self.cfg.agent(agent or None)
            self._made[name] = make_brain(brain, a.brain_cfg(self.cfg.brains[brain]), self.cfg.prompt_for(a.name),
                                          self.keyterms)
        return self._made[name]

    def clear(self) -> None:
        """Forget the brains made so far: the next turn makes them again from the (reloaded) config. A turn under
        way keeps the brain it has."""
        self._made.clear()
