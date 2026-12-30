# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Filing a bug by voice (#160, D123): the words, what goes in the public issue and what never does, the limits,
the GitHub call (against a fake API), and the hub's whole turn: "report a bug" after a turn files an issue about
that turn and says "Filed bug 150."."""
import asyncio
import logging

import pytest
import yaml
from aiohttp import web

from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.brains.llm import ScriptedLLM
from homespeak.voice.bugreport import logring
from homespeak.voice.bugreport.phrases import bug_command, draft_answer
from homespeak.voice.bugreport.redact import env_secrets, redact
from homespeak.voice.bugreport.report import (BugReporter, BugReportsConfig, BugReportsError, build_issue,
                                              error_kind, reported_turn, ring_line, server_build)
from homespeak.voice.config import ConfigError, load_config
from homespeak.voice.devices.hub import Hub
from homespeak.voice.speech.fake import FakeTTS
from homespeak.voice.turnlog.store import TurnLog, TurnRecord

from test_chain_and_hub import DONE, connect, text, tool
from test_endings import SeqSTT, ended, say, wait_follow_up

TOKEN = "github_pat_11FAKEFAKEFAKEFAKEFAKE_notarealtokenatall0123456789"


# ------------------------------------------------------------------ the words
@pytest.mark.parametrize("said,desc", [
    ("report a bug", ""), ("Report a bug.", ""), ("file a bug", ""), ("file a bug report", ""), ("bug report", ""),
    ("can you open a bug report", ""), ("report a bug with the lights", "with the lights"), ("okay, report a bug please", ""),
    ("that was wrong, report it", ""), ("That's wrong. Report it.", ""), ("report this as a bug", ""),
    ("wrong, file a bug", ""), ("that was wrong, report it as a bug: the lights", "the lights"),
    ("hey jarvis, report a bug", ""),
    ("Report a bug: it played the wrong sound", "it played the wrong sound"),
    ("file a bug that the timer never rang", "the timer never rang"),
    ("report a bug about the lights flickering", "the lights flickering"),
    ("that was wrong. Report it, it turned on the wrong light", "it turned on the wrong light"),
])
def test_the_words_that_file_a_bug(said, desc):
    assert bug_command(said) == desc


@pytest.mark.parametrize("said", ["report the weather", "what's a bug", "tell me about the bug spray", "file my taxes",
                                  "there's a bug in the kitchen", "report that to my phone", "is that a problem",
                                  "turn on the lights", "", "what's wrong with the dishwasher",
                                  "log that I took my medication", "report it", "report that I fed the cat",
                                  "file that under work", "log it", "log an issue",
                                  "create an issue for the dentist appointment with Dr Patel on Friday",
                                  "raise an issue with the landlord about the broken heater",
                                  "log an issue: Emma has a fever of 102", "send a bug report to Sarah",
                                  "file a bug for the Henderson account", "open a bug in my work tracker"])
def test_look_alikes_go_to_the_model(said):
    assert bug_command(said) is None


@pytest.mark.parametrize("said,answer", [
    ("yes", "file"), ("Yes.", "file"), ("yes, file it", "file"), ("yeah go ahead", "file"), ("sure", "file"),
    ("file it please", "file"), ("send it", "file"), ("do it", "file"), ("yes please", "file"),
    ("no", "drop"), ("No thanks.", "drop"), ("never mind", "drop"), ("don't file it", "drop"), ("cancel", "drop"),
    ("forget it", "drop"), ("no, file it", "drop"), ("yes, no", "drop"),
    ("ok", None), ("thanks", None), ("stop", None), ("turn on the lights", None), ("yes turn on the lights", None),
    ("what time is it", None), ("yes set a timer for 5 minutes", None), ("do", None), ("", None),
    ("yes yes yes yes yes yes yes yes yes", None),
])
def test_the_answers_to_a_draft(said, answer):
    """Only a plain yes posts; any "no" word wins, and anything else is a new request (which drops the draft)."""
    assert draft_answer(said) == answer


def test_a_long_run_of_filler_is_quick():
    import time
    t0 = time.monotonic()
    for n in (20, 60, 120):
        bug_command("hey " * n + "jarvis x")
        bug_command("so, " * n + "well um " * n)
        bug_command("that was wrong, " * n)
    assert time.monotonic() - t0 < 0.5


# ------------------------------------------------------------------ redaction
def test_redact_strips_secrets_and_private_details():
    s = redact("call 555-123-4567 or (206) 555-0100, mail jo@example.com, 123 Main Street Apt 4, ip 192.168.1.20, "
               "password=hunter2hunter2 Authorization: Bearer abcdefghijklmnop1234 " + TOKEN
               + " https://ha.example/api?token=x 47.6062, -122.3321, mac aa:bb:cc:dd:ee:ff, sk-or-v1-abcdefabcdef1234")
    for leaked in ("555", "jo@", "Main Street", "192.168", "hunter2", "abcdefghijklmnop", "github_pat", "token=x",
                   "47.6062", "aa:bb", "sk-or"):
        assert leaked not in s, leaked
    assert "[phone]" in s and "[email]" in s and "[address]" in s and "[ip]" in s and "[secret]" in s


def test_redact_keeps_ordinary_words_and_numbers():
    s = "set a timer for 10 minutes; the ocean sound played at volume 3 after 1234 ms on voice-left"
    assert redact(s) == s


def test_a_secret_from_the_environment_is_stripped_whatever_it_looks_like():
    known = env_secrets({"HA_TOKEN": "plainwordsecret", "LOG_LEVEL": "INFO"})
    assert known == ["plainwordsecret"]
    assert "plainwordsecret" not in redact("connecting with plainwordsecret now", known)


# ------------------------------------------------------------------ config
def test_config_defaults_and_checks():
    c = BugReportsConfig.parse(None)
    assert c.enabled and c.repo == "TaskTask/homespeak" and c.labels == ["bug", "voice-assistant"]
    assert c.transcripts == "private" and c.per_hour == 4 and c.dedupe_minutes == 5
    assert not BugReportsConfig.parse(False).enabled
    c = BugReportsConfig.parse({"transcripts": "redacted", "labels": "bug, voice", "per_hour": 2})
    assert c.transcripts == "redacted" and c.labels == ["bug", "voice"] and c.per_hour == 2
    for bad in ({"transcripts": "all"}, {"repo": "not a repo"}, {"per_hour": 1000}, {"tokens": "x"}, "yes"):
        with pytest.raises(BugReportsError):
            BugReportsConfig.parse(bad)


def test_voice_yaml_takes_bug_reports(tmp_path):
    p = tmp_path / "voice.yaml"
    p.write_text("brain: t\nbrains: {t: {kind: text}}\nbug_reports: {transcripts: redacted}\n")
    assert load_config(p, env={}).bug_reports.transcripts == "redacted"
    p.write_text("brain: t\nbrains: {t: {kind: text}}\nbug_reports: {transcripts: everything}\n")
    with pytest.raises(ConfigError):
        load_config(p, env={})


def test_server_build_is_the_image_tag():
    assert server_build({"HOMESPEAK_BUILD": "sha-056bd14"}).startswith("sha-056bd14 (")
    assert server_build({}) and "sha" not in server_build({})


# ------------------------------------------------------------------ the issue
def prior_turn(**kw):
    base = dict(id="20261223-101500-aaaaaa", started_at=1_766_513_700.0, device="voice-left", room="bedroom",
                brain="chain", status="ok", fw="satellite1-056bd14", session="s-1",
                heard="call my sister at 555-123-4567 about dinner at 12 Elm Street",
                reply="Your 3 pm dentist appointment with Dr. Who is tomorrow.",
                tool_calls=[{"id": "c1", "name": "calendar_events", "args": {"day": "tomorrow"}, "ms": 412,
                             "result": {"events": [{"title": "Dentist with Dr. Who", "where": "12 Elm Street"}]}},
                            {"id": "c2", "name": "play_sound", "args": {"sound": "ocean"}, "ms": 30,
                             "result": {"error": "no such sound at 10.0.0.5"}}],
                latency={"end_of_speech_to_audio": 1840.2}, cost_usd=0.0123)
    base.update(kw)
    return TurnRecord(**base)


def issue(cfg=None, prior=None, desc="", lines=()):
    return build_issue(cfg=cfg or BugReportsConfig(), desc=desc, device="voice-left", device_name="satellite1",
                       room="bedroom", fw="satellite1-056bd14", tz="America/Los_Angeles",
                       now=1_766_513_760.0, current=TurnRecord(id="20261223-101600-bbbbbb", started_at=1_766_513_760),
                       prior=prior if prior is not None else prior_turn(), log_lines=list(lines),
                       build="sha-1234567 (0.1.0)")


def test_the_public_issue_has_no_transcript_tool_results_or_calendar_text():
    title, body = issue(lines=[ring_line(1_766_513_701.0, "INFO", "homespeak.hub", "voice-left: heard 'call my sister'",
                                         "%s: heard %r"),
                               ring_line(1_766_513_702.0, "WARNING", "aiohttp", "token=" + TOKEN, "token=" + TOKEN),
                               ring_line(1_766_513_703.0, "INFO", "homespeak.hub", "voice-left: Reminder: call Sam",
                                         "%s: %s")])
    for private in ("sister", "555", "Elm", "dentist", "Dentist", "Dr. Who", "tomorrow", "10.0.0.5", TOKEN,
                    "github_pat"):
        assert private not in body and private not in title, private
    assert "Filed by voice" in body
    assert "`voice-left` (satellite1)" in body and "| Room | bedroom |" in body
    assert "satellite1-056bd14" in body and "sha-1234567" in body
    assert "PST" in body and "UTC" in body                                   # the house's time and UTC
    assert "`calendar_events` 412 ms: ok" in body and "`play_sound` 30 ms: error\n" in body     # no error text
    assert "end_of_speech_to_audio 1840 ms" in body and "$0.0123" in body
    assert "Server log (3 log calls, without their values)" in body and "[secret]" in body
    assert "homespeak.hub: %s: heard %r" in body and "Sam" not in body          # the format strings, not the values
    assert "20261223-101600-bbbbbb" in body and "Conversations page" in body and "No audio" in body
    assert title.startswith("Voice: bug reported on voice-left")


def test_a_spoken_description_stays_private_by_default():
    title, body = issue(desc="Emma has a fever, it called Dr Patel instead of playing the ocean")
    assert "Emma" not in title + body and "Patel" not in title + body
    assert title.startswith("Voice: bug reported on voice-left") and "description was given" in body


def test_a_spoken_description_is_the_title_with_transcripts_redacted():
    title, body = issue(cfg=BugReportsConfig(transcripts="redacted"),
                        desc="it called 555-123-4567 instead of playing the ocean")
    assert title == "Voice: It called [phone] instead of playing the ocean"
    assert "> it called [phone] instead" in body


def test_spoken_text_cant_mention_link_or_cross_reference():
    _, body = issue(cfg=BugReportsConfig(transcripts="redacted"),
                    desc="ping @octocat see #1 and ![x](https://evil.example/p.png) <img src=x> | col")
    quote = next(line for line in body.splitlines() if line.startswith("> "))
    assert "@octocat" not in quote and "#1" not in quote and "](" not in quote and "\\<img" in quote
    assert "@\u200boctocat" in quote and "\\|" in quote
    _, body = issue(prior=prior_turn(heard="hi @octocat"), cfg=BugReportsConfig(transcripts="redacted"))
    assert "@octocat" not in body


def test_ssn_and_card_numbers_are_redacted():
    s = redact("my SSN is 123-45-6789, card 4111 1111 1111 1111")
    assert "6789" not in s and "4111" not in s


def test_redacted_transcripts_when_the_house_says_so():
    _, body = issue(cfg=BugReportsConfig(transcripts="redacted"),
                    lines=[ring_line(1_766_513_701.0, "INFO", "homespeak.hub", "voice-left: lamp off", "%s: %s")])
    assert "Heard: call my sister at [phone] about dinner at [address]" in body
    assert "Said:" in body and "Dentist with" not in body                      # tool results never go
    assert "`play_sound` 30 ms: error\n" in body and "Server log (1 lines)" in body   # its text is a result
    assert "homespeak.hub: voice-left: lamp off" in body


def test_an_error_is_only_its_kind_by_default():
    assert error_kind("RuntimeError: couldn't reach Sam's phone") == "RuntimeError"
    assert error_kind("cancelled") == "cancelled" and error_kind("no such light: Sam's lamp") == "error"
    _, body = issue(prior=prior_turn(error="TimeoutError: calendar 'Sam private' timed out"))
    assert "- Error: TimeoutError" in body and "Sam" not in body
    _, body = issue(prior=prior_turn(error="E: " + "x" * 290 + " 555-123-4567"), cfg=BugReportsConfig(transcripts="redacted"))
    assert "555" not in body                                    # cleaned before it is cut, not after


def test_no_earlier_turn():
    title, body = build_issue(cfg=BugReportsConfig(), desc="", device="voice-left", device_name="", room="bedroom",
                              fw="", tz="UTC", now=1000.0, current=TurnRecord(id="t9", started_at=1000.0), prior=None,
                              log_lines=[])
    assert "no earlier turn" in title and "none found" in body


def test_the_reported_turn_skips_what_isnt_one():
    log = TurnLog(None)
    log.save(prior_turn(id="t1", started_at=100.0))
    log.save(TurnRecord(id="t2", started_at=110.0, device="voice-left", status="ok",
                        tool_calls=[{"name": "report_bug", "result": {"ok": True}}]))       # an earlier report
    log.save(TurnRecord(id="t3", started_at=120.0, device="voice-left", status="no_speech"))
    log.save(TurnRecord(id="t4", started_at=125.0, device="voice-right", status="ok"))       # another device
    log.save(TurnRecord(id="t5", started_at=130.0, device="voice-left", status="in_progress"))  # this one
    assert reported_turn(log, "voice-left", "t5", 140.0).id == "t1"
    assert reported_turn(log, "voice-left", "t5", 100.0 + 7 * 3600) is None                 # too long ago


# ------------------------------------------------------------------ filing, against a fake GitHub
@pytest.fixture
async def github(aiohttp_server):
    seen: list[dict] = []
    state = {"next": 150, "status": 201, "reject_labels": False}

    async def create(req: web.Request) -> web.Response:
        body = await req.json()
        seen.append({"path": req.path, "auth": req.headers.get("Authorization"), **body})
        if state["status"] != 201:
            return web.json_response({"message": "Bad credentials"}, status=state["status"])
        if state["reject_labels"] and body.get("labels"):
            return web.json_response({"message": "Validation Failed"}, status=422)
        n = state["next"]
        state["next"] += 1
        return web.json_response({"number": n, "html_url": f"https://github.com/TaskTask/homespeak/issues/{n}"},
                                 status=201)

    app = web.Application()
    app.router.add_post("/repos/{owner}/{repo}/issues", create)
    srv = await aiohttp_server(app)
    srv.seen, srv.state = seen, state
    return srv


def reporter(github, cfg=None, env=None, now=None, log=None, ring=None):
    log = log or TurnLog(None)
    clock = now or {"t": 1_766_513_760.0}
    return BugReporter(lambda: cfg or BugReportsConfig(), log, logs=ring,
                       env={"GITHUB_ISSUES_TOKEN": TOKEN} if env is None else env,
                       api=str(github.make_url("")), now=lambda: clock["t"], build="sha-test"), log, clock


async def draft(r, desc="", current="cur", device="voice-left"):
    return await r.draft(desc=desc, device=device, device_name="", room="bedroom", fw="fw1",
                         tz="America/Los_Angeles", current=TurnRecord(id=current, started_at=0))


async def file(r, desc="", current="cur"):
    """"report a bug", then "yes": the draft's answer when it isn't a draft (not set up, a duplicate, limited)."""
    d = await draft(r, desc, current)
    if not d.result.get("draft"):
        return d
    return await r.confirm(device="voice-left")


async def test_files_an_issue_with_labels_and_says_its_number(github):
    r, log, clock = reporter(github)
    log.save(prior_turn(started_at=clock["t"] - 30))
    f = await file(r, "it played the wrong sound")
    assert f.result["title"] == github.seen[0]["title"]
    assert f.say == "Filed bug 150."
    assert f.result["ok"] and f.result["number"] == 150
    assert f.result["url"] == "https://github.com/TaskTask/homespeak/issues/150"
    assert f.result["reported_turn"] == "20261223-101500-aaaaaa"
    sent = github.seen[0]
    assert sent["path"] == "/repos/TaskTask/homespeak/issues" and sent["auth"] == f"Bearer {TOKEN}"
    assert sent["labels"] == ["bug", "voice-assistant"] and sent["title"].startswith("Voice: bug reported on")
    assert "sister" not in sent["body"] and TOKEN not in sent["body"] and "wrong sound" not in sent["body"]


async def test_the_same_turn_twice_is_one_issue_and_a_loop_is_limited(github):
    r, log, clock = reporter(github, cfg=BugReportsConfig(per_hour=2))
    log.save(prior_turn(started_at=clock["t"] - 30))
    assert (await file(r)).say == "Filed bug 150."
    again = await file(r)
    assert again.say == "Already filed as bug 150." and again.result["duplicate"] and len(github.seen) == 1
    assert (await file(r, "the lights")).result.get("duplicate")       # the same turn, other words: same issue
    log.save(prior_turn(id="t-other", started_at=clock["t"] - 10))
    assert (await file(r, "the lights")).say == "Filed bug 151."       # another turn
    assert (await file(r, "The lights")).result.get("duplicate")       # same words: same issue
    log.save(prior_turn(id="t-third", started_at=clock["t"] - 5))
    limited = await file(r, "something else")
    assert limited.result.get("limited") and "Too many" in limited.say and len(github.seen) == 2
    clock["t"] += 3700                                       # an hour on: allowed again, and no longer a duplicate
    assert (await file(r)).say == "Filed bug 152."


async def test_a_report_cut_short_still_counts_and_files_once(github):
    r, log, clock = reporter(github, cfg=BugReportsConfig(per_hour=1))
    log.save(prior_turn(started_at=clock["t"] - 30))
    t = asyncio.ensure_future(file(r))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    t.cancel()                                     # a barge-in while GitHub is answering
    with pytest.raises(asyncio.CancelledError):
        await t
    for _ in range(50):
        if github.seen and r.filed and r.filed[-1]["state"] != "pending":
            break
        await asyncio.sleep(0.02)
    assert len(github.seen) == 1 and r.filed[-1]["state"] == "filed"       # the call went on to the end
    again = await file(r)
    assert again.say == "Already filed as bug 150." and len(github.seen) == 1


async def test_failed_attempts_count_toward_the_limit(github):
    github.state["status"] = 500
    r, log, clock = reporter(github, cfg=BugReportsConfig(per_hour=2))
    for i in range(3):
        log.save(prior_turn(id=f"t{i}", started_at=clock["t"] - 30 + i))
        f = await file(r, f"try {i}")
    assert f.result.get("limited") and len(github.seen) == 2


async def test_a_burst_of_yeses_files_one(github):
    r, log, clock = reporter(github)
    log.save(prior_turn(started_at=clock["t"] - 30))
    await draft(r)
    out = await asyncio.gather(*(r.confirm(device="voice-left") for _ in range(5)))
    assert len(github.seen) == 1 and sum(bool(f.result.get("no_draft")) for f in out) == 4
    assert (await file(r)).say == "Already filed as bug 150."                 # and a new report of it: a duplicate


# ------------------------------------------------------------------ the draft and its answer (D145)
async def test_a_draft_posts_nothing_until_yes(github):
    r, log, clock = reporter(github)
    log.save(prior_turn(id="t1", started_at=clock["t"] - 30))
    d = await draft(r, "it played rain")
    assert d.say == "I've drafted a bug report about the last turn. Should I file it on GitHub?"
    assert d.result["draft"] and d.result["reported_turn"] == "t1" and not github.seen and not r.filed
    assert d.result["title"].startswith("Voice: bug reported on voice-left") and "`t1`" in d.result["body"]
    assert TOKEN not in str(d.result)
    f = await r.confirm(device="voice-left")
    assert f.say == "Filed bug 150." and f.result["draft_turn"] == "cur" and f.result["reported_turn"] == "t1"
    # what was posted is the draft as it was shown, not a new one
    assert [(s["title"], s["body"]) for s in github.seen] == [(d.result["title"], d.result["body"])]
    again = await r.confirm(device="voice-left")
    assert again.result == {"ok": False, "no_draft": True} and len(github.seen) == 1     # one yes, one issue


async def test_no_drops_the_draft_and_nothing_is_posted(github):
    r, log, clock = reporter(github)
    log.save(prior_turn(started_at=clock["t"] - 30))
    await draft(r)
    c = r.cancel("voice-left")
    assert c.say == "OK, I won't file it." and c.result["dropped"] and r.waiting("voice-left") is None
    assert (await r.confirm(device="voice-left")).result.get("no_draft") and not github.seen
    assert r.cancel("voice-left").result == {"ok": True, "dropped": False}


async def test_a_draft_expires_and_is_per_device(github):
    r, log, clock = reporter(github)
    log.save(prior_turn(started_at=clock["t"] - 30))
    await draft(r)
    assert (await r.confirm(device="voice-right")).result.get("no_draft")        # another device's yes: not this
    assert r.waiting("voice-left") is not None
    clock["t"] += 181
    assert r.waiting("voice-left") is None
    assert (await r.confirm(device="voice-left")).result.get("no_draft") and not github.seen


async def test_a_draft_is_refused_early_when_filed_or_limited(github):
    r, log, clock = reporter(github, cfg=BugReportsConfig(per_hour=1))
    log.save(prior_turn(started_at=clock["t"] - 30))
    assert (await file(r)).say == "Filed bug 150."
    d = await draft(r)                                     # the same turn: no draft, the issue already filed
    assert d.say == "Already filed as bug 150." and not d.result.get("draft") and r.waiting("voice-left") is None
    log.save(prior_turn(id="t-other", started_at=clock["t"] - 10))
    d = await draft(r)
    assert d.result.get("limited") and r.waiting("voice-left") is None and len(github.seen) == 1


async def test_the_limits_are_checked_again_at_yes(github):
    r, log, clock = reporter(github, cfg=BugReportsConfig(per_hour=1))
    log.save(prior_turn(started_at=clock["t"] - 30))
    await draft(r, device="voice-left")
    log.save(prior_turn(id="t-right", device="voice-right", started_at=clock["t"] - 20))
    await draft(r, current="cur-r", device="voice-right")
    assert (await r.confirm(device="voice-right")).say == "Filed bug 150."
    late = await r.confirm(device="voice-left")
    assert late.result.get("limited") and len(github.seen) == 1


async def test_a_token_removed_before_yes_posts_nothing(github):
    r, log, clock = reporter(github)
    await draft(r)
    r.env = {}
    assert (await r.confirm(device="voice-left")).result.get("not_set_up") and not github.seen


async def test_not_set_up_off_and_github_errors(github):
    r, _, _ = reporter(github, env={})
    f = await file(r)
    assert f.result == {"ok": False, "not_set_up": True} and not github.seen
    assert f.say == "Bug reports aren't set up yet. Add GitHub under Settings, Integrations."
    r, _, _ = reporter(github, cfg=BugReportsConfig(enabled=False))
    assert (await file(r)).result == {"ok": False, "off": True}
    github.state["status"] = 401
    r, _, _ = reporter(github)
    f = await file(r)
    assert f.say == "I couldn't file that bug." and f.result["error"] == "GitHub said 401: Bad credentials"
    assert TOKEN not in str(f.result)


async def test_a_missing_label_still_files(github):
    github.state["reject_labels"] = True
    r, _, _ = reporter(github)
    assert (await file(r)).say == "Filed bug 150."
    assert [s["labels"] for s in github.seen] == [["bug", "voice-assistant"], []]


async def test_log_lines_around_the_turn_go_cleaned(github):
    ring = logring.LogRing(100)
    lg = logging.getLogger("homespeak.test.bugs")
    lg.addHandler(ring)
    lg.setLevel(logging.INFO)
    try:
        lg.info("before anything")
        r, log, clock = reporter(github, ring=ring, now={"t": __import__("time").time()})
        log.save(prior_turn(started_at=clock["t"] - 5))
        lg.warning("voice-left: HA call failed with token %s from 192.168.1.9", TOKEN)
        clock["t"] = __import__("time").time() + 0.01
        f = await file(r)
    finally:
        lg.removeHandler(ring)
    body = github.seen[0]["body"]
    assert "HA call failed with token %s from [ip]" in body and TOKEN not in body
    # the private copy (turn log only) keeps the address but never the token
    assert any("192.168.1.9" in x and TOKEN not in x for x in f.result["log"])


# ------------------------------------------------------------------ the hub: a whole turn
@pytest.fixture
def make_hub(cfg, services, toolset):
    def make(responses, texts, reporter=None):
        llm = ScriptedLLM(responses)
        brain = ChainBrain("test", "S", llm, SeqSTT(texts), FakeTTS())
        hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
        hub.llm = llm
        hub.bugs = reporter
        return hub
    return make


async def test_report_a_bug_drafts_it_and_yes_files_it(make_hub, github):
    hub = make_hub([[tool("play_sound", {"sound": "rain"}), DONE], [text("Playing rain."), DONE]],
                   ["play the ocean sound", "report a bug: it played rain, not the ocean", "yes, file it"])
    hub.bugs, _, _ = reporter(github, log=hub.turnlog, now={"t": __import__("time").time() + 1})
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    await say(hub, sat)
    await wait_follow_up(sat)                                 # the draft asks, and listens for the answer
    assert not github.seen and hub.bugs.waiting(sat.name) is not None
    await say(hub, sat)
    await ended(hub)
    assert len(hub.llm.requests) == 2                         # the model never heard "report a bug" or "yes"
    first, drafted, filed = hub.turnlog.recent(3)[::-1]
    assert drafted.heard.startswith("report a bug") and "Should I file it on GitHub?" in drafted.reply
    call = drafted.tool_calls[0]
    assert call["name"] == "report_bug" and call["args"] == {"description": "it played rain, not the ocean"}
    assert call["result"]["draft"] and call["result"]["reported_turn"] == first.id
    assert filed.reply == "Filed bug 150." and filed.tool_calls[0]["name"] == "file_bug"
    assert filed.tool_calls[0]["result"]["url"].endswith("/issues/150")
    assert filed.tool_calls[0]["result"]["draft_turn"] == drafted.id
    assert "speaking" in link.types() and link.audio          # said aloud
    sent = github.seen[0]
    assert sent["title"].startswith("Voice: bug reported on voice-left") and f"`{first.id}`" in sent["body"]
    assert (sent["title"], sent["body"]) == (call["result"]["title"], call["result"]["body"])
    assert "rain, not the ocean" not in sent["body"]            # the description stays private by default
    assert "`play_sound`" in sent["body"] and "play the ocean sound" not in sent["body"]
    assert sat.turn is None                                   # the conversation ends with it


async def test_no_after_the_draft_posts_nothing(make_hub, github):
    hub = make_hub([[text("Hi."), DONE]], ["hello", "report a bug", "no, never mind"])
    hub.bugs, _, _ = reporter(github, log=hub.turnlog, now={"t": __import__("time").time() + 1})
    sat, _ = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    for _ in range(2):
        await say(hub, sat)
        await wait_follow_up(sat)
    await say(hub, sat)
    await ended(hub)
    rec = hub.turnlog.recent(1)[0]
    assert rec.reply == "OK, I won't file it." and rec.tool_calls[0]["name"] == "cancel_bug"
    assert not github.seen and hub.bugs.waiting(sat.name) is None and len(hub.llm.requests) == 1


async def test_anything_else_after_the_draft_drops_it_so_a_later_yes_cant_post(make_hub, github):
    hub = make_hub([[text("It's ten thirty."), DONE], [text("Yes what?"), DONE]],
                   ["report a bug", "what time is it", "yes"])
    hub.bugs, _, _ = reporter(github, log=hub.turnlog, now={"t": __import__("time").time() + 1})
    sat, _ = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    await say(hub, sat)                                       # a new request: the model's, and the draft goes
    await wait_follow_up(sat)
    assert hub.bugs.waiting(sat.name) is None
    await say(hub, sat)                                       # "yes" now is the model's too
    await wait_follow_up(sat)
    assert len(hub.llm.requests) == 2 and not github.seen
    await hub.cancel_turn(sat)


@pytest.mark.parametrize("said", ["okay yes", "cancel"])
async def test_while_a_timer_rings_the_words_are_the_rings_not_the_drafts(make_hub, github, services, said):
    """Grok on #227: "okay yes" and "cancel" stop a ring; with a draft waiting they stop it, and post nothing."""
    hub = make_hub([], ["report a bug", said])
    hub.bugs, _, _ = reporter(github, log=hub.turnlog, now={"t": __import__("time").time() + 1})
    sat, _ = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    assert hub.bugs.waiting(sat.name) is not None
    t = await services.timers.add("voice-left", 60, "tea")
    services.timers.now.t += 60
    await hub.satellite_message(sat, {"t": "timer.rang", "id": t.id})
    await say(hub, sat)
    await ended(hub)
    assert services.timers.list() == []                       # stopped
    assert hub.turnlog.recent(1)[0].tool_calls[0]["name"] == "stop_timer_alert"
    assert not github.seen and hub.bugs.waiting(sat.name) is None and hub.llm.requests == []


async def test_without_a_reporter_the_words_go_to_the_model(make_hub):
    hub = make_hub([[text("I can't do that."), DONE]], ["report a bug"])
    sat, _ = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    assert len(hub.llm.requests) == 1
    await hub.cancel_turn(sat)


def test_log_lines_lose_what_was_said_anywhere():
    from homespeak.voice.bugreport.report import public_line, turn_texts
    texts = turn_texts([TurnRecord(id="a", started_at=1, reply="Reminder: pick up Sam's prescription."),
                        TurnRecord(id="b", started_at=2, heard="what's on my calendar",
                                   tool_calls=[{"name": "web_search", "args": {"query": "dentist near me"},
                                                "result": {"answer": "Dr. Who at 12 Elm Street"}}])])
    assert public_line("voice-right: Reminder: pick up Sam's prescription.", texts, []) == "voice-right: [said]"
    assert "dentist" not in public_line("web search 'dentist near me' failed", texts, [])
    assert "Elm" not in public_line("got Dr. Who at 12 Elm Street", texts, [])
    assert public_line("search 'two words' and \"other words here\" or 'sam'", [], []) \
        == "search '[text]' and \"[text]\" or '[text]'"


def test_another_librarys_preformatted_line_is_withheld():
    ring = logring.LogRing(10)
    lg = logging.getLogger("aiohttp.access")
    lg.addHandler(ring)
    try:
        lg.warning('10.0.0.5 "GET /api/turns?q=pick+up+Sarah HTTP/1.1" 200')
        logging.getLogger("homespeak.x").addHandler(ring)
        logging.getLogger("homespeak.x").warning("%s: lamp %s", "voice-left", "off")
    finally:
        lg.removeHandler(ring)
        logging.getLogger("homespeak.x").removeHandler(ring)
    (_, _, _, msg, template), (_, _, _, _, ours) = ring.between(0, 1e12)
    assert "Sarah" in msg and template == "(message withheld)" and ours == "%s: lamp %s"


async def test_with_bug_reports_off_the_words_go_to_the_model(make_hub, github):
    hub = make_hub([[text("OK."), DONE]], ["report a bug"])
    hub.bugs, _, _ = reporter(github, cfg=BugReportsConfig(enabled=False), log=hub.turnlog)
    sat, _ = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await say(hub, sat)
    await wait_follow_up(sat)
    assert len(hub.llm.requests) == 1 and not github.seen
    await hub.cancel_turn(sat)


def test_a_turns_text_with_a_phone_number_or_address_still_comes_out():
    from homespeak.voice.bugreport.report import public_line, turn_texts
    texts = turn_texts([TurnRecord(id="a", started_at=1, tool_calls=[
        {"name": "send_to_phone", "args": {"message": "call Sam at 555-123-4567"},
         "result": {"to": "dinner at 12 Elm Street with Pat"}}])])
    for line in ("sent call Sam at 555-123-4567 now", "route: dinner at 12 Elm Street with Pat"):
        out = public_line(line, texts, [])
        assert "Sam" not in out and "Pat" not in out and "[said]" in out, out


# ------------------------------------------------------------------ the Test button's check (creates nothing)
@pytest.fixture
async def gh_check(aiohttp_server):
    """A fake GitHub that answers like the real one: 401 to an unknown token, 404 to a repository it can't see, and
    an issue with no title 422 only when the token may write issues (403 when it may only read)."""
    state = {"tokens": {TOKEN: "write"}, "has_issues": True, "posts": []}

    def who(req):
        return state["tokens"].get((req.headers.get("Authorization") or "").removeprefix("Bearer "))

    async def repo(req):
        if who(req) is None:
            return web.json_response({"message": "Bad credentials"}, status=401)
        if who(req) == "none":
            return web.json_response({"message": "Not Found"}, status=404)
        return web.json_response({"full_name": "TaskTask/homespeak", "has_issues": state["has_issues"]},
                                 headers={"github-authentication-token-expiration": "2027-06-01 08:00:00 UTC"})

    async def issues(req):
        state["posts"].append(await req.json())
        if who(req) is None:
            return web.json_response({"message": "Bad credentials"}, status=401)
        if who(req) != "write":
            return web.json_response({"message": "Resource not accessible by personal access token"}, status=403)
        return web.json_response({"message": "Invalid request. \"title\" wasn't supplied."}, status=422)

    app = web.Application()
    app.router.add_get("/repos/{owner}/{repo}", repo)
    app.router.add_post("/repos/{owner}/{repo}/issues", issues)
    srv = await aiohttp_server(app)
    srv.state = state
    return srv


async def test_check_access_proves_issue_writes_without_filing_one(gh_check):
    from homespeak.voice.bugreport.github import AccessError, check_access
    api = str(gh_check.make_url(""))
    assert await check_access(TOKEN, "TaskTask/homespeak", api=api) == "2027-06-01"
    assert gh_check.state["posts"] == [{}]                  # no title: nothing could be made
    gh_check.state["tokens"] = {"read-only": "read", "elsewhere": "none"}
    for token, kind in ((TOKEN, "rejected"), ("read-only", "no_access"), ("elsewhere", "no_access"), ("", "rejected")):
        with pytest.raises(AccessError) as e:
            await check_access(token, "TaskTask/homespeak", api=api)
        assert e.value.kind == kind and TOKEN not in str(e.value)
    gh_check.state["tokens"] = {TOKEN: "write"}
    gh_check.state["has_issues"] = False
    with pytest.raises(AccessError, match="issues are turned off"):
        await check_access(TOKEN, "TaskTask/homespeak", api=api)
    with pytest.raises(AccessError) as e:
        await check_access(TOKEN, "TaskTask/homespeak", api="http://127.0.0.1:9", timeout_s=2)
    assert e.value.kind == "unreachable"


async def test_the_token_is_read_from_the_store_at_each_report(github, tmp_path):
    """Saved or removed under Settings > Integrations, it counts at the next report: no restart."""
    store = tmp_path / "secrets.yaml"
    r = BugReporter(lambda: BugReportsConfig(), TurnLog(None), env={}, api=str(github.make_url("")),
                    now=lambda: 1_766_513_760.0, build="sha-test", secrets=store)
    assert not r.configured() and (await file(r)).result.get("not_set_up") and not github.seen
    store.write_text(yaml.safe_dump({"GITHUB_ISSUES_TOKEN": TOKEN}))
    assert r.configured()
    f = await file(r, current="cur2")
    assert f.say == "Filed bug 150." and github.seen[-1]["auth"] == f"Bearer {TOKEN}"
    assert TOKEN not in repr(r) and TOKEN not in str(f.result)
    store.write_text(yaml.safe_dump({}))
    assert not r.configured() and (await file(r, current="cur3")).result.get("not_set_up")
    # the server's own environment wins over the store
    r.env = {"GITHUB_ISSUES_TOKEN": "from-the-environment"}
    store.write_text(yaml.safe_dump({"GITHUB_ISSUES_TOKEN": TOKEN}))
    assert r.token() == "from-the-environment"
