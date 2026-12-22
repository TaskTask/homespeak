# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The macOS app (clients/macos) is built and tested on a macOS runner; these keep its copies of server facts in step."""
import re
from pathlib import Path

from homespeak.voice.config import load_config
from homespeak.voice.sounds.catalog import Catalog

ROOT = Path(__file__).parent.parent
SWIFT = ROOT / "clients" / "macos" / "Sources" / "NightstandCore"


def test_generated_recipes_match_sounds_yaml():
    """Recipe.all in Sounds.swift plays the same generated sounds as sounds.yaml."""
    src = (SWIFT / "Sounds.swift").read_text()
    table = re.search(r"static let all: \[String: Recipe\] = \[(.*?)\n    \]", src, re.S).group(1)
    swift = {}
    for sid, noise, hz in re.findall(r'"(\w+)": Recipe\(noise: \.(\w+)(?:, lowpassHz: ([\d.]+))?\)', table):
        swift[sid] = {"noise": noise, **({"lowpass_hz": float(hz)} if hz else {})}
    cat = Catalog.load(ROOT / "sounds.yaml")
    want = {s.id: {k: float(v) if k == "lowpass_hz" else v for k, v in s.recipe.items()}
            for s in cat.sounds.values() if s.kind == "generated"}
    assert swift == want


def test_voice_mac_device_in_voice_yaml():
    cfg = load_config(ROOT / "evals/house/voice.yaml", env={})
    dev = cfg.device("voice-mac")
    assert dev and dev.room == "bedroom" and dev.screen is None
    assert 'legacyDeviceName = "voice-mac"' in (ROOT / "clients/macos/Sources/NightstandVoice/Prefs.swift").read_text()
