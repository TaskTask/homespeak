# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A greeting on the screen when the room comes alive (#20): a step up in lux or a tap that wakes the screen gives
"Good morning/afternoon/evening" as a banner to that screen, at most once per part of the day, never at night."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
import yaml

from test_screens import sample, write_screen
from test_screens_p2 import linked

from homespeak.events import parse_event
from homespeak.screens import p2
from homespeak.screens.greeting import GREETING_S, Greeter, part_of_day
from homespeak.screens.model import ScreenError, validate


def at(h, m=0, day=14):
    return datetime(2026, 12, day, h, m, tzinfo=timezone.utc)


def test_parts_of_the_day_and_none_at_night():
    assert [part_of_day(at(h)) for h in (4, 5, 11, 12, 16, 17, 21, 22, 23)] == \
        [None, "morning", "morning", "afternoon", "afternoon", "evening", "evening", None, None]


def test_a_step_up_in_lux_is_the_room_lighting_up():
    g = Greeter()
    assert g.lux("s", 2.0, 0) is False                 # the first reading is where the room is
    assert g.lux("s", 4.0, 10) is False                # dusk wobble: too small
    assert g.lux("s", 140.0, 20) is True               # a lamp comes on
    assert g.lux("s", 150.0, 30) is False              # the new level is the baseline now
    assert g.lux("s", 30.0, 40) is False               # lights off: a step down is nothing
    assert g.lux("s", 200.0, 50) is True               # and on again
    # a slow rise (daylight) over more than the window is no step
    g2 = Greeter()
    for i, v in enumerate([10, 15, 22, 30, 40, 52]):
        assert g2.lux("d", float(v), i * 120.0) is False
    # a dark room: 0 to 2 lx is noise, not a lamp
    g3 = Greeter()
    g3.lux("n", 0.0, 0)
    assert g3.lux("n", 2.0, 5) is False and g3.lux("n", 40.0, 10) is True


def test_once_per_part_of_the_day_and_never_at_night():
    g = Greeter()

    def greet(name, when):
        words = g.due(name, when)
        if words:
            g.given(name, when)
        return words
    assert g.due("s", at(7)) == "Good morning" and g.due("s", at(7)) == "Good morning"   # not given yet: still due
    assert greet("s", at(7)) == "Good morning"
    assert greet("s", at(9)) is None                   # already this morning
    assert greet("other", at(9)) == "Good morning"     # each screen its own
    assert greet("s", at(13)) == "Good afternoon"
    assert greet("s", at(18)) == "Good evening"
    assert greet("s", at(23)) is None and greet("s", at(3, day=15)) is None
    assert greet("s", at(6, day=15)) == "Good morning"     # the next day


def test_a_screen_that_reports_seldom_is_compared_with_its_last_reading():
    g = Greeter()
    g.lux("s", 2.0, 0)
    assert g.lux("s", 120.0, 1000) is True             # 16 minutes later, still a step from where it was
    g.forget("s")
    assert g.lux("s", 500.0, 1010) is False            # a new link: the first reading is the baseline


def test_the_screen_file_can_turn_it_off():
    assert "greeting" not in validate("voice_dev", sample())                  # on by default, not written
    assert validate("voice_dev", {**sample(), "greeting": False})["greeting"] is False
    with pytest.raises(ScreenError, match="greeting is true or false"):
        validate("voice_dev", {**sample(), "greeting": "no"})


async def _greeting_engine(tmp_path, doc=None, now=None):
    eng, bus, link = await linked(tmp_path, doc=doc)
    if now is not None:
        eng._now = lambda: now
    posted = []

    async def post(ev, reach=None):
        posted.append((ev, reach))
        if getattr(eng, "skip_greetings", False):
            return {"ok": True, "id": None, "delivered": [], "skipped": {"quiet hours": ev["to"]["screens"]}}
        return {"ok": True, "id": "e1", "delivered": ev["to"]["screens"], "skipped": {}}
    eng.post_event = post
    return eng, link, posted


async def _settle(eng):
    for _ in range(5):
        await asyncio.sleep(0)
    if eng._greet_tasks:
        await asyncio.gather(*eng._greet_tasks)


async def test_the_lights_coming_on_greet_that_screen_once(tmp_path):
    eng, link, posted = await _greeting_engine(tmp_path, now=at(7, 30))
    for v in (300, 280, 9000):                                      # 3 lx, then a lamp: 90 lx
        await eng.p2_message("voice_dev", p2.cbor([p2.SENSOR, p2.SENSOR_LUX, v]))
    await _settle(eng)
    assert len(posted) == 1
    body, reach = posted[0]
    assert reach == "banner_now"
    ev = parse_event(body, "", at(7, 30).timestamp())            # what the voice engine takes
    assert ev.show == "banner" and ev.title == "Good morning" and ev.to == ["voice_dev"] and ev.severity == "info"
    assert ev.show_s == GREETING_S and ev.dedupe == "greeting-voice_dev"
    # off and on again the same morning: no second greeting
    for v in (200, 9000):
        await eng.p2_message("voice_dev", p2.cbor([p2.SENSOR, p2.SENSOR_LUX, v]))
    await _settle(eng)
    assert len(posted) == 1


async def test_a_tap_that_wakes_the_screen_greets_it(tmp_path):
    doc = {**sample(protocol="2"), "screensaver": {"enabled": True}}
    eng, link, posted = await _greeting_engine(tmp_path, doc=doc, now=at(18))
    await eng.show("voice_dev", "screensaver")
    await eng._press("voice_dev", "", "bExit", "")
    await _settle(eng)
    assert [p[0]["title"] for p in posted] == ["Good evening"]
    assert eng.live["voice_dev"]["page"] == "home"            # the tap still wakes it as before


async def test_no_greeting_at_night_on_a_quiet_screen_or_when_turned_off(tmp_path):
    # 23:30: night for every screen
    eng, link, posted = await _greeting_engine(tmp_path, now=at(23, 30))
    assert await eng.greet("voice_dev", "tap") is None and posted == []
    # a quiet nightstand in the house's night (voice.yaml night:), even at 06:00, which is morning
    (tmp_path / "voice").mkdir(exist_ok=True)
    (tmp_path / "voice" / "voice.yaml").write_text("night: { start: '22:30', end: '06:30' }\n")
    (tmp_path / "devices.yaml").write_text(yaml.safe_dump({"devices": {
        "voice-left": {"capabilities": ["voice"], "screen": "voice_dev", "quiet": "always"}}}))
    eng._now = lambda: at(6, 0)
    assert await eng.greet("voice_dev", "light") is None and posted == []
    eng._now = lambda: at(6, 45)
    assert await eng.greet("voice_dev", "light") == "Good morning" and len(posted) == 1
    # greeting: false in the screen file
    write_screen(tmp_path, {**sample(protocol="2"), "greeting": False})
    eng.load()
    eng._now = lambda: at(13)
    assert await eng.greet("voice_dev", "tap") is None and len(posted) == 1


async def test_a_greeting_the_screen_didnt_get_doesnt_count(tmp_path, caplog):
    """In its alert quiet hours (the bedroom's 20:00 to 07:00) or offline, the voice engine skips it: the next
    trigger in that part of the day tries again."""
    caplog.set_level("INFO", logger="homespeak.screens")
    eng, link, posted = await _greeting_engine(tmp_path, now=at(6, 45))
    eng.skip_greetings = True
    assert await eng.greet("voice_dev", "light") is None and len(posted) == 1
    assert "not shown (quiet hours)" in caplog.text
    eng.skip_greetings = False
    eng._now = lambda: at(7, 30)
    assert await eng.greet("voice_dev", "tap") == "Good morning" and len(posted) == 2
    assert await eng.greet("voice_dev", "tap") is None and len(posted) == 2          # now it's given


async def test_the_voice_engine_down_is_only_logged(tmp_path, caplog):
    eng, link, posted = await _greeting_engine(tmp_path, now=at(9))

    async def down(ev, reach=None):
        raise OSError("connection refused")
    eng.post_event = down
    assert await eng.greet("voice_dev", "tap") is None
    assert "greeting for voice_dev failed" in caplog.text

    async def none(ev, reach=None):
        return None                                   # what the service's _post_event says when it's down
    eng.post_event = none
    assert await eng.greet("voice_dev", "tap") is None and eng.greeter.due("voice_dev", at(9)) == "Good morning"


async def test_the_parts_of_the_day_are_the_houses_time_not_the_screens(tmp_path):
    """A screen left on UTC in a Pacific house: 15:00 UTC is 7:00 in the house, a morning."""
    (tmp_path / "voice").mkdir(exist_ok=True)
    (tmp_path / "voice" / "voice.yaml").write_text("timezone: America/Los_Angeles\n")
    eng, link, posted = await _greeting_engine(tmp_path, now=at(15))
    assert await eng.greet("voice_dev", "tap") == "Good morning"
    eng._now = lambda: at(6)                              # 22:00 the evening before in the house: night
    eng.greeter._greeted.clear()
    assert await eng.greet("voice_dev", "tap") is None
