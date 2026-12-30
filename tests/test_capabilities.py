# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""One answer for what each device can do (core/capabilities.py, D124), from the hellos devices already send."""
from homespeak.core.capabilities import BY_NAME, REGISTRY, resolve
from homespeak.core.web import Core
from homespeak.screens import p2
from homespeak.voice.app import Server
from homespeak.voice.devices.hub import Hub
from homespeak.voice.turnlog.store import TurnLog

from test_chain_and_hub import FakeLink
from test_screens_p2 import Link, engine, sample


def states(caps):
    return {n: e["state"] for n, e in caps.items()}


# Recorded shapes of each device's hello (made up values, real fields).
SATELLITE1_19 = {"connected": True, "proto": "1.9", "board": "satellite1", "fw": "satellite1-1a2b3c4",
                 "caps": {"wake_words": ["okay_nabu"], "generated": ["brown", "pink"], "speaker": True, "aec": True,
                          "display": False, "notices": True, "playout_s": 4.0, "preroll": True,
                          "media": {"formats": ["flac", "mp3"], "rates": [48000], "channels": 2, "buffer_s": 6}}}
SATELLITE1_13 = {"connected": True, "proto": "1.3", "board": "satellite1", "fw": "satellite1-0a0b0c0",
                 "caps": {"wake_words": ["okay_nabu"], "speaker": True, "aec": True, "display": False,
                          "playout_s": 4.0}}
MAC = {"connected": True, "proto": "1.9", "board": "", "fw": "mac-0.4.2",
       "caps": {"wake_words": ["push_to_talk"], "generated": ["brown", "fan", "pink", "surf"], "speaker": True,
                "aec": True, "display": True}}
SUNTON_P2 = {"via": "2", "caps": ["cache", "cardData", "doorbell", "layout", "lux", "photo", "touch", "voice"],
             "size": "800x480", "board": "sunton-4.3"}
SUNTON_10 = {"via": "1.0", "caps": ["cardData", "doorbell", "lux", "p2", "touch"], "size": "800x480",
             "board": "sunton-4.3"}
OLD_10 = {"via": "1.0", "caps": ["cardData", "doorbell", "touch"], "size": "800x480", "board": "sunton-4.3"}


def test_every_device_gets_every_capability_in_the_registry_order():
    caps = resolve(voice_role=True, display_role=False)
    assert list(caps) == [c.name for c in REGISTRY]
    assert all({"state", "value", "source", "why", "from", "label", "note"} <= set(e) for e in caps.values())


def test_a_satellite1_on_1_9_says_what_it_does():
    caps = resolve(voice_role=True, display_role=False, voice=SATELLITE1_19)
    s = states(caps)
    assert s["mic"] == s["speaker"] == s["aec"] == s["media"] == s["notices"] == s["sounds.generated"] == "yes"
    assert caps["media"]["value"]["formats"] == ["flac", "mp3"] and caps["media"]["source"] == "declared"
    assert caps["sounds.generated"]["value"] == ["brown", "pink"]
    assert s["display"] == s["timers.show"] == s["screen.photo"] == "no"
    assert caps["screen.photo"]["why"] == "hardware"
    assert caps["ota"]["value"] == "homespeak" and caps["ota"]["source"] == "inferred"


def test_older_firmware_lacks_the_features_its_protocol_has_no_messages_for():
    """A 1.3 Satellite1 never said media or notices: it can't (its firmware has no such messages), for now."""
    caps = resolve(voice_role=True, display_role=False, voice=SATELLITE1_13)
    assert caps["media"]["state"] == "no" and caps["media"]["why"] == "firmware"
    assert caps["notices"]["state"] == "no" and caps["notices"]["why"] == "firmware"
    assert states(caps)["speaker"] == "yes"


def test_a_voice_device_that_never_connected_comes_from_its_board_or_is_unknown():
    caps = resolve(voice_role=True, display_role=False)
    assert caps["media"]["state"] == "unknown" and caps["speaker"]["state"] == "unknown"
    caps = resolve(voice_role=True, display_role=False, voice={"connected": False, "board": "satellite1"})
    assert caps["speaker"]["state"] == "yes" and caps["speaker"]["source"] == "inferred"
    assert "Satellite1" in caps["speaker"]["from"]
    assert caps["media"]["state"] == "unknown"


def test_the_mac_app_shows_the_screen_in_a_window():
    caps = resolve(voice_role=True, display_role=False, voice=MAC)
    s = states(caps)
    assert s["display"] == s["timers.show"] == "yes" and caps["display"]["source"] == "declared"
    assert s["media"] == "no" and caps["media"]["why"] == "firmware"
    assert caps["ota"]["value"] == "app"
    assert s["sensor.light"] == s["screen.touch"] == s["screen.backlight"] == "no"
    assert s["screen.photo"] == "no"
    assert s["screen.size"] == "unknown"     # protocol 1.10 adds its window's size


def test_a_sunton_on_protocol_2_with_a_card():
    caps = resolve(voice_role=False, display_role=True, screen=SUNTON_P2)
    s = states(caps)
    assert caps["screen.size"]["value"] == {"w": 800, "h": 480} and caps["screen.size"]["source"] == "declared"
    assert s["screen.p2"] == s["screen.photo"] == s["screen.cache"] == s["screen.layout"] == s["sensor.light"] == "yes"
    assert s["screen.swipe"] == "unknown"            # no firmware says swipe yet: never hidden for that
    assert caps["screen.backlight"]["source"] == "inferred" and caps["screen.icons"]["value"] == "full"
    assert s["speaker"] == s["media"] == "no"


def test_a_sunton_heard_only_on_1_0_keeps_protocol_2_features_unknown():
    caps = resolve(voice_role=False, display_role=True, screen=SUNTON_10)
    s = states(caps)
    assert s["screen.p2"] == s["screen.touch"] == s["sensor.light"] == "yes"
    assert s["screen.photo"] == s["screen.layout"] == s["screen.cache"] == "unknown"


def test_firmware_without_protocol_2_can_t_do_its_features():
    caps = resolve(voice_role=False, display_role=True, screen=OLD_10)
    assert caps["screen.photo"]["state"] == "no" and caps["screen.photo"]["why"] == "firmware"
    assert caps["screen.p2"]["state"] == "no" and caps["screen.p2"]["why"] == "firmware"
    assert caps["sensor.light"]["state"] == "no" and caps["sensor.light"]["why"] == "hardware"


def test_a_screen_never_heard_from_comes_from_the_board_in_its_file():
    caps = resolve(voice_role=False, display_role=True, screen_board="crowpanel-7")
    assert caps["screen.icons"]["value"] == "subset"
    assert caps["screen.cache"]["state"] == "no" and caps["screen.cache"]["why"] == "hardware"   # no card slot
    assert caps["screen.photo"]["state"] == caps["sensor.light"]["state"] == "unknown"
    caps = resolve(voice_role=False, display_role=True, screen_board="waveshare-7b")
    assert caps["screen.size"]["value"] == {"w": 1024, "h": 600}


def test_what_the_screen_says_beats_the_board_table():
    sz = {**SUNTON_P2, "size": "1280x720", "board": "rpi"}       # a board the table doesn't know (the Pi app)
    caps = resolve(voice_role=False, display_role=True, screen=sz)
    assert caps["screen.size"]["value"] == {"w": 1280, "h": 720} and caps["screen.photo"]["state"] == "yes"
    assert caps["screen.icons"]["state"] == "unknown" and caps["ota"]["state"] == "unknown"


def test_a_bad_size_or_caps_shape_is_not_believed():
    caps = resolve(voice_role=False, display_role=True, screen={**SUNTON_P2, "size": "big"})
    assert caps["screen.size"]["value"] == {"w": 800, "h": 480} and caps["screen.size"]["source"] == "inferred"
    caps = resolve(voice_role=True, display_role=False,
                   voice={**SATELLITE1_19, "caps": {**SATELLITE1_19["caps"], "media": True}})
    assert caps["media"]["state"] == "no"


def test_off_only_turns_off():
    caps = resolve(voice_role=True, display_role=False, voice=SATELLITE1_19, off=["media", "screen.photo", "nope"])
    assert caps["media"]["state"] == "no" and caps["media"]["why"] == "off" and caps["media"]["source"] == "off"
    assert caps["screen.photo"]["why"] == "hardware"
    assert BY_NAME["media"].label == caps["media"]["label"]


def test_a_device_with_both_roles():
    voice = {**SATELLITE1_19, "board": "sunton-4.3", "fw": "abc", "caps": {"speaker": True, "display": False}}
    caps = resolve(voice_role=True, display_role=True, voice=voice, screen=SUNTON_P2)
    s = states(caps)
    assert s["voice"] == s["display"] == s["speaker"] == s["screen.photo"] == s["timers.show"] == "yes"


# ---------------------------------------------------------------- where the hellos come in
async def test_the_hub_keeps_the_hello_caps_without_the_sound_list(cfg, services, toolset):
    hub = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))
    sat = await hub.satellite_connected("voice-left", FakeLink(), "10.0.0.5")
    await hub.satellite_message(sat, {"t": "hello", "proto": {"major": 1, "minor": 9}, "fw": "t", "mute": False,
                                      "caps": {"sounds": [{"id": "ocean", "hash": "x"}], "speaker": True}})
    assert sat.caps == {"speaker": True}
    assert Server._caps_status(sat) == {"proto": "1.9", "caps": {"speaker": True}}
    assert Server._caps_status(None) == {}


async def test_the_screens_status_says_what_the_screen_reported(tmp_path):
    eng, _bus = engine(tmp_path, sample(protocol="2"))
    assert eng.status()["screens"][0]["reported"] == {}
    link = Link()
    eng.p2_attach("voice_dev", link.send)
    await eng.p2_message("voice_dev", p2.cbor([p2.HELLO, [2, 0], "0.9.0", "sunton-4.3", 800, 480,
                                               "cardData+touch+photo+layout", []]))
    st = eng.status()["screens"][0]
    assert st["reported"] == {"via": "2", "caps": ["cardData", "layout", "photo", "touch"], "size": "800x480",
                              "board": "sunton-4.3"}


async def test_a_1_0_screen_reports_its_startup_caps(tmp_path):
    eng, _bus = engine(tmp_path, sample(protocol="1.0"))
    await eng.on_result("voice_dev", "event,startup,55,eu,device=nightstand-screen,fw=1,screen=800x480,"
                                     "board=sunton-4.3,caps=cardData+touch+doorbell+lux+p2")
    st = eng.status()["screens"][0]
    assert st["reported"] == {"via": "1.0", "caps": ["cardData", "doorbell", "lux", "p2", "touch"],
                              "size": "800x480", "board": "sunton-4.3"}


def test_core_puts_caps_on_each_device():
    row = {"id": "aabbcc", "voice": {"enabled": True, "id": "voice-left"},
           "display": {"enabled": True, "screen_id": "screen-left", "board": "crowpanel-7"}}
    voice_st = {"devices": {"voice-left": {"connected": True, **SATELLITE1_19}}}
    screens_st = {"screens": [{"name": "screen-left", "online": True, "reported": SUNTON_P2}]}
    dev = Core._enrich_device(row, voice_st, screens_st)
    assert dev["voice"]["proto"] == "1.9" and dev["voice"]["caps"]["notices"] is True
    assert dev["caps"]["media"]["state"] == "yes" and dev["caps"]["screen.photo"]["state"] == "yes"
    # nothing heard: the screen's file board fills in, and an old voice engine without caps is not "no"
    dev = Core._enrich_device(row, {"devices": {"voice-left": {"connected": True}}}, None)
    assert dev["caps"]["screen.icons"]["value"] == "subset" and dev["caps"]["media"]["state"] == "unknown"


# ---------------------------------------------------------------- remembered, for a device that is offline
def _core(tmp_path):
    from homespeak.core.auth import Sessions
    from homespeak.core.firmware import FirmwareFeed
    from homespeak.core.secretstore import Secrets
    from homespeak.core.store import Store
    secrets = Secrets(tmp_path / "secrets.yaml", env={"ADMIN_PASSWORD": "pw"})
    return Core(Store(tmp_path / "config"), secrets, Sessions(tmp_path / "key", lambda: "pw"),
                firmware=FirmwareFeed(tmp_path / "data" / "firmware"))


def test_an_offline_device_keeps_what_it_last_said(tmp_path):
    core = _core(tmp_path)
    row = {"id": "aabbcc", "voice": {"enabled": True, "id": "voice-left"},
           "display": {"enabled": True, "screen_id": "screen-left", "board": "sunton-4.3"}}
    live = Core._enrich_device(row, {"devices": {"voice-left": {"connected": True, **SATELLITE1_19}}},
                               {"screens": [{"name": "screen-left", "online": True, "reported": SUNTON_P2}]})
    dev = core._with_caps(live)
    assert dev["caps"]["media"]["state"] == "yes" and dev["caps_seen_at"] is None
    saved = tmp_path / "data" / "devices" / "caps.json"
    assert saved.exists() and not (tmp_path / "config" / "caps.json").exists()      # runtime data, not config

    # Both offline, and core restarted: the same answer, from the file, with when it was said.
    offline = Core._enrich_device(row, {"devices": {"voice-left": {"connected": False}}}, None)
    dev = _core(tmp_path)._with_caps(offline)
    assert dev["caps"]["media"]["state"] == "yes" and dev["caps"]["screen.photo"]["state"] == "yes"
    assert dev["caps_seen_at"]

    # A later hello that says less (a rollback): the new answer wins, and is what's remembered.
    rolled = {**SATELLITE1_13}
    live = Core._enrich_device(row, {"devices": {"voice-left": rolled}}, None)
    dev = core._with_caps(live)
    assert dev["caps"]["media"]["state"] == "no" and dev["caps"]["media"]["why"] == "firmware"
    dev = core._with_caps(Core._enrich_device(row, {"devices": {}}, None))
    assert dev["caps"]["media"]["state"] == "no"


def test_a_device_never_heard_has_no_memory_and_a_bad_file_is_ignored(tmp_path):
    from homespeak.core.capabilities import Seen
    (tmp_path / "caps.json").write_text("{not json")
    seen = Seen(tmp_path)
    assert seen.seen == {}
    assert seen.note("x", None, None) == {}
    assert not (tmp_path / "caps.json").read_text().startswith("{\n")       # nothing new to write
    core = _core(tmp_path)
    row = {"id": "new", "voice": {"enabled": False}, "display": {"enabled": True, "screen_id": "s", "board": ""}}
    dev = core._with_caps(Core._enrich_device(row, None, None))
    assert dev["caps"]["screen.photo"]["state"] == "unknown" and dev["caps_seen_at"] is None


# ---------------------------------------------------------------- off: (phase 3)
def test_off_in_devices_yaml():
    import pytest

    from homespeak.voice.config import ConfigError, parse_off
    assert parse_off(None, "d") == ()
    assert parse_off("media", "d") == ("media",)
    assert parse_off(["media", " notices ", "media", "calendar"], "d") == ("media", "notices", "calendar")  # kept
    for bad in ({"media": True}, [1], [""], 3):
        with pytest.raises(ConfigError):
            parse_off(bad, "d")


async def test_music_and_ring_alerts_switched_off_on_a_linked_device(cfg, services, toolset):
    from homespeak.voice.media.backend import FakeMusicAssistant
    from homespeak.voice.media.controller import MediaController

    from test_media import SAT1, FakeMediaDevice
    dev = FakeMediaDevice()
    services.media = MediaController(dev, backend=FakeMusicAssistant(), sounds=services.sounds)
    dev.media = services.media
    hub = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))
    cfg.devices["voice-left"].off = ("media", "notices")
    sat = await hub.satellite_connected("voice-left", FakeLink(), "10.0.0.5")
    await hub.satellite_message(sat, {"t": "hello", "proto": {"major": 1, "minor": 9}, "fw": "t", "mute": False,
                                      "board": "satellite1", "caps": {"speaker": True, "notices": True,
                                                                      "media": SAT1}})
    assert not sat.notices and sat.notices_cap
    assert not services.media.has_media("voice-left")
    caps = services.device_caps("voice-left")
    assert caps["media"]["state"] == "no" and caps["media"]["why"] == "off"
    assert services.device_rooms()["voice-left"] == cfg.devices["voice-left"].room
    # switched back on (a config reload): the player comes back at once, from the hello it already sent
    cfg.devices["voice-left"].off = ()
    await hub.apply_off("voice-left")
    assert sat.notices and services.media.has_media("voice-left")
    assert services.device_caps("voice-left")["media"]["state"] == "yes"
    cfg.devices["voice-left"].off = ("media",)
    await hub.apply_off("voice-left")
    assert not services.media.has_media("voice-left")
    assert services.device_caps("nobody")["media"]["state"] == "no"        # a name it doesn't know can't play


# ---------------------------------------------------------------- protocol 1.11 and the new protocol 2 caps (phase 4)
def test_a_1_11_hello_says_its_window_updates_and_timers():
    """The Pi app with voice, or a later Mac app: its own screen's size and touch, how it updates, countdowns."""
    voice = {"connected": True, "proto": "1.11", "board": "rpi", "fw": "rpi-1",
             "caps": {"speaker": True, "display": True, "screen": {"w": 1280, "h": 800, "touch": True},
                      "ota": "app", "timers": True}}
    caps = resolve(voice_role=True, display_role=False, voice=voice)
    assert caps["screen.size"]["value"] == {"w": 1280, "h": 800} and caps["screen.size"]["source"] == "declared"
    assert caps["screen.touch"]["state"] == "yes" and caps["ota"]["value"] == "app"
    assert caps["timers.show"]["state"] == "yes" and caps["timers.show"]["source"] == "declared"
    caps = resolve(voice_role=True, display_role=False,
                   voice={**voice, "caps": {"speaker": True, "ota": "none", "timers": False}})
    assert caps["ota"]["state"] == "no" and caps["timers.show"]["state"] == "no"
    caps = resolve(voice_role=True, display_role=False, voice={**voice, "caps": {"display": True, "screen": "big"}})
    assert caps["screen.size"]["state"] == "unknown"           # a bad shape is not believed


def test_a_screen_that_says_swipe_backlight_and_ota():
    p2_new = {**SUNTON_P2, "caps": SUNTON_P2["caps"] + ["swipe", "backlight-pwm", "ota"]}
    caps = resolve(voice_role=False, display_role=True, screen=p2_new)
    assert caps["screen.swipe"]["state"] == "yes" and caps["screen.swipe"]["source"] == "declared"
    assert caps["screen.backlight"]["source"] == "declared" and caps["ota"]["source"] == "declared"
    # firmware from before these names: swipe unknown (never hidden for that), the rest from the board
    caps = resolve(voice_role=False, display_role=True, screen=SUNTON_P2)
    assert caps["screen.swipe"]["state"] == "unknown" and caps["ota"]["source"] == "inferred"


def test_a_screen_that_says_any_later_name_knows_them_all():
    """`swipe`, `backlight-pwm` and `ota` came in one build (#159): a hello with one of them and not another means no,
    so page groups hide on a screen whose build can't swipe."""
    no_swipe = {**SUNTON_P2, "caps": SUNTON_P2["caps"] + ["backlight-pwm", "ota"]}
    caps = resolve(voice_role=False, display_role=True, screen=no_swipe)
    assert caps["screen.swipe"]["state"] == "no" and caps["screen.swipe"]["why"] == "firmware"
    assert caps["screen.swipe"]["source"] == "declared"
    no_pwm = {**SUNTON_P2, "caps": SUNTON_P2["caps"] + ["swipe", "ota"]}
    caps = resolve(voice_role=False, display_role=True, screen=no_pwm)
    assert caps["screen.backlight"]["state"] == "no" and caps["screen.backlight"]["why"] == "hardware"
    assert caps["screen.swipe"]["state"] == "yes"
    # 1.0 never carries them: still unknown there, the board fills the backlight
    caps = resolve(voice_role=False, display_role=True, screen=SUNTON_10)
    assert caps["screen.swipe"]["state"] == "unknown" and caps["screen.backlight"]["state"] == "yes"


def test_the_crowpanel_backlight_only_turns_on_and_off():
    caps = resolve(voice_role=False, display_role=True, screen_board="crowpanel-7")
    assert caps["screen.backlight"]["state"] == "no" and caps["screen.backlight"]["why"] == "hardware"
    pwm = {"via": "2", "caps": ["touch", "layout", "backlight-pwm"], "size": "800x480", "board": "crowpanel-7"}
    assert resolve(voice_role=False, display_role=True, screen=pwm)["screen.backlight"]["state"] == "yes"   # a bench build


def test_odd_numbers_in_a_hello_are_not_believed_and_never_break_the_page():
    """JSON allows Infinity and floats; int(inf) raises. A size is whole numbers or nothing."""
    import json as _json
    for bad in (float("inf"), 1e400, 800.5, True, "800", None, -1, 10 ** 9):
        voice = {"connected": True, "proto": "1.11", "caps": {"display": True, "screen": {"w": bad, "h": 480}}}
        caps = resolve(voice_role=True, display_role=False, voice=voice)
        assert caps["screen.size"]["state"] == "unknown", bad
    hello = _json.loads('{"caps": {"display": true, "screen": {"w": Infinity, "h": 480}}}')
    voice = {"connected": True, "proto": "1.11", "caps": hello["caps"]}
    assert resolve(voice_role=True, display_role=False, voice=voice)["screen.size"]["state"] == "unknown"
    for size in ("1e400x480", "infx480", "99999999999x1", "-800x480"):
        caps = resolve(voice_role=False, display_role=True, screen={**SUNTON_P2, "size": size})
        assert caps["screen.size"]["source"] == "inferred", size
    # whatever a device sends, core gives the other devices their answers
    from homespeak.core import web as webmod
    row = {"id": "x", "voice": {"enabled": True, "id": "v"}, "display": {"enabled": False}}
    st = {"devices": {"v": {"connected": True, "proto": "1.11", "caps": {"generated": 5, "media": [], "ota": 3,
                                                                       "screen": [], "timers": "yes"}}}}
    assert Core._enrich_device(row, st, None)["caps"]["media"]["state"] == "no"
    real = webmod.resolve_caps
    try:
        webmod.resolve_caps = lambda **kw: 1 / 0
        assert Core._enrich_device(row, st, None)["caps"] == {}
    finally:
        webmod.resolve_caps = real


def test_the_raspberry_pi_screen_app_says_what_it_can_do():
    # Its protocol 2 hello (homespeak-hardware src/linux): the real size, its own board, and the caps names from its
    # first build; no backlight-pwm (the panel's own dial) and no lux (no light sensor).
    pi = {"via": "2", "caps": ["cardData", "touch", "doorbell", "photo", "cache", "layout", "swipe", "ota"],
          "size": "1024x600", "board": "rpi-hdmi-1024x600"}
    caps = resolve(voice_role=False, display_role=True, screen=pi)
    assert caps["screen.size"]["value"] == {"w": 1024, "h": 600} and caps["screen.size"]["source"] == "declared"
    assert caps["screen.swipe"]["state"] == "yes" and caps["ota"]["state"] == "yes"
    assert caps["screen.photo"]["state"] == "yes" and caps["screen.cache"]["state"] == "yes"
    assert caps["screen.backlight"]["state"] == "no" and caps["screen.backlight"]["why"] == "hardware"
    assert caps["sensor.light"]["state"] == "no"
    # Before it ever connects, its board in the screen file says the same.
    caps = resolve(voice_role=False, display_role=True, screen_board="rpi-hdmi-1024x600")
    assert caps["screen.size"]["value"] == {"w": 1024, "h": 600} and caps["screen.icons"]["value"] == "full"
