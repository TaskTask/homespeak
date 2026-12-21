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
    assert 'BOARDS = {"satellite1": "satellite1-"}' in init     # the ID's prefix comes from the board
    assert "device_id" not in init.lower().replace("device_id_from_mac", "")


def test_the_hello_health_is_checked_and_said_in_one_line():
    from homespeak.voice.devices.hub import diag_line, parse_diag
    hello = json.loads((ROOT / "esphome" / "tests" / "fixtures" / "device_hello.json").read_text())
    d = parse_diag(hello["diag"])
    assert d == {"rssi": -61, "bssid": "02:00:00:00:00:01", "channel": 36, "reset": "software", "uptime_s": 42,
                 "heap_free": 61000, "heap_min": 48000, "psram_free": 4200000, "wifi_drops": 1, "links": 1}
    assert diag_line(d) == ("Wi-Fi -61 dBm (02:00:00:00:00:01, ch 36), reset software, up 42 s, heap 59 kB "
                            "(min 46 kB), PSRAM 4101 kB, Wi-Fi drops 1, link 1")
    # anything else is dropped: unknown keys, wrong types, out of range, a log-line injection
    assert parse_diag({"rssi": 5, "bssid": "nope", "reset": "x\nFAKE", "heap_free": -1, "uptime_s": True,
                       "channel": 0, "secret": "x"}) == {}
    assert parse_diag("junk") == {} and parse_diag(None) == {}


def test_reply_audio_runs_further_ahead_only_on_a_device_that_holds_it():
    from homespeak.voice.devices.hub import LEAD_S, lead_for
    assert lead_for(None) == LEAD_S == 0.4          # a device that doesn't say: as before
    assert lead_for(4) == 2.0                        # the Satellite1 (4 s of reply speech): 2 s ahead
    assert lead_for(60) == 2.0                       # never more than 2 s
    assert lead_for(0.5) == LEAD_S and lead_for("x") == LEAD_S and lead_for(float("nan")) == LEAD_S
    hello = json.loads((ROOT / "esphome" / "tests" / "fixtures" / "device_hello.json").read_text())
    assert lead_for(hello["caps"]["playout_s"]) == 2.0


def test_the_satellite1_boosts_its_mic_with_the_limiter_not_gain_factor():
    """gain_factor clamps (a loud turn at -8 dBFS would clip at x4); the component's mic_gain has a limiter."""
    conf = yaml.safe_load((ROOT / "esphome" / "homespeak" / "homespeak.yaml").read_text().replace("!", ""))
    hs = conf["homespeak"]
    assert hs["mic_gain"] == 4
    assert "gain_factor" not in hs["microphone"]


def test_the_satellite1_keeps_wifi_out_of_modem_sleep():
    """ESPHome's ESP32 default (LIGHT) holds traffic to the next beacon: replies stalled past the play-out buffer."""
    conf = yaml.safe_load((ROOT / "esphome" / "homespeak" / "homespeak.yaml").read_text().replace("!", ""))
    assert str(conf["wifi"]["power_save_mode"]).lower() == "none"
