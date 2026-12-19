# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""show_recipe (#2): a recipe on the screen as a title, ingredients and numbered steps; the model only says a summary.

The owner, Dec 14 2026: "can we change the way recipes are formatted as well, so they are more like a recipe, with
ingredients and instructions"."""
import asyncio

import pytest

from homespeak.voice.tools.base import Conversation, DeviceContext, ToolContext
from homespeak.voice.tools.recipe import clean_text, normalize_recipe, show_recipe

from test_chain_and_hub import DONE, SILENCE, FakeLink, connect, feed, hub_factory, speech_frame, text, tool  # noqa: F401

BREAD = {"title": "Banana bread", "serves": "8", "time": "1 hour 15 minutes",
         "ingredients": ["3 ripe bananas", "1/3 cup melted butter", "3/4 cup sugar", "1 egg", "1 1/2 cups flour"],
         "steps": ["Heat the oven to 350°F.", "Mash the bananas and stir in the butter.", "Mix in the rest.",
                   "Bake for an hour."]}


def test_a_well_formed_recipe_passes_through():
    r = normalize_recipe(BREAD)
    assert r == {"title": "Banana bread", "serves": "8", "time": "1 hour 15 minutes",
                 "ingredients": BREAD["ingredients"], "steps": BREAD["steps"]}


def test_lists_given_as_text_with_their_own_bullets_and_numbers():
    r = normalize_recipe({"title": "## **Pancakes**",
                          "ingredients": "Ingredients:\n- 1 cup flour\n* 1 egg\n• 1 cup milk\n\n",
                          "steps": "1. Whisk everything.\n2) Heat a pan.\nStep 3: Cook until bubbles form."})
    assert r["title"] == "Pancakes"
    assert r["ingredients"] == ["1 cup flour", "1 egg", "1 cup milk"]
    assert r["steps"] == ["Whisk everything.", "Heat a pan.", "Cook until bubbles form."]


def test_other_shapes_the_model_may_send():
    r = normalize_recipe('{"name": "Rice", "instructions": ["Rinse.", "Simmer 18 minutes."], '
                         '"ingredients": [{"amount": "1 cup", "name": "rice"}, {"quantity": "2 cups", "item": "water"}],'
                         ' "servings": 4}')
    assert r["title"] == "Rice" and r["serves"] == "4"
    assert r["ingredients"] == ["1 cup rice", "2 cups water"]
    assert r["steps"] == ["Rinse.", "Simmer 18 minutes."]
    # one comma-separated string of ingredients
    r = normalize_recipe({"title": "Salad", "ingredients": "lettuce, tomato, cucumber, olive oil", "steps": "Toss."})
    assert r["ingredients"] == ["lettuce", "tomato", "cucumber", "olive oil"] and r["steps"] == ["Toss."]
    # "salt, to taste" is one ingredient
    assert normalize_recipe({"ingredients": "salt, to taste", "steps": []})["ingredients"] == ["salt, to taste"]


def test_nothing_to_show():
    assert normalize_recipe({"title": "Toast"}) is None
    assert normalize_recipe({"title": "Toast", "ingredients": [], "steps": ["", "  "]}) is None
    assert normalize_recipe("not json") is None
    assert normalize_recipe(None) is None
    assert normalize_recipe({"ingredients": ["bread"]})["title"] == "Recipe"


def test_text_the_screen_can_draw_and_limits():
    assert clean_text("⅓ cup *very* ripe __bananas__ ⅛ tsp", 100) == "1/3 cup very ripe bananas 1/8 tsp"
    assert clean_text("½ cup", 100) == "½ cup"                   # in the screen font
    assert clean_text("a" * 50, 10) == "a" * 9 + "…"
    r = normalize_recipe({"title": "x", "ingredients": [f"item {i}" for i in range(100)], "steps": ["s"] * 100})
    assert len(r["ingredients"]) == 40 and len(r["steps"]) == 25
    # "2x" or "3 eggs" keep their numbers: only a list marker is taken off
    assert normalize_recipe({"ingredients": ["3 eggs", "2. 1 cup flour", "1.5 cups milk"]})["ingredients"] == \
        ["3 eggs", "1 cup flour", "1.5 cups milk"]


async def test_tool_needs_a_screen_and_something_to_show(services):
    with_screen = ToolContext(services, DeviceContext("voice-left", "bedroom", "nightstand-left"),
                              Conversation())
    no_screen = ToolContext(services, DeviceContext("voice-mac", "bedroom"), Conversation())
    r = await show_recipe(BREAD, with_screen)
    assert r["ok"] and r["shown"] and r["steps"] == 4 and "screen" in r["say"]
    assert (await show_recipe(BREAD, no_screen))["no_screen"]
    assert "error" in await show_recipe({"title": "Toast"}, with_screen)


async def test_recipe_reaches_the_screen(hub_factory):
    messy = {**BREAD, "steps": "1. Heat the oven.\n2. **Mash** the bananas."}
    hub = hub_factory([[tool("show_recipe", messy), DONE],
                       [text("Banana bread takes about an hour; the recipe's on the screen."), DONE]],
                      stt_text="how do I make banana bread")
    scr_link = FakeLink()
    await hub.screen_connected("nightstand-left", scr_link)
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12 + [SILENCE] * 3)
    sat.turn.queue.put_nowait(None)
    for _ in range(300):
        if any(m["t"] == "reply" and m.get("final") for m in scr_link.text):
            break
        await asyncio.sleep(0.01)
    recipes = [m for m in scr_link.text if m["t"] == "recipe"]
    assert len(recipes) == 1
    assert recipes[0]["title"] == "Banana bread" and recipes[0]["steps"] == ["Heat the oven.", "Mash the bananas."]
    assert recipes[0]["ingredients"][1] == "1/3 cup melted butter"
    order = [m["t"] for m in scr_link.text if m["t"] in ("recipe", "reply")]
    assert order.index("recipe") < len(order) - 1          # before the final reply
    await hub.cancel_turn(sat)


async def test_no_recipe_to_the_screen_when_the_tool_failed(hub_factory):
    hub = hub_factory([[tool("show_recipe", {"title": "Toast"}), DONE], [text("Toast it."), DONE]],
                      stt_text="how do I make toast")
    scr_link = FakeLink()
    await hub.screen_connected("nightstand-left", scr_link)
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12 + [SILENCE] * 3)
    sat.turn.queue.put_nowait(None)
    for _ in range(300):
        if any(m["t"] == "reply" and m.get("final") for m in scr_link.text):
            break
        await asyncio.sleep(0.01)
    assert not [m for m in scr_link.text if m["t"] == "recipe"]
    await hub.cancel_turn(sat)


@pytest.mark.parametrize("name", ["show_recipe"])
def test_tool_is_offered(toolset, name):
    assert name in toolset.tools and toolset.version == "10"


def test_recipe_eval_cases_with_a_scripted_model(monkeypatch, tmp_path):
    from scripted_cases import run_cases, turn
    pancakes = {"title": "Pancakes", "ingredients": ["1 cup flour", "1 egg", "1 cup milk"],
                "steps": ["Whisk it all.", "Cook on a hot pan until bubbles form, then flip."]}
    rice = {"title": "Stovetop rice", "ingredients": ["1 cup rice", "2 cups water"],
            "steps": ["Rinse the rice.", "Bring to a boil, cover and simmer 18 minutes."]}
    answers = {
        "how do I make banana bread": turn("Banana bread is ripe bananas, butter, sugar and flour, baked for about an "
                                           "hour. The recipe's on the screen.", ("show_recipe", BREAD)),
        "give me a recipe for pancakes": turn("Simple pancakes: flour, an egg and milk. It's on the screen.",
                                              ("show_recipe", pancakes)),
        "how do I cook rice on the stove": turn("One cup of rice to two of water, about twenty minutes. It's on "
                                                "the screen.", ("show_recipe", rice)),
        "how long do I boil an egg for a soft yolk": turn("About six minutes."),
        "what temperature does the oven need to be": turn("350 degrees."),
        "show me a recipe for chocolate chip cookies": turn(
            "Chocolate chip cookies: butter, sugar, flour and chips, about twenty-five minutes. They're on the screen.",
            ("show_recipe", {"title": "Chocolate chip cookies", "ingredients": ["1 cup butter", "2 cups chocolate chips"],
                             "steps": ["Heat the oven to 375°F.", "Bake 10 minutes."]})),
        "can you show me a recipe": turn("Sure, which dish?"),
    }
    ids = ["recipe-banana-bread", "recipe-pancakes", "recipe-how-to-cook-rice",
           "recipe-quick-question-is-just-answered", "recipe-follow-up-about-a-step",
           "recipe-show-me-is-shown-not-refused", "recipe-show-me-with-no-dish-asks-which"]
    for rid, r in run_cases(monkeypatch, tmp_path, answers, ids).items():
        assert r.passed, (rid, r.fails)
    # the checks catch a model that reads the recipe out instead
    res = run_cases(monkeypatch, tmp_path, {"how do I make banana bread": turn(
        "Ingredients: 3 bananas. Step 1. Heat the oven.", ("show_recipe", BREAD))}, ["recipe-banana-bread"])
    assert not res["recipe-banana-bread"].passed

    # the bug the owner hit: "show me a recipe" answered with a refusal and an offer to read it out
    res = run_cases(monkeypatch, tmp_path, {"show me a recipe for chocolate chip cookies": turn(
        "I can't show recipes, but I can read it to you.")}, ["recipe-show-me-is-shown-not-refused"])
    assert not res["recipe-show-me-is-shown-not-refused"].passed


def test_the_prompt_says_there_is_a_screen():
    """"show me a recipe" was refused: the prompt only said replies are spoken through a speaker."""
    from pathlib import Path
    base = (Path(__file__).parent.parent / "prompts" / "base.md").read_text()
    assert "The nightstand has a screen" in base and "never say you can't show things" in base
    assert '"show me a recipe for chili"' in base


async def test_a_follow_up_that_hears_nothing_sends_the_screen_nothing_empty(cfg, services, toolset):
    """the owner, Dec 14: "when the mic times out the instructions disappear". Noise opened the follow-up window, the
    speech-to-text heard nothing, and the screen got an empty `heard` and an empty final `reply`, which the screen
    firmware (d6f051a) took as a new exchange and dropped the answer for. Here: the refusal the owner heard, "yes
    please", the recipe read out, then a follow-up that hears nothing."""
    from homespeak.voice.brains.chain import ChainBrain
    from homespeak.voice.devices.hub import Hub
    from homespeak.voice.speech.fake import FakeSTT, FakeTTS
    from homespeak.voice.turnlog.store import TurnLog
    from homespeak.voice.brains.llm import ScriptedLLM

    read_out = ("Sure. Cream a cup of butter with a cup of sugar, beat in two eggs, stir in two cups of flour and "
                "a bag of chocolate chips, and bake spoonfuls at 375 for ten minutes.")
    llm = ScriptedLLM([[text("I can't show recipes on a screen, but I can read one out loud. Want me to?"), DONE],
                       [text(read_out), DONE]])
    stt = FakeSTT("show me a recipe for cookies")
    brains = {"test": ChainBrain("test", "S", llm, stt, FakeTTS())}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    scr_link = FakeLink()
    await hub.screen_connected("nightstand-left", scr_link)
    sat, link = await connect(hub)

    async def follow_up_window():
        for _ in range(300):
            if sat.turn and sat.turn.phase == "follow_up":
                return
            await asyncio.sleep(0.01)
        raise AssertionError("no follow-up window")

    await hub.start_turn(sat, tap=True)
    await feed(hub, sat, [speech_frame()] * 12)
    sat.turn.queue.put_nowait(None)
    await follow_up_window()
    stt.text = "yes please"
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.sleep(0.05)
    sat.turn.queue.put_nowait(None)
    for _ in range(300):
        if sat.turn and sat.turn.phase == "follow_up" and len(llm.requests) == 2:
            break
        await asyncio.sleep(0.01)
    n = len(scr_link.text)
    stt.text = ""                                    # noise: the speech-to-text hears nothing
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.sleep(0.05)
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    after = [m for m in scr_link.text[n:] if m["t"] in ("heard", "reply", "state")]
    assert not [m for m in after if m["t"] in ("heard", "reply")], after     # nothing empty to wipe the answer
    assert after[-1] == {"t": "state", "phase": "idle", "turn": after[-1]["turn"]}
    finals = [m["text"] for m in scr_link.text if m["t"] == "reply" and m.get("final")]
    assert finals[-1] == read_out and len(llm.requests) == 2      # the model wasn't asked about the noise


def test_brain_llms_have_room_for_a_whole_recipe():
    # At 400 tokens a show_recipe call was cut off mid-arguments and reached the tool as {} (Dec 14 eval re-record).
    from homespeak.voice.brains.llm import make_llm
    for vendor in ("openrouter", "anthropic"):
        assert make_llm({"vendor": vendor, "model": "m"}).max_tokens >= 1500
