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


def test_why_the_last_link_ended_is_checked_and_said():
    """1.13 (Dec 25 2026: the Satellite1's link dropped during music with no reason anywhere)."""
    from homespeak.voice.devices.hub import diag_line, parse_diag
    d = parse_diag({"heap_free": 71680, "heap_min": 6144, "heap_min_during": "turn,reply,music", "heap_min_at_s": 21000,
                    "drop": {"why": "error: esp_transport_write() returned 0, errno=11", "during": "turn,music",
                             "at_s": 22150, "heap_free": 8192, "heap_min": 6144, "heap_largest": 4096}})
    assert d["heap_min_during"] == "turn,reply,music" and d["heap_min_at_s"] == 21000
    assert d["drop"] == {"why": "error: esp_transport_write() returned 0, errno=11", "during": "turn,music",
                         "at_s": 22150, "heap_free": 8192, "heap_min": 6144, "heap_largest": 4096}
    assert diag_line(d) == ("heap 70 kB (min 6 kB), heap low during turn,reply,music at 21000 s, last link ended at "
                            "22150 s during turn,music: error: esp_transport_write() returned 0, errno=11 (heap free 8 kB, "
                            "min 6 kB, largest 4 kB)")
    # a log-line injection, a bad activity list, no reason: dropped
    bad = parse_diag({"heap_min_during": "music\nFAKE", "drop": {"why": "x\nFAKE line" + "y" * 200, "during": "A B"}})
    assert "heap_min_during" not in bad and "\n" not in bad["drop"]["why"] and len(bad["drop"]["why"]) == 96
    assert "during" not in bad["drop"]
    assert "drop" not in parse_diag({"drop": {"during": "music"}}) and "drop" not in parse_diag({"drop": "x"})


def test_reply_audio_runs_further_ahead_only_on_a_device_that_holds_it():
    from homespeak.voice.devices.hub import LEAD_S, lead_for
    assert lead_for(None) == LEAD_S == 0.4          # a device that doesn't say: as before
    assert lead_for(4) == 1.5                        # the Satellite1 (4 s of reply speech): 1.5 s ahead
    assert lead_for(60) == 1.5                       # never more than 1.5 s
    assert lead_for(0.5) == LEAD_S and lead_for("x") == LEAD_S and lead_for(float("nan")) == LEAD_S
    hello = json.loads((ROOT / "esphome" / "tests" / "fixtures" / "device_hello.json").read_text())
    assert lead_for(hello["caps"]["playout_s"]) == 1.5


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


def test_the_satellite1_keeps_network_buffers_and_audio_stacks_out_of_internal_ram():
    """#166: music starting as a sleep sound stopped took free internal RAM to 1 kB (the #137 failures came at 9 kB).
    Wi-Fi's and lwIP's buffers go to PSRAM first, without the bigger static Wi-Fi pools in internal RAM that option
    would bring by default, and the mixer's and resamplers' task stacks go to PSRAM."""
    text = (ROOT / "esphome" / "homespeak" / "homespeak.yaml").read_text()
    conf = yaml.safe_load(text.replace("!extend ", "EXTEND ").replace("!", ""))
    opts = conf["esp32"]["framework"]["sdkconfig_options"]
    assert opts["CONFIG_SPIRAM_TRY_ALLOCATE_WIFI_LWIP"] == "y"
    # IDF's defaults with it: 16 static RX, a BA window of 16, 16 static TX (about 36 kB more, for good)
    assert int(opts["CONFIG_ESP_WIFI_STATIC_RX_BUFFER_NUM"]) == 10
    assert int(opts["CONFIG_ESP_WIFI_RX_BA_WIN"]) <= int(opts["CONFIG_ESP_WIFI_STATIC_RX_BUFFER_NUM"])
    assert int(opts["CONFIG_ESP_WIFI_STATIC_TX_BUFFER_NUM"]) <= 8
    # FutureProofHomes' speakers are extended (their ids), ours is new
    stacks = {s["id"]: s.get("task_stack_in_psram") for s in conf["speaker"]}
    assert stacks == {"homespeak_resampling_speaker": True, "EXTEND announcement_resampling_speaker": True,
                      "EXTEND media_resampling_speaker": True, "EXTEND mixing_speaker": True}
    media = {s["id"]: s for s in conf["media_source"]}
    assert media["EXTEND http_media_source"]["task_stack_in_psram"] is True


def test_the_device_queue_depth_matches_the_firmware():
    """DEVICE_EVENT_QUEUE is the firmware's kMaxEvents: change one, change both."""
    from homespeak.voice.devices.hub import DEVICE_EVENT_QUEUE
    src = (ROOT / "esphome" / "components" / "homespeak" / "ws_link.cpp").read_text()
    m = re.search(r"kMaxEvents\s*=\s*(\d+)", src)
    assert m and int(m.group(1)) == DEVICE_EVENT_QUEUE


def test_a_reply_never_bursts_more_frames_than_the_device_can_queue():
    """The first burst of a reply at the longest lead fits the device's link queue, with room for control messages
    (Codex on #78: 2 s allowed about 101 back-to-back frames into a 96-event queue that drops the oldest audio)."""
    import asyncio
    import types

    from homespeak.voice.devices import hub as hub_mod

    now = [1000.0]
    bursts: list[int] = []
    run = [0]

    class Link:
        async def send_bytes(self, _b: bytes) -> None:
            run[0] += 1

    async def fake_sleep(s: float) -> None:
        bursts.append(run[0])
        run[0] = 0
        now[0] += s

    sat = types.SimpleNamespace(lead_s=hub_mod.lead_for(60), link=Link())
    at = types.SimpleNamespace(sat=sat, number=1, spk_seq=0, cancelled=asyncio.Event(),
                               exchange_cancel=asyncio.Event())
    pcm = b"\0\0" * 16000 * 6  # 6 s of reply speech, all ready at once
    clock = {"start": now[0], "samples": 0}
    orig_mono, orig_sleep = hub_mod.time.monotonic, hub_mod.asyncio.sleep
    hub_mod.time.monotonic, hub_mod.asyncio.sleep = (lambda: now[0]), fake_sleep
    try:
        asyncio.run(hub_mod.Hub._send_speaker(None, at, pcm, clock))
    finally:
        hub_mod.time.monotonic, hub_mod.asyncio.sleep = orig_mono, orig_sleep
    bursts.append(run[0])
    assert clock["samples"] == 16000 * 6                       # all of it went
    assert max(bursts) <= hub_mod.DEVICE_EVENT_QUEUE - hub_mod.EVENT_MARGIN
    assert max(bursts) >= int(hub_mod.MAX_LEAD_S / hub_mod.FRAME_S)  # and the lead is still used


def test_the_satellite1s_hello_gets_flac_48k():
    """Its caps.media (homespeak.yaml's media:, in the firmware's own hello) on a good link: FLAC 16-bit 48 kHz."""
    from homespeak.voice.devices.hub import parse_diag
    from homespeak.voice.media.formats import choose, parse_media_caps
    hello = json.loads((ROOT / "esphome" / "tests" / "fixtures" / "device_hello.json").read_text())
    assert hello["proto"] == {"major": 1, "minor": 10}
    caps = parse_media_caps(hello["caps"]["media"])
    f = choose(caps, parse_diag(hello["diag"]))
    assert (f.codec, f.rate, f.channels, f.bits) == ("flac", 48000, 2, 16)
    assert choose(caps, {**parse_diag(hello["diag"]), "rssi": -80}).codec == "mp3"   # weak Wi-Fi: MP3 320
    conf = yaml.safe_load((ROOT / "esphome" / "homespeak" / "homespeak.yaml").read_text().replace("!", ""))
    assert conf["homespeak"]["media"]["formats"] == hello["caps"]["media"]["formats"]
    assert conf["homespeak"]["media"]["buffer_s"] == hello["caps"]["media"]["buffer_s"]
