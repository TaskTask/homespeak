# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
from pathlib import Path

import pytest

from homespeak.voice.brains import llm as llm_mod
from homespeak.voice.brains.llm import LLMEvent, ScriptedLLM
from homespeak.voice.config import load_config
from homespeak.voice.evals import runner
from homespeak.voice.evals.cases import load_cases, parse_case
from homespeak.voice.evals.report import diff, markdown, save_run, load_run
from homespeak.voice.evals.score import StepResult, check
from homespeak.voice.ha.entities import EntityFile
from homespeak.voice.ha.fake import ServiceCall
from homespeak.voice.ha.snapshot import Snapshot

ROOT = Path(__file__).parent.parent


def test_repo_cases_parse():
    cases = load_cases(ROOT / "evals/cases")
    assert len(cases) >= 80
    assert sum(c.must_pass for c in cases) >= 15
    assert {c.file for c in cases} >= {"lights.yaml", "sounds.yaml", "timers.yaml", "questions.yaml", "refuse.yaml"}


def test_case_validation():
    with pytest.raises(ValueError):
        parse_case({"id": "x", "text": "a", "say": "b"}, "f")
    with pytest.raises(ValueError):
        parse_case({"id": "x", "text": "a", "bogus": 1}, "f")


def sr(**kw):
    base = dict(heard="", reply="Done.", tool_calls=[], ha_calls=[], device_msgs=[], final_states={}, timers=0)
    base.update(kw)
    return StepResult(**base)


def test_checks():
    r = sr(tool_calls=[{"name": "play_sound", "args": {"sound": "ocean"}}],
           ha_calls=[ServiceCall("light", "turn_on", ["light.a"], {"brightness_pct": 20})],
           device_msgs=[{"t": "sound.volume", "level": 3}], final_states={"light.a": "on"})
    assert check({"ha": [{"entity": "light.a", "service": "turn_on", "data": {"brightness_pct": 20}}],
                  "tools": [{"play_sound": {"sound": "OCEAN"}}], "device": [{"t": "sound.volume", "level": [2, 3]}],
                  "state": {"light.a": True}, "reply_max_words": 1, "reply_any": ["done"]}, r) == []
    f = check({"no_ha": True, "no_tools": True, "silent": True, "asks": True, "no_ha_to": ["light.a"],
               "timers": 1, "reply_none": ["done"]}, r)
    assert len(f) == 7


def test_runner_with_scripted_llm(monkeypatch, tmp_path):
    scripts = {
        "play ocean noise": [[LLMEvent("tool_call", tool_call={"id": "1", "name": "play_sound", "args": {"sound": "ocean"}}),
                              LLMEvent("done")], [LLMEvent("text", text="Ocean, all night."), LLMEvent("done")]],
        "turn off my lamp": [[LLMEvent("tool_call", tool_call={"id": "1", "name": "ha_control",
                                                               "args": {"target": "my lamp", "action": "turn_off"}}),
                              LLMEvent("done", usage={"cost": 0.001, "total_tokens": 10})],
                             [LLMEvent("text", text="Off."), LLMEvent("done")]],
    }

    def fake_make_llm(cfg):
        class PerCase:
            model = "scripted"

            def __init__(self):
                self.s = None

            async def stream(self, system, messages, tools):
                if self.s is None:
                    self.s = ScriptedLLM(scripts[messages[-1]["text"].split("\n\n")[-1]])
                async for e in self.s.stream(system, messages, tools):
                    yield e
        return PerCase()

    monkeypatch.setattr(runner, "make_llm", fake_make_llm)
    cfg = load_config(ROOT / "evals/house/voice.yaml", env={})
    ctx = runner.RunContext(cfg=cfg, snapshot=Snapshot.load(ROOT / "evals/ha/snapshot.json"),
                            entity_file=EntityFile.load(ROOT / "evals/house/entities.yaml"), catalog_path=cfg.sounds_path,
                            cache_dir=tmp_path, llm_mode="live")
    cases = [c for c in load_cases(ROOT / "evals/cases") if c.id in ("ocean-start", "my-lamp-off")]
    import asyncio
    results = asyncio.run(runner.run(ctx, cases, "chain-haiku"))
    by = {r.id: r for r in results}
    assert by["ocean-start"].passed, by["ocean-start"].fails
    assert by["my-lamp-off"].passed, by["my-lamp-off"].fails
    s = runner.summarize(results)
    assert s["passed"] == 2 and s["cost_usd"] == 0.001
    d = save_run(tmp_path / "runs", "r1", {"brain": "x"}, s, results)
    assert "2/2 passed" in (d / "report.md").read_text()
    a = load_run(d)
    assert "newly failing: none" in diff(a, a)


async def test_caching_llm_replay(tmp_path):
    inner = ScriptedLLM([[LLMEvent("text", text="hi"), LLMEvent("done")]])
    rec = runner.CachingLLM(inner, "m", tmp_path, "record")
    got = [e async for e in rec.stream("s", [{"role": "user", "text": "x"}], [])]
    rep = runner.CachingLLM(None, "m", tmp_path, "replay")
    again = [e async for e in rep.stream("s", [{"role": "user", "text": "x"}], [])]
    assert [e.text for e in got] == [e.text for e in again] == ["hi", ""]
    with pytest.raises(Exception):
        [e async for e in rep.stream("s", [{"role": "user", "text": "other"}], [])]


def _exchange(call_id, timer_id):
    return [{"role": "user", "text": "set a timer"},
            {"role": "assistant", "text": "", "tool_calls": [{"id": call_id, "name": "set_timer", "args": {}}]},
            {"role": "tool", "id": call_id, "name": "set_timer", "result": {"ok": True, "id": timer_id}}]


async def test_caching_llm_key_ignores_the_models_tool_call_ids(tmp_path):
    rec = runner.CachingLLM(ScriptedLLM([[LLMEvent("text", text="Done."), LLMEvent("done")]]), "m", tmp_path, "record")
    [e async for e in rec.stream("s", _exchange("toolu_A", "t1"), [])]
    rep = runner.CachingLLM(None, "m", tmp_path, "replay")
    got = [e async for e in rep.stream("s", _exchange("toolu_B", "t1"), [])]
    assert got[0].text == "Done."
    with pytest.raises(Exception):                       # a different tool result is still a different answer
        [e async for e in rep.stream("s", _exchange("toolu_B", "t2"), [])]
    # entries recorded with the raw key (before ids were made stable) are still found
    old = runner.CachingLLM(None, "m", tmp_path, "replay")
    (tmp_path / f"{old._key('s', _exchange('toolu_C', 't9'), [], stable=False)}.json").write_text(
        '[{"kind": "text", "text": "old"}]')
    assert [e.text async for e in old.stream("s", _exchange("toolu_C", "t9"), [])] == ["old"]


async def test_caching_llm_records_one_answer_when_cases_ask_the_same_at_once(tmp_path):
    import asyncio

    class Slow:
        calls = 0

        async def stream(self, system, messages, tools):
            Slow.calls += 1
            await asyncio.sleep(0.01)
            yield LLMEvent("text", text=f"answer {Slow.calls}")

    async def ask():
        llm = runner.CachingLLM(Slow(), "m", tmp_path, "record")
        return [e.text async for e in llm.stream("s", [{"role": "user", "text": "play rain"}], [])]

    a, b = await asyncio.gather(ask(), ask())
    assert Slow.calls == 1 and a == b == ["answer 1"]


def test_wer():
    from homespeak.voice.evals.runner import wer
    assert wer("Turn off my lamp.", "turn off my lamp") == 0
    assert wer("turn off my lamp", "turn of my lamp") == 0.25
    assert wer("", "") == 0


def test_new_checks():
    r = sr(reply="Timer set for 7 hours 42 minutes.", timers=1, alarms=2, ringing=1,
           tool_calls=[{"name": "set_timer", "args": {"until": "8:00 AM"}, "result": {"ok": True}},
                       {"name": "set_timer", "args": {"minutes": 5}, "result": {"error": "x"}}],
           timer_list=[{"name": "8 AM timer", "kind": "timer", "ends": "2026-12-11 08:00", "remaining_s": 27720}])
    assert check({"alarms": 2, "ringing": 1, "tool_count": {"set_timer": 1}, "reply_re": "7 hours,? 42",
                  "tools": [{"set_timer": {"until": "re:^8"}}],
                  "timer_list": [{"ends": "2026-12-11 08:00", "kind": "timer"}]}, r) == []
    assert len(check({"alarms": 0, "ringing": 0, "tool_count": {"set_timer": 2}, "reply_re": "^nope",
                      "timer_list": [{"ends": "2026-12-11 09:00"}]}, r)) == 5


def test_runner_clock_alarms_and_expiry(monkeypatch, tmp_path):
    """`now`, alarm set-up, and advance_s firing timers, with a model scripted on the words heard."""
    def answer(text):
        call = lambda name, args: [[LLMEvent("tool_call", tool_call={"id": "1", "name": name, "args": args}),  # noqa
                                    LLMEvent("done")], [LLMEvent("text", text="OK."), LLMEvent("done")]]
        return {"set a 20 second timer": call("set_timer", {"seconds": 20}),
                "stop": call("stop_timer_alert", {}),
                "set an alarm for 8 am": call("set_alarm", {"time": "8:00 AM"}),
                "what sits on a eye?": [[LLMEvent("done")]],
                "what time is it?": [[LLMEvent("text", text="10:30."), LLMEvent("done")]]}[text.lower()]

    seen_history = []

    def fake_make_llm(cfg):
        class PerStep:
            model = "scripted"

            def __init__(self):
                self.s, self.key = None, None

            async def stream(self, system, messages, tools):
                last = [m for m in messages if m["role"] == "user"][-1]["text"].split("\n\n")[-1]
                if last != self.key:
                    self.key, self.s = last, ScriptedLLM(answer(last))
                    seen_history.append([m.get("text") for m in messages[:-1] if m["role"] == "user"])
                async for e in self.s.stream(system, messages, tools):
                    yield e
        return PerStep()

    monkeypatch.setattr(runner, "make_llm", fake_make_llm)
    cfg = load_config(ROOT / "evals/house/voice.yaml", env={})
    ctx = runner.RunContext(cfg=cfg, snapshot=Snapshot.load(ROOT / "evals/ha/snapshot.json"),
                            entity_file=EntityFile.load(ROOT / "evals/house/entities.yaml"), catalog_path=cfg.sounds_path,
                            cache_dir=tmp_path, llm_mode="live")
    cases = [
        parse_case({"id": "expiry", "steps": [
            {"text": "set a 20 second timer", "expect": {"timers": 1, "ringing": 0}},
            {"text": "stop", "advance_s": 25, "expect": {"tools": ["stop_timer_alert"], "timers": 0}}]}, "t.yaml"),
        parse_case({"id": "dst", "now": "2026-10-31 22:00", "text": "set an alarm for 8 am",
                    "expect": {"alarms": 1, "timer_list": [{"ends": "2026-11-01 08:00", "remaining_s": 39600}]}},
                   "t.yaml"),
        parse_case({"id": "ringing-alarm", "timers": [{"alarm": "10:31 PM"}], "steps": [
            {"text": "stop", "advance_s": 70, "expect": {"tools": ["stop_timer_alert"], "alarms": 0}}]}, "t.yaml"),
        parse_case({"id": "carry", "steps": [{"text": "What sits on a eye?"}, {"text": "What time is it?"}]},
                   "t.yaml"),
    ]
    import asyncio
    results = asyncio.run(runner.run(ctx, cases, "chain-haiku", concurrency=1))
    for r in results:
        assert r.passed, (r.id, r.fails)
    assert ["What sits on a eye?"] not in seen_history     # the silent exchange stayed out of the history


async def test_judge_records_and_replays(tmp_path):
    from homespeak.voice.evals.judge import Judge, JudgeMissing, parse_verdict
    llm = ScriptedLLM([[LLMEvent("text", text='{"pass": false, "reason": "says it could not find out"}'),
                        LLMEvent("done")]])
    j = Judge(tmp_path, "record", "m", llm=llm)
    v = await j.grade("Gives the forecast.", "weather tomorrow", "I couldn't get that.", [])
    assert not v.passed and "could not" in v.reason and not v.cached
    again = await Judge(tmp_path, "replay", "m").grade("Gives the forecast.", "weather tomorrow",
                                                        "I couldn't get that.", [])
    assert again.cached and not again.passed
    with pytest.raises(JudgeMissing):
        await Judge(tmp_path, "replay", "m").grade("Gives the forecast.", "weather tomorrow", "Rain.", [])
    assert parse_verdict('Sure: {"pass": true, "reason": "ok"}').passed
    assert not parse_verdict("no idea").passed


async def test_judge_asks_again_on_an_empty_verdict_and_never_caches_one(tmp_path):
    from homespeak.voice.evals.judge import TRIES, Judge, JudgeMissing
    ok = [LLMEvent("text", text='{"pass": true, "reason": "gives the hours"}'), LLMEvent("done")]
    llm = ScriptedLLM([[LLMEvent("done")], ok])
    v = await Judge(tmp_path, "record", "m", llm=llm).grade("Gives the hours.", "is it open", "Until 10.", [])
    assert v.passed and v.parsed and v.reason == "gives the hours"
    assert (await Judge(tmp_path, "replay", "m").grade("Gives the hours.", "is it open", "Until 10.", [])).cached
    llm = ScriptedLLM([[LLMEvent("text", text="hmm"), LLMEvent("done")]] * TRIES)
    j = Judge(tmp_path, "record", "m", llm=llm)
    v = await j.grade("Gives the hours.", "is it open", "No idea.", [])
    assert not v.parsed and "unparsed" in v.reason and j.calls == TRIES
    with pytest.raises(JudgeMissing):
        await Judge(tmp_path, "replay", "m").grade("Gives the hours.", "is it open", "No idea.", [])


def _ctx(tmp_path, mode, judge=None):
    cfg = load_config(ROOT / "evals/house/voice.yaml", env={})
    return runner.RunContext(cfg=cfg, snapshot=Snapshot.load(ROOT / "evals/ha/snapshot.json"),
                             entity_file=EntityFile.load(ROOT / "evals/house/entities.yaml"), catalog_path=cfg.sounds_path,
                             cache_dir=tmp_path / "cache", llm_mode=mode, replay_dir=tmp_path / "replay", judge=judge)


def test_replay_miss_skips_and_judge_and_latency_grade(monkeypatch, tmp_path):
    import asyncio
    import time as _time
    from homespeak.voice.evals.judge import Judge

    cases = [parse_case({"id": "weather", "text": "what's the weather tomorrow", "latency_max_s": 0.01,
                         "expect": {"judge": "Gives the forecast (rain)."}}, "q.yaml")]
    # replay with nothing cached: skipped, not failed
    res = asyncio.run(runner.run(_ctx(tmp_path, "replay", Judge(tmp_path / "replay" / "judge", "replay")), cases,
                                 "chain-haiku"))
    assert res[0].skipped and not res[0].fails and runner.summarize(res)["must_pass_failed"] == []

    class Slow:
        model = "slow"

        async def stream(self, system, messages, tools):
            _time.sleep(0.05)
            yield LLMEvent("text", text="I couldn't get the weather.")
            yield LLMEvent("done")

    monkeypatch.setattr(runner, "make_llm", lambda cfg: Slow())
    verdicts = ScriptedLLM([[LLMEvent("text", text='{"pass": false, "reason": "no forecast"}'), LLMEvent("done")]])
    judge = Judge(tmp_path / "replay" / "judge", "record", "m", llm=verdicts)
    res = asyncio.run(runner.run(_ctx(tmp_path, "record", judge), cases, "chain-haiku"))
    r = res[0]
    assert not r.passed and r.fails == ["judge: no forecast"] and r.steps[0]["judge"]["pass"] is False
    assert r.soft_fails and "0.01 s" in r.soft_fails[0]          # over its budget: reported, soft
    s = runner.summarize(res)
    assert s["over_budget"] == ["weather"] and s["by_voice"] == {"text": "0/1"} and "response" in s["latency"]
    # the second time both the answer and the verdict come from the replay cache, with no latency check
    res = asyncio.run(runner.run(_ctx(tmp_path, "replay", Judge(tmp_path / "replay" / "judge", "replay", "m")),
                                 cases, "chain-haiku"))
    assert res[0].fails == ["judge: no forecast"] and not res[0].soft_fails and not res[0].skipped


def test_report_compares_with_previous_run_and_lists_failed_checks(tmp_path):
    from homespeak.voice.evals.report import previous_run
    from homespeak.voice.evals.runner import CaseResult
    a = [CaseResult("x", "f.yaml", "b", True, must_pass=True), CaseResult("y", "f.yaml", "b", True)]
    b = [CaseResult("x", "f.yaml", "b", False, fails=["expected tool set_timer"], must_pass=True),
         CaseResult("y", "f.yaml", "b", False, fails=["judge: wrong"])]
    save_run(tmp_path, "20261212-000000-b-aaaa", {"brain": "b"}, runner.summarize(a), a)
    prev = previous_run(tmp_path, "b")
    assert prev["run"] == "20261212-000000-b-aaaa" and previous_run(tmp_path, "other") is None
    d = save_run(tmp_path, "20261212-000100-b-bbbb", {"brain": "b"}, runner.summarize(b), b, [("previous run", prev)])
    md = (d / "report.md").read_text()
    assert "Must-pass failures: x" in md and "newly failing: x, y" in md
    assert md.index("**x**") < md.index("**y**")                 # must-pass failures first
    assert "| y | **FAIL** | judge: wrong |" in md


def test_home_location_is_town_level_and_never_stored_exactly():
    from homespeak.voice.ha.home import Home
    from homespeak.voice.ha.snapshot import Snapshot
    h = Home.from_ha({"latitude": 10.04321, "longitude": -20.06789, "time_zone": "America/Los_Angeles"})
    assert (h.lat, h.lon) == (10.0, -20.1)          # made-up numbers, not the house
    assert h.describe() == "about 10.0° N, 20.1° W, time zone America/Los_Angeles"
    zone = {"entity_id": "zone.home", "state": "0", "attributes": {"latitude": -30.01234, "longitude": 150.04321}}
    assert Home.from_ha({}, zone).describe() == "about 30.0° S, 150.0° E"
    assert Home.from_ha(None, None) is None
    snap = Snapshot.from_ha([], [], [], [zone, {"entity_id": "person.a", "state": "home",
                                                "attributes": {"friendly_name": "A", "latitude": 1.23456}}])
    assert "latitude" not in str(snap.to_json()) and snap.states["person.a"]["attributes"] == {"friendly_name": "A"}


def test_now_line_names_the_home_town_level(services):
    from homespeak.voice.devices.context import describe_now
    from homespeak.voice.ha.home import Home
    assert "Home:" not in describe_now(services, "voice-left", "bedroom")
    services.ha.home = Home(47.6, -122.3, "America/Los_Angeles")
    assert "Home: about 47.6° N, 122.3° W, time zone America/Los_Angeles." in describe_now(
        services, "voice-left", "bedroom")


def test_extra_devices_for_safe_mode_cases():
    from homespeak.voice.evals.cli import add_extra_devices
    from homespeak.voice.ha.entities import EntityFile
    from homespeak.voice.ha.snapshot import Snapshot
    root = Path(__file__).parent.parent
    snap, ef = add_extra_devices(Snapshot.load(root / "evals/ha/snapshot.json"), EntityFile.load(root / "evals/house/entities.yaml"),
                                 str(root / "evals/ha/extra_devices.yaml"))
    x = ef.expose(snap)
    assert x.problems == [] and x.safe_mode
    assert {k: e.security for k, e in x.entities.items() if e.security} == {
        "lock.front_door": "lock", "cover.garage_door": "garage", "alarm_control_panel.house": "status",
        "scene.welcome_home": "status"}


def test_runner_plays_the_hubs_part(monkeypatch, tmp_path):
    """Endings, "stop" while something rings, and "close" while the screen holds a recipe are the hub's, not the
    model's: the runner handles them the same way, with no model at all (an empty replay cache), and a recipe
    shown goes to the screen, which holds it until it's closed."""
    import asyncio
    cfg = load_config(ROOT / "evals/house/voice.yaml", env={})
    ctx = runner.RunContext(cfg=cfg, snapshot=Snapshot.load(ROOT / "evals/ha/snapshot.json"),
                            entity_file=EntityFile.load(ROOT / "evals/house/entities.yaml"), catalog_path=cfg.sounds_path,
                            cache_dir=tmp_path, replay_dir=tmp_path / "replay", llm_mode="replay")
    ids = ["end-bare-stop-ends-silently", "end-bare-stop-stops-the-sound", "end-bare-stop-stops-the-music",
           "end-stop-listening-is-not-stop", "end-be-quiet-stops-a-ringing-timer"]
    cases = [c for c in load_cases(ROOT / "evals/cases") if c.id in ids]
    assert len(cases) == len(ids)
    results = asyncio.run(runner.run(ctx, cases, "chain-haiku"))
    assert all(r.passed and not r.skipped for r in results), [(r.id, r.fails, r.skipped) for r in results]
    by = {r.id: r.steps[0]["tools"][0]["name"] for r in results}
    assert by["end-bare-stop-stops-the-sound"] == "stop_sound"
    assert by["end-stop-listening-is-not-stop"] == "end_conversation"

    # a scripted show_recipe, then "close it"
    recipe = {"title": "Toast", "ingredients": ["2 slices bread"], "steps": ["Toast the bread."]}

    def fake_make_llm(cfg):
        return ScriptedLLM([[LLMEvent("tool_call", tool_call={"id": "1", "name": "show_recipe", "args": recipe}),
                             LLMEvent("done")], [LLMEvent("text", text="Toast is on the screen."), LLMEvent("done")]])
    from homespeak.voice.evals.cases import parse_case
    case = parse_case({"id": "t", "steps": [
        {"text": "how do I make toast", "expect": {"screen": [{"t": "recipe", "title": "Toast"}], "screen_holds": True}},
        {"text": "stop listening", "expect": {"by_server": "end_conversation", "no_screen": ["close"],
                                              "screen_holds": True, "silent": True}},
        {"text": "okay close it", "expect": {"by_server": "close_screen", "screen": ["close"], "screen_holds": False}},
    ]}, "x.yaml")
    monkeypatch.setattr(runner, "make_llm", fake_make_llm)
    ctx.llm_mode = "live"
    (r,) = asyncio.run(runner.run(ctx, [case], "chain-haiku"))
    assert r.passed, r.fails


def test_identity_cases_parse_and_reject_bad_identities():
    """`identity:` (D65): how the server knows who is talking, for the Speaker: line the runner gives the model."""
    from homespeak.voice.evals.cases import parse_case
    c = parse_case({"id": "x", "text": "hi", "identity": {"via": "sign-in", "person": "alex"}}, "f.yaml")
    assert c.identity == {"via": "sign-in", "person": "alex"}
    for bad in ({"via": "face"}, {"via": "voice"}, {"via": "none", "who": "x"}, "voice"):
        with pytest.raises(ValueError, match="identity"):
            parse_case({"id": "x", "text": "hi", "identity": bad}, "f.yaml")
    with pytest.raises(ValueError, match="not both"):
        parse_case({"id": "x", "text": "hi", "speaker": "sam", "identity": {"via": "none"}}, "f.yaml")


def test_apply_identity_gives_the_model_the_speaker_line():
    from types import SimpleNamespace

    from homespeak.voice.brains.base import Turn
    from homespeak.voice.config import Features
    from homespeak.voice.evals.runner import apply_identity
    agent = SimpleNamespace(name="rocky", persona_path=None, persona_text="Hi {human}. {rules}", human_name="Jordan")
    cfg = SimpleNamespace(agent=lambda *a: agent, prompt_for=lambda *a, **k: "P")
    turn = Turn(id="t", device=None, tools=None, tool_ctx=None, emit=None, context="[Now: x.]")
    apply_identity(turn, {"via": "none", "person": "alex", "score": 0.48}, cfg, Features())
    assert turn.context == ("[Now: x. Speaker: not identified (a weak voice match, 0.48, not enough to tell). Jordan is "
                            "only the default name, not someone the server recognised.]")
    turn = Turn(id="t", device=None, tools=None, tool_ctx=None, emit=None, context="[Now: x.]")
    apply_identity(turn, {"via": "voice", "person": "alex"}, cfg, Features())
    assert turn.context == "[Now: x. Speaker: Alex (recognised by voice, match 0.70).]"


def test_recipe_steps_have_no_latency_budget_and_others_keep_theirs(monkeypatch, tmp_path):
    """#31 (D115): a step that shows a recipe may take longer than 2.5 s (the working cue covers it); a plain step
    still gets its soft budget check."""
    import asyncio
    import time as _time

    recipe = {"title": "Banana bread", "ingredients": ["3 bananas"], "steps": ["Bake at 350 F for an hour."]}

    class Slow:
        model = "slow"

        def __init__(self):
            self.n = 0

        async def stream(self, system, messages, tools, tool_choice=None):
            _time.sleep(0.05)
            self.n += 1
            if messages[-1].get("role") == "user" and "bread" in messages[-1]["text"]:
                yield LLMEvent("tool_call", tool_call={"id": "c1", "name": "show_recipe", "args": recipe})
            else:
                yield LLMEvent("text", text="Here's banana bread; it's on the screen.")
            yield LLMEvent("done")

    monkeypatch.setattr(runner, "make_llm", lambda cfg: Slow())
    monkeypatch.setitem(runner.LATENCY_BUDGET_S, "plain", 0.01)
    cases = [parse_case({"id": "bread", "text": "how do I make banana bread"}, "r.yaml"),
             parse_case({"id": "hello", "text": "hello there"}, "r.yaml")]
    res = asyncio.run(runner.run(_ctx(tmp_path, "record"), cases, "chain-haiku"))
    by = {r.id: r for r in res}
    assert [c["name"] for c in by["bread"].steps[0]["tools"]] == ["show_recipe"]
    assert not by["bread"].soft_fails
    assert by["hello"].soft_fails and "(plain)" in by["hello"].soft_fails[0]
