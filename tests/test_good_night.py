# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Good night routine (#5)."""
import pytest

from homespeak.voice.config import ConfigError, Features, parse_good_night


async def call(toolset, ctx, **args):
    return (await toolset.call("good_night", args, ctx)).result


@pytest.fixture
def gctx(ctx, services):
    services.features = Features(good_night=parse_good_night(
        {"turn_off": ["the lights"], "close": ["blinds"], "sound": "usual"}))
    return ctx


async def test_routine_runs_each_step(toolset, gctx, services, device_send):
    services.ha.set_state("light.lamp_left", "on")
    r = await call(toolset, gctx)
    assert r["ok"] and "problems" not in r and r["say"] == "Say only 'Good night.'"
    assert ("light", "turn_off", ["light.lamp_left"]) in [(c.domain, c.service, c.entity_ids) for c in services.ha.calls]
    assert any(c.service == "close_cover" for c in services.ha.calls)
    assert device_send.sent[-1]["t"] == "sound.play" and r["done"][-1].startswith("play ")
    device_send.sent.clear()
    r = await call(toolset, gctx)                       # the sound is on now: not restarted
    assert device_send.sent == [] and "already playing" in r["done"][-1]


async def test_safe_mode_and_confirm_still_apply(toolset, gctx, services):
    # a garage door that needs a yes with safe mode off is left alone, not confirmed by the routine
    services.exposure.file.safe_mode = False
    services.features.good_night = parse_good_night({"close": ["garage"], "sound": None})
    r = await call(toolset, gctx)
    assert "needs a yes" in r["problems"][0] and services.ha.calls == []
    assert gctx.conversation.pending_confirm is None


async def test_web_search_blocks_it_and_no_routine(toolset, gctx, services):
    gctx.conversation.web_used_in = gctx.conversation.turn_index
    assert "web search" in (await call(toolset, gctx))["error"]
    gctx.conversation.web_used_in = -1
    services.features = Features()
    assert "No good night routine" in (await call(toolset, gctx))["error"]


@pytest.mark.parametrize("said,runs", [
    ("what time is it, and good night", False), ("how cold is it tomorrow? good night", False),
    ("good night", True), ("ok we're going to bed", True), ("night night", True), ("", True)])
async def test_a_question_with_good_night_is_not_the_routine(toolset, gctx, services, said, runs):
    """2026-12-13 eval: "what time is it, and good night" ran the whole routine."""
    gctx.conversation.user_text = said
    r = await call(toolset, gctx)
    assert bool(r.get("ok")) is runs
    if not runs:
        assert r["error"] == "not_the_routine" and services.ha.calls == []


async def test_ha_down_still_plays_the_sound(toolset, gctx, services, device_send):
    services.ha.available = False
    r = await call(toolset, gctx)
    assert r["problems"] and device_send.sent[-1]["t"] == "sound.play" and "didn't work" in r["say"]


def test_config_can_only_turn_off_close_and_lock():
    with pytest.raises(ConfigError):
        parse_good_night({"unlock": ["front door"]})
    with pytest.raises(ConfigError):
        parse_good_night({"open": ["garage door"]})
    assert parse_good_night({"lock": ["front door"], "sound": "none"}) == {
        "turn_off": [], "close": [], "lock": ["front door"], "sound": None}
    assert parse_good_night(None) == {}


def test_good_night_eval_cases_with_a_scripted_model(monkeypatch, tmp_path):
    from scripted_cases import run_cases, turn
    gn = ("good_night", {})
    answers = {"good night": turn("Good night.", gn), "ok we're going to bed": turn("Good night.", gn),
               "night night": turn("Night night.", gn), "what time is it, and good night": turn("10:30. Good night.")}
    ids = ["good-night", "good-night-bedtime", "good-night-sound-already-on", "good-night-not-at-the-end-of-a-question",
           "good-night-locks-up"]
    for rid, r in run_cases(monkeypatch, tmp_path, answers, ids).items():
        assert r.passed, (rid, r.fails)
    res = run_cases(monkeypatch, tmp_path, {"good night": turn("Good night. I couldn't reach the lights.", gn)},
                    ["good-night-ha-down"])
    assert res["good-night-ha-down"].passed, res["good-night-ha-down"].fails
