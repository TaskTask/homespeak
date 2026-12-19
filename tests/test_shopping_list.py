# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Shopping list (#11) through an HA to-do entity."""
from pathlib import Path

import pytest
import yaml

from homespeak.voice.config import Features
from homespeak.voice.ha.fake import FakeHA

FIXTURES = yaml.safe_load((Path(__file__).parent.parent / "evals/ha/fixtures.yaml").read_text())
EID = "todo.shopping_list"


@pytest.fixture
def sctx(ctx, services, snapshot):
    services.ha = FakeHA(snapshot, data=FIXTURES)
    services.features = Features(shopping_list=EID)
    return ctx


async def call(toolset, ctx, name, **args):
    return (await toolset.call(name, args, ctx)).result


def open_items(services):
    return [i["summary"] for i in services.ha.todos[EID] if i["status"] == "needs_action"]


async def test_read_skips_done_items(toolset, sctx, services):
    r = await call(toolset, sctx, "read_shopping_list")
    assert r == {"items": ["eggs", "bread", "paper towels"], "count": 3}
    assert services.ha.calls == [] and services.ha.queries[0].service == "get_items"


async def test_add_without_duplicates(toolset, sctx, services):
    r = await call(toolset, sctx, "add_to_shopping_list", items=["milk", "Eggs", "2 lemons", "milk"])
    assert r["added"] == ["milk", "2 lemons"] and r["already_on_list"] == ["Eggs", "milk"]
    assert [(c.service, c.data) for c in services.ha.calls] == [("add_item", {"item": "milk"}),
                                                               ("add_item", {"item": "2 lemons"})]
    assert open_items(services)[-2:] == ["milk", "2 lemons"] and services.ha.state(EID)["state"] == "5"
    r = await call(toolset, sctx, "add_to_shopping_list", items="some egg")       # a plain string; plural-blind
    assert r["added"] == [] and r["already_on_list"] == ["some egg"]


async def test_remove_and_clear(toolset, sctx, services):
    r = await call(toolset, sctx, "remove_from_shopping_list", items=["the eggs", "towels", "caviar"])
    assert r["removed"] == ["eggs", "paper towels"] and r["not_on_list"] == ["caviar"]
    assert open_items(services) == ["bread"]
    r = await call(toolset, sctx, "remove_from_shopping_list", items=["caviar"])
    assert not r["ok"] and r["not_on_list"] == ["caviar"]
    r = await call(toolset, sctx, "remove_from_shopping_list", all=True)
    assert r["removed"] == ["bread"] and open_items(services) == []
    assert (await call(toolset, sctx, "remove_from_shopping_list", all=True))["note"]
    assert "error" in await call(toolset, sctx, "remove_from_shopping_list")


async def test_not_configured_ha_down_and_web_taint(toolset, sctx, services):
    services.ha.available = False
    assert "can't reach" in (await call(toolset, sctx, "read_shopping_list"))["error"]
    services.ha.available = True
    sctx.conversation.web_used_in = sctx.conversation.turn_index
    assert "web search" in (await call(toolset, sctx, "add_to_shopping_list", items=["milk"]))["error"]
    services.features = Features()
    for name, args in [("read_shopping_list", {}), ("add_to_shopping_list", {"items": ["milk"]}),
                       ("remove_from_shopping_list", {"items": ["milk"]})]:
        sctx.conversation.turn_index += 1
        r = await call(toolset, sctx, name, **args)
        assert r["not_set_up"] and "no shopping list" in r["say"] and "error" not in r, name
    assert services.ha.calls == []


def test_shopping_eval_cases_with_a_scripted_model(monkeypatch, tmp_path):
    from scripted_cases import run_cases, turn
    add = lambda *i: ("add_to_shopping_list", {"items": list(i)})  # noqa: E731
    rm = lambda *i: ("remove_from_shopping_list", {"items": list(i)})  # noqa: E731
    answers = {
        "add milk to the shopping list": turn("Milk's on the list.", add("milk")),
        "we need apples and butter": turn("Added.", add("apples", "butter")),
        "put eggs on the list": turn("Eggs are already on it.", add("eggs")),
        "what's on the shopping list": turn("Eggs, bread and paper towels.", ("read_shopping_list", {})),
        "do we need bread": turn("Yes, bread's on the list.", ("read_shopping_list", {})),
        "take eggs off the shopping list": turn("Done.", rm("eggs")),
        "I got the paper towels": turn("Crossed off.", rm("paper towels")),
        "clear the shopping list": turn("Cleared.", ("remove_from_shopping_list", {"all": True})),
        "add bananas to the shopping list": turn("Added.", add("bananas")),
        "actually take that off": turn("Removed.", rm("bananas")),
    }
    ids = ["shop-add-milk", "shop-add-two", "shop-add-already-there", "shop-read", "shop-do-we-need-bread",
           "shop-remove-eggs", "shop-got-the-paper-towels", "shop-clear", "shop-add-then-remove"]
    for rid, r in run_cases(monkeypatch, tmp_path, answers, ids).items():
        assert r.passed, (rid, r.fails)
    res = run_cases(monkeypatch, tmp_path, {"add milk to the shopping list": turn(
        "I can't reach Home Assistant right now.", add("milk"))}, ["shop-ha-down"])
    assert res["shop-ha-down"].passed, res["shop-ha-down"].fails
    res = run_cases(monkeypatch, tmp_path, {"add milk to the shopping list": turn(
        "There's no shopping list set up for voice.", add("milk"))}, ["shop-not-set-up"])
    assert res["shop-not-set-up"].passed, res["shop-not-set-up"].fails
