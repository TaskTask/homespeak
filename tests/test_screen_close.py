# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A long reply held on the screen (instructions, a recipe) and closing it by voice.

The owner, Dec 14 2026: instructions should stay on the screen until closed. The screen holds a long reply itself
(homespeak-hardware) and says so with `reading`; while it does, "close" / "done" close it (`close` to the screen)
and end the conversation without asking the model. A bare "stop" or "stop listening" leave it up."""
import pytest

from homespeak.voice.devices.endings import closes_screen, closes_timer_view, ending

from test_chain_and_hub import DONE, FakeLink, connect, text
from test_endings import ended, make_hub, say, wait_follow_up  # noqa: F401 (fixture)


@pytest.mark.parametrize("said", ["close", "Close that.", "close it please", "okay I'm done, thanks", "done",
                                  "all done", "we're done", "close the recipe", "I'm finished", "dismiss that",
                                  "hey jarvis close that", "you can close it now"])
def test_close_words(said):
    assert closes_screen(said)


@pytest.mark.parametrize("said", ["stop", "stop listening", "never mind", "thanks", "be quiet", "close the blinds",
                                  "close the garage door", "is the recipe done", "close it in 5 minutes", "",
                                  "cancel", "goodbye", "okay"])
def test_not_close_words(said):
    assert not closes_screen(said)


def test_ending_unchanged_for_close_words():
    # without a held reply, "close that" still goes to the model and "done" still just ends the conversation
    assert ending("close that") is None and ending("close") is None
    assert ending("done") == "end" and ending("I'm done") == "end"


async def screen(hub):
    scr_link = FakeLink()
    scr = await hub.screen_connected("nightstand-left", scr_link)
    return scr, scr_link


async def test_done_closes_a_held_reply(make_hub):
    hub = make_hub([[text("Rinse a cup of rice, then ..."), DONE]], ["how do I cook rice", "done"])
    scr, scr_link = await screen(hub)
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    await hub.screen_message(scr, {"t": "reading", "on": True})
    assert scr.reading
    await say(hub, sat)
    await ended(hub)
    assert len(hub.llm.requests) == 1                       # the model never heard "done"
    assert "close" in scr_link.types() and not scr.reading
    assert link.types().count("reply_end") == 1             # no second follow-up window
    rec = hub.turnlog.recent(1)[0]
    assert rec.heard == "done" and not rec.reply and rec.tool_calls[0]["name"] == "close_screen"


@pytest.mark.parametrize("said", ["stop", "stop listening"])
async def test_stop_leaves_a_held_reply(make_hub, said):
    hub = make_hub([[text("Rinse a cup of rice, then ..."), DONE]], ["how do I cook rice", said])
    scr, scr_link = await screen(hub)
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    await hub.screen_message(scr, {"t": "reading", "on": True})
    await say(hub, sat)
    await ended(hub)
    assert "close" not in scr_link.types() and scr.reading
    assert len(hub.llm.requests) == 1


async def test_close_without_a_held_reply_goes_to_the_model(make_hub):
    hub = make_hub([[text("Which one?"), DONE]], ["close that"])
    scr, scr_link = await screen(hub)
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    assert len(hub.llm.requests) == 1 and "close" not in scr_link.types()


async def test_reading_before_the_satellite_is_paired_is_kept(make_hub):
    hub = make_hub([], [])
    scr, scr_link = await screen(hub)
    await hub.screen_message(scr, {"t": "reading", "on": True})
    assert scr.reading
    await hub.screen_message(scr, {"t": "reading", "on": False})
    assert not scr.reading


async def test_timer_announcement_reaches_the_screen_after_its_state(cfg, services, toolset):
    # a screen clears the words when a turn opens (state leaves idle), so the announcement must follow the state
    import asyncio

    from homespeak.voice.brains.chain import ChainBrain
    from homespeak.voice.brains.llm import ScriptedLLM
    from homespeak.voice.devices.hub import Hub
    from homespeak.voice.speech.fake import FakeSTT, FakeTTS
    from homespeak.voice.turnlog.store import TurnLog

    brain = ChainBrain("test", "S", ScriptedLLM([]), FakeSTT("stop"), FakeTTS())
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    sat, link = await connect(hub)
    scr_link = FakeLink()
    await hub.screen_connected("nightstand-left", scr_link)
    await services.timers.add("voice-left", 20, "tea")
    services.timers.now.t += 20
    await services.timers.fire_due()
    for _ in range(200):
        if any(m["t"] == "reply" for m in scr_link.text):
            break
        await asyncio.sleep(0.01)
    msgs = [m for m in scr_link.text if m["t"] in ("state", "reply")]
    i = next(i for i, m in enumerate(msgs) if m["t"] == "reply")
    assert msgs[i - 1] == {**msgs[i - 1], "t": "state", "phase": "speaking", "alert": True}
    assert "tea" in msgs[i]["text"]
    await hub.cancel_turn(sat)


# The timer view (#89): "how much time is left?" brings it up, and while it is up "close the timer" closes it.

@pytest.mark.parametrize("said", ["close the timer", "close the timers", "hide the timer", "hide timers"])
def test_close_timer_words(said):
    assert closes_screen(said)


async def test_show_view_reaches_the_screen(make_hub):
    hub = make_hub([], [])
    scr, scr_link = await screen(hub)
    await connect(hub)
    await hub.services.show_view("voice-left", "timers", "t1", "asked")
    m = next(m for m in scr_link.text if m["t"] == "show")
    assert m == {**m, "view": "timers", "focus": "t1", "reason": "asked"}


async def test_view_on_and_off_is_tracked(make_hub):
    hub = make_hub([], [])
    scr, _ = await screen(hub)
    await hub.screen_message(scr, {"t": "view", "name": "timers", "on": True})
    assert scr.views == {"timers"}
    await hub.screen_message(scr, {"t": "view", "name": "timers", "on": False})
    assert not scr.views


async def test_close_hides_the_timer_view(make_hub):
    hub = make_hub([[text("Nine minutes left."), DONE]], ["how much time is left", "close the timer"])
    scr, scr_link = await screen(hub)
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    await hub.screen_message(scr, {"t": "view", "name": "timers", "on": True})
    await say(hub, sat)
    await ended(hub)
    assert len(hub.llm.requests) == 1                       # the model never heard "close the timer"
    hides = [m for m in scr_link.text if m["t"] == "hide"]
    assert [m.get("view") for m in hides] == ["timers"] and "close" not in scr_link.types()
    assert not scr.views


@pytest.mark.parametrize("said,yes", [("close the timer", True), ("hide the timers", True), ("okay close the timer", True),
                                      ("close", False), ("done", False), ("cancel the timer", False),
                                      ("close the timer in 5 minutes", False), ("stop the timer", False)])
def test_closes_timer_view_words(said, yes):
    assert closes_timer_view(said) is yes


async def test_close_the_timer_over_the_idle_view_never_cancels_it(make_hub):
    """#89, B5 (bench run Dec 28): the idle timer view was up, but the screen had told the server it was down (the
    wake word's turn covered it). "close the timer" went to the model, which cancelled the kettle timer. With a
    timer running and a screen, it closes the view whatever the screen said, and the model never hears it."""
    hub = make_hub([[text("Kettle timer cancelled."), DONE]], ["close the timer"])
    scr, scr_link = await screen(hub)
    sat, link = await connect(hub)
    await hub.services.timers.add("voice-left", 120, "kettle")
    assert not scr.views                                     # the screen said nothing (or said it was down)
    await hub.start_turn(sat, tap=True)
    await say(hub, sat)
    await ended(hub)
    assert hub.llm.requests == []
    assert [t.name for t in hub.services.timers.list("voice-left")] == ["kettle timer"]
    assert [m.get("view") for m in scr_link.text if m["t"] == "hide"] == ["timers"]
    rec = hub.turnlog.recent(1)[0]
    assert rec.tool_calls[0]["name"] == "close_screen"


async def test_close_the_timer_with_no_timer_goes_to_the_model(make_hub):
    hub = make_hub([[text("There's no timer running."), DONE]], ["close the timer"])
    await screen(hub)
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    await say(hub, sat)
    await ended(hub)
    assert len(hub.llm.requests) == 1


async def test_close_the_timer_without_a_screen_goes_to_the_model(make_hub):
    hub = make_hub([[text("OK."), DONE]], ["close the timer"])
    sat, link = await connect(hub)
    await hub.services.timers.add("voice-left", 120, "kettle")
    await hub.start_turn(sat, tap=True)
    await say(hub, sat)
    await ended(hub)
    assert len(hub.llm.requests) == 1


async def test_a_screen_takes_its_new_voice_device_when_the_pairing_changes(make_hub):
    """#222: a linked screen whose voice device changed in the config starts again with the new one's state (a
    `hello`, then its `satellite`, timers and rings); with none, its timers and turn clear."""
    hub = make_hub([], [])
    scr, scr_link = await screen(hub)
    assert scr.satellite == "voice-left"
    await hub.services.timers.add("voice-left", 120, "kettle")
    hub.cfg.screens["nightstand-left"] = ""
    scr_link.text.clear()
    assert await hub.screen_paired("nightstand-left")
    assert scr.satellite is None
    assert scr_link.types()[:4] == ["hello", "close", "timers", "state"]   # the old device's held reply goes
    assert next(m for m in scr_link.text if m["t"] == "timers")["list"] == []
    hub.cfg.screens["nightstand-left"] = "voice-left"
    scr_link.text.clear()
    assert await hub.screen_paired("nightstand-left")
    assert scr.satellite == "voice-left" and scr_link.types()[0] == "hello"
    assert {"satellite", "timers", "rings"} <= set(scr_link.types())
    assert [t["label"] for t in next(m for m in scr_link.text if m["t"] == "timers")["list"]] == ["kettle"]
    assert not await hub.screen_paired("not-linked")


async def test_close_the_timer_leaves_a_held_recipe_up(make_hub):
    """agy on #223: "close the timer" over a recipe the timer view came up on closes only the timer view."""
    hub = make_hub([], ["close the timer"])
    scr, scr_link = await screen(hub)
    sat, link = await connect(hub)
    await hub.services.timers.add("voice-left", 120, "rice")
    await hub.screen_message(scr, {"t": "reading", "on": True})
    await hub.screen_message(scr, {"t": "view", "name": "timers", "on": True})
    await hub.start_turn(sat, tap=True)
    await say(hub, sat)
    await ended(hub)
    assert hub.llm.requests == []
    assert [m.get("view") for m in scr_link.text if m["t"] == "hide"] == ["timers"]
    assert "close" not in scr_link.types() and scr.reading and not scr.views
