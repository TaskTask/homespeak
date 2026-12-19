# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Sleep timer for sleep sounds (#6): set, change and clear it on the sound that is playing."""
from homespeak.voice.devices.context import describe_now


async def call(toolset, ctx, name, **args):
    return (await toolset.call(name, args, ctx)).result


async def test_play_with_minutes_says_when_it_ends(toolset, ctx, services, device_send, clock):
    r = await call(toolset, ctx, "play_sound", sound="ocean", minutes=60)
    assert r["ok"] and r["minutes"] == 60 and r["fades_out_at"]
    assert device_send.sent[-1] == {"t": "sound.play", "sound": "ocean", "minutes": 60.0}
    assert "error" in await call(toolset, ctx, "play_sound", sound="ocean", minutes=24 * 60)


async def test_sleep_timer_on_the_playing_sound(toolset, ctx, services, device_send, clock):
    await call(toolset, ctx, "play_sound", sound="ocean", volume=4)
    device_send.sent.clear()
    r = await call(toolset, ctx, "set_sleep_timer", minutes=30)
    assert r["ok"] and r["sound"] == "Ocean" and r["minutes"] == 30
    # the same sound again with minutes: the device keeps playing (no restart, volume kept) and sets the timer
    assert device_send.sent == [{"t": "sound.play", "sound": "ocean", "minutes": 30.0}]
    assert services.sounds.dev("voice-left").ends_at == clock.t + 1800
    assert "fades out at" in describe_now(services, "voice-left", "bedroom")
    r = await call(toolset, ctx, "set_sleep_timer", hours=1.5)
    assert r["minutes"] == 90 and device_send.sent[-1]["minutes"] == 90.0
    r = await call(toolset, ctx, "set_sleep_timer", off=True)
    assert r["all_night"] and device_send.sent[-1] == {"t": "sound.play", "sound": "ocean"}
    assert services.sounds.dev("voice-left").ends_at is None
    assert "fades out" not in describe_now(services, "voice-left", "bedroom")


async def test_sleep_timer_needs_a_sound_playing(toolset, ctx, device_send):
    r = await call(toolset, ctx, "set_sleep_timer", minutes=30)
    assert "No sleep sound is playing" in r["error"] and device_send.sent == []
    assert "error" in await call(toolset, ctx, "set_sleep_timer")


async def test_sleep_timer_after_web_search_is_refused(toolset, ctx, device_send):
    await call(toolset, ctx, "play_sound", sound="ocean")
    ctx.conversation.web_used_in = ctx.conversation.turn_index
    assert "web search" in (await call(toolset, ctx, "set_sleep_timer", minutes=30))["error"]


def test_sleep_timer_eval_cases_with_a_scripted_model(monkeypatch, tmp_path):
    from scripted_cases import run_cases, turn
    answers = {
        "stop the rain in 30 minutes": turn("Rain off at 11.", ("set_sleep_timer", {"minutes": 30})),
        "turn it off in an hour": turn("Off at 11:30.", ("set_sleep_timer", {"minutes": 60})),
        "keep it on all night": turn("All night.", ("set_sleep_timer", {"off": True})),
        "stop the sound in 20 minutes": turn("No sleep sound is playing."),
        "play rain for 45 minutes": turn("Rain for 45 minutes.", ("play_sound", {"sound": "rain", "minutes": 45})),
        "play the ocean for an hour": turn("Ocean for an hour.", ("play_sound", {"sound": "ocean", "minutes": 60})),
        "actually make it half an hour": turn("Half an hour.", ("set_sleep_timer", {"minutes": 30})),
        "when does the sound stop": turn("At 11:30 PM."),
    }
    ids = ["sleep-timer-stop-rain-in-30", "sleep-timer-off-in-an-hour", "sleep-timer-all-night",
           "sleep-timer-nothing-playing", "sleep-timer-rain-45", "sleep-timer-change", "sleep-timer-when"]
    for rid, r in run_cases(monkeypatch, tmp_path, answers, ids).items():
        assert r.passed, (rid, r.fails)
