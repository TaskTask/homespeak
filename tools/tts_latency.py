# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Time to first audio for each voice agent's TTS in voice.yaml (#27).

    ELEVENLABS_API_KEY=... FISH_AUDIO_API_KEY=... python tools/tts_latency.py [--runs 5]

For each voice and phrase: ms from the request to the first PCM chunk, and to the end. Prints medians. Keys come
from the environment only; nothing is saved."""
from __future__ import annotations

import argparse
import asyncio
import statistics
import time
from pathlib import Path

from homespeak.voice.brains.factory import make_tts
from homespeak.voice.config import load_config

PHRASES = ["Lamp off.", "Ocean sound, all night. Is good.",
           "Answer: about twelve degrees tomorrow, rain after noon. Take coat, human."]


async def one(tts, text: str) -> tuple[float, float, int]:
    t0 = time.monotonic()
    first, n = None, 0
    async for pcm in tts.synthesize(text):
        if first is None:
            first = time.monotonic() - t0
        n += len(pcm)
    return first * 1000, (time.monotonic() - t0) * 1000, n


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=5)
    a = ap.parse_args()
    root = Path(__file__).parent.parent
    c = load_config(root / "evals/house/voice.yaml", env={})
    voices = {}
    for name in c.agents.agents:                                  # each agent's voice, without its fallback
        cfg = c.agent(name).brain_cfg(c.brains[c.agent(name).brain or c.brain])["tts"]
        voices[f"{name} ({cfg['vendor']})"] = {k: v for k, v in cfg.items() if k != "fallback"}
    for name, cfg in voices.items():
        tts = make_tts(cfg)
        try:
            await one(tts, "Hello.")                              # not counted: the first DNS lookup
        except RuntimeError as e:
            print(f"{name:14s} skipped: {e}")
            continue
        firsts, totals = [], []
        for _ in range(a.runs):
            for p in PHRASES:
                f, t, n = await one(tts, p)
                firsts.append(f)
                totals.append(t)
                await asyncio.sleep(0.3)
        print(f"{name:14s} first audio median {statistics.median(firsts):5.0f} ms "
              f"(min {min(firsts):4.0f}, max {max(firsts):5.0f}); whole phrase median {statistics.median(totals):5.0f} ms;"
              f" n={len(firsts)}")


if __name__ == "__main__":
    asyncio.run(main())
