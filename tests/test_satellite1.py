# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The Satellite1 firmware's side of things the server owns (esphome/): its built-in clips, its generated sleep
sounds and its config. The firmware itself is tested on the host by esphome/tests/run.sh and built in CI
(.github/workflows/satellite1.yml); its hellos are replayed against the server in tests/test_pairing.py."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from homespeak.voice.sounds import nsnd, wake

ROOT = Path(__file__).resolve().parents[1]
COMP = ROOT / "esphome" / "components" / "homespeak"
ASSETS = COMP / "assets"


@pytest.mark.parametrize("sid", sorted(wake.SOUNDS))
def test_the_wake_chimes_built_in_are_the_recipes(sid, tmp_path):
    """The firmware chimes on a wake from its own copy (no download): it must be the server's wake sound."""
    pcm = (wake.render(sid, 16000) * 32767).round().astype("int16")
    want = nsnd.write(tmp_path / "x.nsnd", f"wake_{sid}", pcm, 16000, loop=False)
    assert (ASSETS / f"wake_{sid}.nsnd").read_bytes() == want, "run tools/satellite1/make_assets.py"


@pytest.mark.parametrize("name", ["pairing_code"] + [f"digit_{d}" for d in range(10)])
def test_the_spoken_code_clips_are_there(name):
    header, pcm = nsnd.read(ASSETS / f"{name}.nsnd")
    assert header.rate == 16000 and not header.flags & 1
    assert 0.15 < len(pcm) / 16000 < (2.5 if name == "pairing_code" else 1.0)


def test_only_known_assets_and_small():
    names = {p.stem for p in ASSETS.glob("*.nsnd")}
    assert names == {f"wake_{s}" for s in wake.SOUNDS} | {"pairing_code"} | {f"digit_{d}" for d in range(10)}
    assert sum(p.stat().st_size for p in ASSETS.glob("*.nsnd")) < 200_000      # it all goes in the firmware


def test_the_generated_sleep_sounds_match_sounds_yaml():
    cat = yaml.safe_load((ROOT / "sounds.yaml").read_text())
    sounds = cat.get("sounds", cat)
    want = {sid: (s["recipe"]["noise"], float(s["recipe"].get("lowpass_hz") or 0))
            for sid, s in sounds.items() if s.get("kind") == "generated"}
    src = (COMP / "sounds.cpp").read_text()
    got = {m[0]: (m[1].lower(), float(m[2]))
           for m in re.findall(r'id == "(\w+)"\)\s*return Recipe\{Recipe::Noise::(\w+), ([\d.]+)f\}', src)}
    assert got == want
    hello = json.loads((ROOT / "esphome" / "tests" / "fixtures" / "device_hello.json").read_text())
    assert hello["caps"]["generated"] == sorted(want)


def test_the_yaml_pins_the_certificate_and_never_configures_the_device_id():
    text = (ROOT / "esphome" / "satellite1.yaml").read_text()
    pin = re.search(r'homespeak_pin:\s*"?([0-9a-f]{64})"?', text)
    assert pin, "the full 64-hex pin is built in"
    init = (COMP / "__init__.py").read_text()
    # the ID's prefix comes from the board (both Voice PE flash sizes are voice-pe-)
    assert 'BOARDS = {"satellite1": "satellite1-", "voice-pe": "voice-pe-", "voice-pe-8mb": "voice-pe-"}' in init
    assert "device_id" not in init.lower().replace("device_id_from_mac", "")
