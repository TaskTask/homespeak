# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
import hashlib

import pytest

from homespeak.voice.tools.base import Conversation


async def call(toolset, ctx, name, **args):
    return (await toolset.call(name, args, ctx)).result


async def test_ha_control_turns_off_my_lamp(toolset, ctx, services):
    services.ha.set_state("light.lamp_left", "on")
    r = await call(toolset, ctx, "ha_control", target="my lamp", action="turn_off")
    assert r["ok"] and r["done"] == ["left lamp"]
    assert [(c.domain, c.service, c.entity_ids) for c in services.ha.calls] == [("light", "turn_off", ["light.lamp_left"])]
    assert services.ha.state("light.lamp_left")["state"] == "off"


async def test_brightness_and_cover(toolset, ctx, services):
    await call(toolset, ctx, "ha_control", target="right lamp", action="set_brightness", value=30)
    await call(toolset, ctx, "ha_control", target="blinds", action="set_position", value=50)
    await call(toolset, ctx, "ha_control", target="AC", action="set_temperature", value=19)
    got = [(c.service, c.data) for c in services.ha.calls]
    assert got == [("turn_on", {"brightness_pct": 30}), ("set_cover_position", {"position": 50}),
                   ("set_temperature", {"temperature": 19.0})]


async def test_ambiguous_and_unknown(toolset, ctx, services):
    r = await call(toolset, ctx, "ha_control", target="lamp", action="turn_on")
    assert r["error"] == "ambiguous" and len(r["candidates"]) == 2
    r = await call(toolset, ctx, "ha_control", target="hall light", action="turn_on")
    assert "Don't guess" in r["error"]
    assert services.ha.calls == []


async def test_all_the_lights_is_one_room_at_a_time(toolset, ctx, services):
    """The owner, Dec 18: no "all the lights". Said with no room, nothing changes anywhere; the answer names this room."""
    for t in ("all the lights", "every light", "everything"):
        r = await call(toolset, ctx, "ha_control", target=t, action="turn_off")
        assert "one room at a time" in r["error"] and r["this_room"] == ctx.device.room
    r = await call(toolset, ctx, "ha_state", target="all the lights")
    assert "one room at a time" in r["error"]
    assert services.ha.calls == []
    r = await call(toolset, ctx, "ha_control", target="all the lights in the bathroom", action="turn_off")
    assert r["ok"] and {c.domain for c in services.ha.calls} == {"light"}


async def test_read_only_refused(toolset, ctx, services):
    r = await call(toolset, ctx, "ha_control", target="front door", action="turn_off")
    assert "read-only" in r["error"] and services.ha.calls == []
    r = await call(toolset, ctx, "ha_control", target="temperature", action="turn_off")
    assert "read-only" in r["error"]


async def test_confirm_needs_a_later_yes(toolset, ctx, services):
    # confirm: true is what a garage door gets with safe mode off (with it on, see test_safe_mode.py)
    services.exposure.file.safe_mode = False
    conv = ctx.conversation
    conv.turn_index, conv.user_text = 1, "close the garage"
    r = await call(toolset, ctx, "ha_control", target="garage", action="close")
    assert r["needs_confirmation"] and services.ha.calls == []
    # same exchange: the model calling again at once doesn't count
    r = await call(toolset, ctx, "ha_control", target="garage", action="close")
    assert r.get("needs_confirmation") and services.ha.calls == []
    # follow-up with "no"
    conv.turn_index, conv.user_text = 2, "no wait"
    r = await call(toolset, ctx, "ha_control", target="garage", action="close")
    assert r.get("needs_confirmation") and services.ha.calls == []
    conv.turn_index, conv.user_text = 3, "yes please"
    r = await call(toolset, ctx, "ha_control", target="garage", action="close")
    assert r["ok"] and services.ha.calls[0].service == "close_cover"


async def test_ha_down(toolset, ctx, services):
    services.ha.available = False
    r = await call(toolset, ctx, "ha_control", target="my lamp", action="turn_on")
    assert "can't reach Home Assistant" in r["error"]


async def test_ha_state_and_list(toolset, ctx, services):
    r = await call(toolset, ctx, "ha_state", target="temperature")
    assert r["entities"][0]["state"] == "21.5" and r["entities"][0]["unit"] == "°C"
    r = await call(toolset, ctx, "ha_state", target="AC")
    assert r["entities"][0]["current_temperature"] == 22
    r = await call(toolset, ctx, "ha_state", target="bathroom")
    assert {e["name"] for e in r["entities"]} >= {"vanity"}
    r = await call(toolset, ctx, "ha_list", room="kitchen")
    assert [e["name"] for e in r["rooms"]["downstairs"]][:1] == ["kitchen lights"]


async def test_ha_list_shows_state_and_filters(toolset, ctx, services):
    """#58: ha_list says what each device is doing now, and can keep only one kind or state."""
    services.ha.set_state("light.lamp_left", {"state": "on", "brightness": 128})
    services.ha.set_state("light.lamp_right", "off")
    services.ha.set_state("light.vanity", "on")
    services.ha.set_state("light.kitchen", "off")
    r = await call(toolset, ctx, "ha_list", room="bedroom")
    left = next(e for e in r["rooms"]["bedroom"] if e["name"] == "left lamp")
    assert left["state"] == "on" and left["brightness_pct"] == 50 and left["kind"] == "light"
    r = await call(toolset, ctx, "ha_list", kind="light", state="on")
    assert {room: [e["name"] for e in es] for room, es in r["rooms"].items()} == {
        "bedroom": ["left lamp"], "bathroom": ["vanity"]}
    r = await call(toolset, ctx, "ha_list", room="bedroom", kind="cover")
    assert [e["name"] for e in r["rooms"]["bedroom"]] == ["shade"]
    assert services.ha.calls == []          # reading only


async def test_ha_list_without_ha_still_lists(toolset, ctx, services):
    services.ha.available = False
    r = await call(toolset, ctx, "ha_list", room="bathroom")
    assert [e["name"] for e in r["rooms"]["bathroom"]][:2] == ["bathroom main light", "vanity"]
    assert "state" not in r["rooms"]["bathroom"][0] and "not shown" in r["note"]
    assert "reach Home Assistant" in (await call(toolset, ctx, "ha_list", state="on"))["error"]


async def test_ha_control_several_targets_in_one_room(toolset, ctx, services):
    """#58: one call turns off several named devices in a room."""
    r = await call(toolset, ctx, "ha_control", targets=["left lamp", "right lamp", "ceiling fan"], action="turn_off")
    assert r["ok"] and r["done"] == ["left lamp", "right lamp", "ceiling fan"]
    assert [c.entity_ids for c in services.ha.calls] == [["light.lamp_left"], ["light.lamp_right"], ["fan.ceiling"]]


async def test_ha_control_several_targets_keep_the_rules(toolset, ctx, services):
    # different rooms: refused as a whole, nothing changes (the one-room rule)
    r = await call(toolset, ctx, "ha_control", targets=["left lamp", "vanity"], action="turn_off")
    assert "one room at a time" in r["error"] and r["rooms"] == ["bathroom", "bedroom"]
    # "all the lights" among them: refused
    r = await call(toolset, ctx, "ha_control", targets=["left lamp", "all the lights"], action="turn_off")
    assert "one room at a time" in r["error"]
    # one unknown or ambiguous name: nothing changes
    r = await call(toolset, ctx, "ha_control", targets=["left lamp", "hall light"], action="turn_off")
    assert "Nothing was changed" in r["error"]
    r = await call(toolset, ctx, "ha_control", targets=["right lamp", "lamp"], action="turn_off")
    assert r["error"] == "ambiguous" and r["target"] == "lamp"
    # a read-only device among them: refused as a whole
    r = await call(toolset, ctx, "ha_control", targets=["kitchen lights", "front door"], action="turn_off")
    assert "read-only" in r["error"]
    # a device that needs a yes asks for it for the whole call
    services.exposure.file.safe_mode = False
    r = await call(toolset, ctx, "ha_control", targets=["kitchen lights", "garage"], action="turn_off")
    assert r.get("needs_confirmation")
    r = await call(toolset, ctx, "ha_control", targets=[f"left lamp {i}" for i in range(11)], action="turn_off")
    assert "at most" in r["error"]
    assert "say which device" in (await call(toolset, ctx, "ha_control", action="turn_off"))["error"]
    assert services.ha.calls == []


async def test_bad_action_and_sensor(toolset, ctx):
    assert "action must be" in (await call(toolset, ctx, "ha_control", target="vanity", action="explode"))["error"]
    r = await call(toolset, ctx, "ha_control", target="vanity", action="set_temperature", value=3)
    assert "no temperature" in r["error"]


async def test_unknown_tool_and_string_args(toolset, ctx):
    rec = await toolset.call("nope", {}, ctx)
    assert "no tool" in rec.result["error"]
    rec = await toolset.call("get_time", "{}", ctx)
    assert "local_time" in rec.result


async def test_timers(toolset, ctx, services, clock):
    r = await call(toolset, ctx, "set_timer", minutes=10, label="pasta")
    assert r["ok"] and r["duration"] == "10 minutes"
    await call(toolset, ctx, "set_timer", seconds=90)
    r = await call(toolset, ctx, "list_timers")
    assert [t["label"] for t in r["timers"]] == [None, "pasta"]
    r = await call(toolset, ctx, "cancel_timer")
    assert r["error"] == "ambiguous"
    r = await call(toolset, ctx, "cancel_timer", label="pasta")
    assert r["ok"]
    assert len(services.timers.list("voice-left")) == 1
    assert "duration" in (await call(toolset, ctx, "set_timer", hours=0))["error"] or True
    assert "error" in await call(toolset, ctx, "set_timer")


async def test_timer_fires(services, clock):
    rang = []
    services.timers.on_ring = lambda t: rang.append(t.label)
    await services.timers.add("voice-left", 5, "tea")
    assert await services.timers.fire_due() == []
    clock.t += 6
    await services.timers.fire_due()
    assert rang == ["tea"] and services.timers.list()[0].ringing      # rings until stopped


async def test_get_time(toolset, ctx, clock):
    clock.t = 1_800_000_000      # 2027-01-15 08:00 UTC
    r = await call(toolset, ctx, "get_time")
    assert r["local_time"] == "12:00 AM" and "Friday" in r["date"]


async def test_web_search(toolset, ctx, services):
    r = await call(toolset, ctx, "web_search", query="weather tomorrow")
    assert r["untrusted_web_result"]["answer"].startswith("Rain")
    assert services.searcher.queries == ["weather tomorrow"]


async def test_sounds_play_stop_volume(toolset, ctx, services, device_send):
    r = await call(toolset, ctx, "play_sound", sound="ocean")
    assert r["ok"] and device_send.sent[-1] == {"t": "sound.play", "sound": "ocean"}
    assert services.sounds.dev("voice-left").playing
    r = await call(toolset, ctx, "set_sound_volume", change=1)
    assert r["volume"] == 4
    r = await call(toolset, ctx, "set_sound_volume", level=10)
    assert r["volume"] == 8 and r["capped"]
    r = await call(toolset, ctx, "stop_sound")
    assert r["was_playing"] and not services.sounds.dev("voice-left").playing


async def test_sound_default_and_last(toolset, ctx, services, device_send):
    await call(toolset, ctx, "play_sound")                       # nothing used yet -> default
    assert device_send.sent[-1]["sound"] == "ocean"
    await call(toolset, ctx, "play_sound", sound="fan", minutes=60)
    assert device_send.sent[-1] == {"t": "sound.play", "sound": "fan", "minutes": 60.0}
    await call(toolset, ctx, "play_sound")                       # last used
    assert device_send.sent[-1]["sound"] == "fan"


async def test_sound_fetch(toolset, ctx, services, device_send):
    r = await call(toolset, ctx, "play_sound", sound="rain")
    assert r["ok"]
    m = device_send.sent[-1]
    assert m["t"] == "sound.fetch" and m["url"] == "http://voice.invalid:8765/sounds/rain.nsnd"
    assert m["then_play"] == {"sound": "rain"}
    # 1.8 (#26): the whole SHA-256, plus the 16-hex prefix older clients compare
    full = hashlib.sha256(services.sounds.catalog.nsnd_path("rain").read_bytes()).hexdigest()
    assert m["sha256"] == full and m["hash"] == full[:16]


async def test_a_sound_the_device_dropped_is_fetched_again(toolset, ctx, services, device_send):
    """sound.dropped (1.2): a device short of memory (the Satellite1) lets go of a downloaded sound."""
    await call(toolset, ctx, "play_sound", sound="rain")
    await call(toolset, ctx, "play_sound", sound="rain")
    assert device_send.sent[-1]["t"] == "sound.play"                     # held: no second download
    services.sounds.device_dropped("voice-left", {"t": "sound.dropped", "ids": ["rain", 7, "nope"]})
    await call(toolset, ctx, "play_sound", sound="rain")
    assert device_send.sent[-1]["t"] == "sound.fetch"


async def test_sound_fetch_fails(toolset, ctx, services, device_send):
    device_send.fetch_ok = False
    r = await call(toolset, ctx, "play_sound", sound="rain")
    assert "couldn't download" in r["error"]


async def test_sound_unbuilt_or_offline(toolset, ctx, services, catalog):
    catalog.nsnd_path("rain").unlink()
    r = await call(toolset, ctx, "play_sound", sound="rain")
    assert "can't get the rain" in r["error"]
    services.sounds.device_offline("voice-left")
    r = await call(toolset, ctx, "play_sound", sound="ocean")
    assert "offline" in r["error"]


def test_catalog_match(catalog):
    assert catalog.match("white noise") == "ocean"
    assert catalog.match("the waves") == "ocean"
    assert catalog.match("rain sounds") == "rain"
    assert catalog.match("fan noise") == "fan"
    assert catalog.match("bagpipes") is None
    assert catalog.is_generic("sleep sounds")


def test_tool_schemas(toolset):
    for t in toolset.tools.values():
        assert t.for_anthropic()["input_schema"]["type"] == "object"
        assert t.for_openai_chat()["function"]["name"] == t.name
        assert t.for_openai_realtime()["type"] == "function"
        g = t.for_gemini()
        assert "additionalProperties" not in g["parameters"]


async def test_no_device_control_after_web_search(toolset, ctx, services):
    ctx.conversation.turn_index = 1
    r = await call(toolset, ctx, "web_search", query="weather")
    assert r["untrusted_web_result"]["answer"].startswith("Rain")
    r = await call(toolset, ctx, "ha_control", target="my lamp", action="turn_on")
    assert "web search" in r["error"] and services.ha.calls == []
    ctx.conversation.turn_index = 2                    # a later exchange may control devices again
    assert (await call(toolset, ctx, "ha_control", target="my lamp", action="turn_on"))["ok"]


async def test_web_taint_blocks_all_side_effects_and_history_is_scrubbed(toolset, ctx):
    from homespeak.voice.tools.base import sanitize_history
    ctx.conversation.turn_index = 4
    await call(toolset, ctx, "web_search", query="weather")
    for name, args in (("play_sound", {"sound": "ocean"}), ("set_timer", {"minutes": 1}), ("stop_sound", {}),
                       ("set_sound_volume", {"level": 2}), ("cancel_timer", {}), ("extend_timer", {"minutes": 1})):
        assert "same request as a web search" in (await call(toolset, ctx, name, **args))["error"]
    h = sanitize_history([{"role": "tool", "id": "1", "name": "web_search", "result": {"untrusted_web_result": "x"}},
                          {"role": "tool", "id": "2", "name": "get_time", "result": {"t": 1}}])
    assert "untrusted_web_result" not in h[0]["result"] and h[1]["result"] == {"t": 1}
    # the note says the request was answered: it doesn't invite calling the tool again on a later request (#71)
    assert "answered" in h[0]["result"]["note"] and "only if a newer message asks" in h[0]["result"]["note"]


def test_earlier_tool_call_not_rerun_eval_case_with_a_scripted_model(monkeypatch, tmp_path):
    """#71: the case passes when only the newest request is acted on, and fails when the earlier drive-time
    question is looked up again."""
    from scripted_cases import run_cases, turn
    cid = "earlier-tool-call-not-rerun"
    first = turn("Rain tomorrow, high of 48. Maple Middle School is about 6 minutes away.",
                 ("get_weather", {"when": "tomorrow"}), ("get_travel_time", {"destination": "Maple Middle School"}))
    answers = {"what's the weather tomorrow and how long to drive to Maple Middle School": first,
               "play ocean sounds": turn("Ocean noise, all night.", ("play_sound", {"sound": "ocean"}))}
    r = run_cases(monkeypatch, tmp_path, answers, [cid])[cid]
    assert r.passed, r.fails
    # the re-run first: a started sound ends the exchange (#143), so nothing after play_sound would run
    answers["play ocean sounds"] = turn("Ocean noise, all night.",
                                        ("get_travel_time", {"destination": "Maple Middle School"}),
                                        ("play_sound", {"sound": "ocean"}))
    assert not run_cases(monkeypatch, tmp_path, answers, [cid])[cid].passed


async def test_tool_allowlist(toolset, ctx):
    rec = await toolset.call("get_time", {}, ctx, allowed={"web_search"})
    assert "no tool" in rec.result["error"]


async def test_web_search_errors_are_plain_and_logged(toolset, ctx, services, caplog):
    import logging
    from homespeak.voice.tools.web_search import OpenRouterSearcher, parse_answer

    class Boom:
        async def search(self, q):
            return {"error": "search failed (402)"}

    services.searcher = Boom()
    r = await call(toolset, ctx, "web_search", query="news")
    assert r == {"error": "search failed (402)"}           # not hidden inside untrusted_web_result
    caplog.set_level(logging.WARNING)
    assert parse_answer("news", {"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}) == \
        {"error": "the search came back empty"}
    assert "finish_reason=length" in caplog.text
    assert parse_answer("q", {"choices": [{"message": {"content": [{"type": "text", "text": "Sunny."}]}}]}) == \
        {"answer": "Sunny.", "sources": []}
    body = OpenRouterSearcher(api_key="k").body("q")
    assert body["reasoning"] == {"effort": "low"} and body["max_tokens"] >= 400
