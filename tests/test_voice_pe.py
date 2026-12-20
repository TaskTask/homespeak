# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The Voice PE firmware's config (esphome/voice-pe.yaml): what it must keep pinned and what it must take out.
It is validated and built in CI (.github/workflows/satellite1.yml), with the Satellite1."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ESPHOME = ROOT / "esphome"


def _pin(path: Path) -> str:
    m = re.search(r'homespeak_pin:\s*"?([0-9a-f]{64})"?', path.read_text())
    assert m, f"{path.name}: the full 64-hex pin is built in"
    return m.group(1)


def test_it_pins_the_same_server_as_the_satellite1():
    assert _pin(ESPHOME / "voice-pe.yaml") == _pin(ESPHOME / "satellite1.yaml")


def test_everything_it_fetches_is_pinned_to_one_release():
    text = (ESPHOME / "voice-pe.yaml").read_text()
    ref = re.search(r'voice_pe_ref:\s*"?([\w.]+)"?', text).group(1)
    assert re.fullmatch(r"\d+\.\d+\.\d+", ref)                                # a release tag, never dev
    assert "ref: ${voice_pe_ref}" in text
    assert f"raw/{ref}/sounds" in text                                         # their sounds, not raw/dev
    assert "github://esphome/home-assistant-voice-pe@${voice_pe_ref}" in text  # voice_kit, not their dev branch
    # their api / micro_wake_word come back from the ESPHome release CI installs
    pinned = re.search(r"pip install esphome==([\d.]+)", (ROOT / ".github/workflows/satellite1.yml").read_text())
    assert f"github://esphome/esphome@{pinned.group(1)}" in text


def test_home_assistant_voice_and_sendspin_are_taken_out():
    strip = (ESPHOME / "voice-pe" / "strip_ha_voice.yaml").read_text()
    assert "voice_assistant: !remove" in strip and "sendspin: !remove" in strip
    assert "id: !remove sendspin_media_source" in strip and "id: !remove sendspin_group_media_player" in strip
    ours = (ESPHOME / "voice-pe" / "homespeak.yaml").read_text()
    assert "sendspin" not in ours.replace("Sendspin", "")
    assert "voice_assistant." not in ours and "id(va)" not in ours
    assert "sources: [http_media_source]" in ours


def test_the_8mb_build_is_its_own_board_with_the_same_config():
    text = (ESPHOME / "voice-pe-8mb.yaml").read_text()
    assert "file: voice-pe.yaml" in text and "board: voice-pe-8mb" in text and "flash_size: 8MB" in text
    assert "board: ${board}" in (ESPHOME / "voice-pe" / "homespeak.yaml").read_text()
