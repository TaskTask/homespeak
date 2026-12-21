# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""tools/firmware/check_no_ota.py: CI's check that no published image has an OTA password or ESPHome native OTA,
and the ESPHome configs that keep native OTA out of every CI build."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "firmware"))
import check_no_ota  # noqa: E402

CANARY = "ci-ota-canary-0123456789abcdef01234567"


def _run(tmp_path: Path, data: bytes) -> int:
    img = tmp_path / "firmware.ota.bin"
    img.write_bytes(b"\xe9" + bytes(64) + data + bytes(64))
    return check_no_ota.main(["--canary", CANARY, str(img)])


def test_a_clean_image_passes(tmp_path):
    assert _run(tmp_path, b"homespeak-1a2b3c4 voice-pe") == 0


def test_the_canary_fails_it(tmp_path):
    assert _run(tmp_path, CANARY.encode()) == 1


def test_native_ota_fails_it_even_without_a_password(tmp_path):
    assert _run(tmp_path, b"\x00esphome.ota\x00") == 1


def test_a_short_canary_is_refused(tmp_path):
    (tmp_path / "x.bin").write_bytes(b"")
    with pytest.raises(SystemExit):
        check_no_ota.main(["--canary", "short", str(tmp_path / "x.bin")])


@pytest.mark.parametrize("config", ["satellite1.yaml", "voice-pe.yaml"])
def test_every_build_defaults_to_no_native_ota(config):
    text = (ROOT / "esphome" / config).read_text()
    assert re.search(r"^  homespeak_ota: ota/off\.yaml$", text, re.M)
    assert "  ota: !include ${homespeak_ota}" in text
    off = (ROOT / "esphome" / "ota" / "off.yaml").read_text()
    assert "id: !remove ota_esphome" in off and "platform: homespeak" in off
    assert "platform: esphome\n    id: !remove" in off and "password" not in off.split("\nota:\n", 1)[1]


def test_the_stand_in_ota_platform_listens_on_nothing():
    comp = ROOT / "esphome" / "components" / "homespeak"
    src = (comp / "ota.py").read_text() + (comp / "backend_ota.h").read_text()
    for word in ("CONF_PORT", "CONF_PASSWORD", "socket", "AUTO_LOAD", "register_action"):
        assert word not in src


def test_no_yaml_builds_in_an_ota_password():
    for path in (ROOT / "esphome").rglob("*.yaml"):
        if ".esphome" in path.parts or path.name == "secrets.yaml":
            continue
        text = path.read_text()
        assert "ota_password" not in text, path
        if path.name != "local.yaml":
            assert "HOMESPEAK_OTA_PASSWORD" not in text, path


def test_ci_never_turns_native_ota_on_and_checks_every_image():
    wf = (ROOT / ".github" / "workflows" / "satellite1.yml").read_text()
    assert "ota/local.yaml" not in wf and "homespeak_ota" not in wf
    assert 'check_no_ota.py --canary "$OTA_CANARY"' in wf
