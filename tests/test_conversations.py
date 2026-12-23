# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Conversations in the turn log (item 270): every turn has a session and is written as it goes, the follow-up
history survives a restart, timers and reminders keep a history, and the page reads it all (behind sign-in)."""
import asyncio
import base64
import json
import time
from types import SimpleNamespace

import pytest

from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.devices import hub as hub_mod
from homespeak.voice.devices.hub import Hub
from homespeak.voice.reminders.store import ReminderStore
from homespeak.voice.speech.fake import FakeSTT, FakeTTS
from homespeak.voice.timers.store import TimerStore
from homespeak.voice.turnlog.store import TurnLog, TurnRecord
from homespeak.voice.webchat import WebChat
from test_chain_and_hub import DONE, PausedLLM, ScriptedLLM, connect, feed, speech_frame, text


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


# ---------------------------------------------------------------- timer and reminder history
async def test_timers_keep_a_history_of_what_happened():
    clock = Clock()
    seen = []
    store = TimerStore(now=clock)
    store.on_history = seen.append
    pasta = await store.add("voice-left", 60, "pasta")
    await store.extend(pasta.id, 30)
    tea = await store.add("voice-left", 120, "tea")
    await store.cancel(tea.id)
    clock.t += 91
    await store.fire_due()
    again = await store.extend(pasta.id, 60)          # +1 min on a ringing timer: a new one
    clock.t += 61
    await store.fire_due()
    await store.dismiss("voice-left")
    alarm = await store.add("voice-left", 10, kind="alarm", clock="6:30 AM")
    clock.t += 10
    await store.fire_due()
    clock.t += 3600                                    # nobody stopped it
    await store.fire_due()
    got = [(e["item"], e["event"]) for e in seen]
    assert got == [(pasta.id, "created"), (pasta.id, "extended"), (tea.id, "created"), (tea.id, "cancelled"),
                   (pasta.id, "rang"), (pasta.id, "extended"), (again.id, "created"), (again.id, "rang"),
                   (again.id, "stopped"), (alarm.id, "created"), (alarm.id, "rang"), (alarm.id, "expired")]
    assert seen[0]["kind"] == "timer" and seen[0]["name"] == "pasta timer" and seen[0]["device"] == "voice-left"
    assert seen[1]["detail"]["added_s"] == 30 and seen[-1]["kind"] == "alarm"

    def broken(ev):
        raise RuntimeError("disk full")
    store.on_history = broken
    assert await store.add("voice-left", 5)               # a broken history never stops a timer


async def test_reminders_keep_a_history_of_what_happened():
    clock = Clock()
    seen = []
    store = ReminderStore(now=clock)
    store.on_history = seen.append
    bins = await store.add("voice-left", "take out the bins", clock.t + 60, "7 PM")
    await store.update(bins.id, text="take out the recycling")
    gone = await store.add("voice-left", "call back", clock.t + 30, "6 PM")
    await store.delete([gone.id])
    late = await store.add("voice-right", "water plants", clock.t - 7 * 3600, "noon")

    async def due(device, rs):
        return True
    store.on_due = due
    clock.t += 61
    await store.fire_due()
    assert [(e["item"], e["event"]) for e in seen] == [
        (bins.id, "created"), (bins.id, "edited"), (gone.id, "created"), (gone.id, "deleted"),
        (late.id, "created"), (late.id, "dropped"), (bins.id, "spoken")]
    assert seen[1]["name"] == "take out the recycling" and seen[0]["kind"] == "reminder"


# ---------------------------------------------------------------- the hub
@pytest.fixture
def make_hub(cfg, services, toolset, tmp_path):
    def make(responses, path=None, llm=None):
        llm = llm or ScriptedLLM(responses)
        brains = {"test": ChainBrain("test", "S", llm, FakeSTT("turn off my lamp"), FakeTTS())}
        hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(path))
        hub.llm = llm
        return hub
    return make


def watch_saves(log):
    """Every write of the turn log: (id, status, heard) as it was saved."""
    saves = []
    real = log.save

    def save(rec, *a, **kw):
        real(rec, *a, **kw)
        saves.append((rec.id, rec.status, rec.heard))
    log.save = save
    return saves


async def _talk(hub, sat):
    await feed(hub, sat, [speech_frame()] * 12)
    sat.turn.queue.put_nowait(None)


async def _until(cond, timeout=3.0):
    for _ in range(int(timeout / 0.01)):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


async def test_an_exchange_is_logged_from_its_start_and_its_follow_ups_share_a_session(make_hub, services):
    hub = make_hub([[text("Which lamp?"), DONE], [text("Okay."), DONE], [text("Again."), DONE]])
    saves = watch_saves(hub.turnlog)
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    await _talk(hub, sat)
    await _until(lambda: sat.turn and sat.turn.phase == "follow_up")
    first = saves[0][0]
    assert saves[0] == (first, "in_progress", "")                   # written before anything was heard
    assert (first, "in_progress", "turn off my lamp") in saves      # and again once it was
    hub.turn_done.clear()
    await _talk(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    turns = hub.turnlog.recent(5)
    assert [t.status for t in turns] == ["ok", "ok"] and turns[0].session == turns[1].session
    assert turns[0].session == hub.convs["voice-left"].session
    # past the history window, the next conversation is a new session
    hub.convs["voice-left"].last -= hub_mod.HISTORY_KEEP_S + 1
    hub.turn_done.clear()
    await hub.start_turn(sat, tap=True)
    await _talk(hub, sat)
    await _until(lambda: len(hub.turnlog.recent(5)) == 3 and hub.turnlog.recent(1)[0].status != "in_progress")
    assert hub.turnlog.recent(1)[0].session != turns[0].session


async def test_a_disconnect_mid_turn_says_why_it_ended(make_hub):
    llm = PausedLLM([[text("This takes a while."), DONE]], {(0, 0): 5.0})
    hub = make_hub(None, llm=llm)
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    await _talk(hub, sat)
    await _until(lambda: hub.turnlog.recent(1) and hub.turnlog.recent(1)[0].heard)
    assert hub.turnlog.recent(1)[0].status == "in_progress"
    await hub.satellite_disconnected(sat)
    await _until(lambda: hub.turnlog.recent(1)[0].status != "in_progress")
    rec = hub.turnlog.recent(1)[0]
    assert rec.status == "ended" and rec.ended == "disconnected" and rec.error == "cancelled"


async def test_a_quiet_wake_and_an_announcement_get_a_session(make_hub, services, cfg):
    hub = make_hub([])
    sat, link = await connect(hub)
    await hub.speak_unprompted(sat, "Reminder: bins.")
    rec = hub.turnlog.recent(1)[0]
    assert rec.status == "announce" and rec.session == hub.convs["voice-left"].session


async def test_a_conversation_resumes_after_a_restart(make_hub, tmp_path):
    path = tmp_path / "turns.sqlite"
    hub = make_hub([[text("Which lamp?"), DONE]], path=path)
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    await _talk(hub, sat)
    await _until(lambda: hub.turnlog.recent(1) and hub.turnlog.recent(1)[0].status == "ok")
    before = hub.convs["voice-left"]
    assert before.history
    # the server restarts: a new hub on the same turn log picks the conversation up
    hub2 = make_hub([[text("The left one, then."), DONE]], path=path)
    dc = hub2._conversation("voice-left")
    assert dc.session == before.session and dc.history == json.loads(json.dumps(before.history))
    assert time.monotonic() - dc.last < hub_mod.HISTORY_KEEP_S
    # one that went quiet longer than the window is not resumed
    hub2.turnlog.db.execute("UPDATE conversations SET last_at = last_at - 120")
    hub2.turnlog.db.commit()
    hub3 = make_hub([], path=path)
    assert hub3._conversation("voice-left").history == []


async def test_the_hub_records_the_timer_history(make_hub, services):
    hub = make_hub([])
    t = await services.timers.add("voice-left", 60, "pasta")
    await services.timers.cancel(t.id)
    evs, _ = hub.turnlog.timer_events()
    assert [e["event"] for e in evs] == ["cancelled", "created"] and evs[0]["device"] == "voice-left"


# ---------------------------------------------------------------- the web chat
async def test_web_chat_turns_share_a_session_per_conversation_and_resume(cfg, services, toolset, tmp_path):
    path = tmp_path / "turns.sqlite"

    def make(responses):
        llm = ScriptedLLM(responses)
        brain = ChainBrain("x", "S", llm, FakeSTT("hi"), FakeTTS())
        return WebChat(Hub(cfg, services, toolset, lambda n: brain, TurnLog(path)))

    async def sink(ev):
        pass
    chat = make([[text("Hi."), DONE], [text("Sure."), DONE], [text("New."), DONE]])
    await chat.run(sink, user="admin", agent=None, conversation="c1", text="hello")
    await chat.run(sink, user="admin", agent=None, conversation="c1", text="and then?")
    await chat.run(sink, user="admin", agent=None, conversation="c2", text="other")
    turns = chat.hub.turnlog.recent(5)
    assert turns[1].session == turns[2].session != turns[0].session
    assert all(t.status == "ok" for t in turns)
    chat2 = make([[text("Back."), DONE]])
    await chat2.run(sink, user="admin", agent=None, conversation="c1", text="still there?")
    latest = chat2.hub.turnlog.recent(1)[0]
    assert latest.session == turns[1].session
    # the history came back with it: the model saw the earlier exchanges
    sent = " ".join(m.get("text") or "" for m in chat2.hub.brain_factory("x").llm.requests[0]["messages"])
    assert "and then?" in sent and "Sure." in sent


# ---------------------------------------------------------------- reading it: the voice page, control API, core
def _seed(log):
    for i, (dev, heard, reply, err) in enumerate([("voice-left", "lamp off", "Done.", ""),
                                                   ("voice-left", "and the fan", "", ""),
                                                   ("voice-right", "time?", "", "RuntimeError: boom"),
                                                   ("web", "hello", "Hi.", "")]):
        log.save(TurnRecord(id=f"t{i}", started_at=1000 + i, device=dev, room="bedroom" if dev != "web" else "",
                            session="s-a" if i < 2 else f"s-{i}", heard=heard, reply=reply, error=err))
    log.timer_event({"at": 1001, "kind": "timer", "item": "x", "device": "voice-left", "event": "created",
                     "name": "pasta timer"})


async def test_the_voice_page_api_filters_pages_and_exports(cfg, services, monkeypatch, tmp_path, aiohttp_client):
    from homespeak.voice.app import Server
    from homespeak.voice.auth import DeviceAuth
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path))
    log = TurnLog(None)
    _seed(log)
    srv = Server(cfg, services, hub=SimpleNamespace(satellites={}, screens={}), turnlog=log, auth=DeviceAuth({}))
    c = await aiohttp_client(srv.app())
    for path in ("/api/turns", "/api/turns/export", "/api/timer-history"):
        assert (await c.get(path)).status == 401                    # admin sign-in, as ever
    auth = {"Authorization": "Basic " + base64.b64encode(b"admin:pw").decode()}
    r = await c.get("/api/turns?limit=2", headers=auth)
    assert r.status == 200 and [t["id"] for t in await r.json()] == ["t3", "t2"]
    assert r.headers["X-Total-Count"] == "4" and r.headers["X-Next-Offset"] == "2"
    r = await c.get("/api/turns?limit=2&offset=2", headers=auth)
    assert [t["id"] for t in await r.json()] == ["t1", "t0"] and "X-Next-Offset" not in r.headers
    assert [t["id"] for t in await (await c.get("/api/turns?status=problems", headers=auth)).json()] == ["t2", "t1"]
    assert [t["id"] for t in await (await c.get("/api/turns?device=voice-left&q=fan", headers=auth)).json()] == ["t1"]
    assert (await c.get("/api/turns?since=soon", headers=auth)).status == 400
    r = await c.get("/api/turns/export?session=s-a", headers=auth)
    lines = [json.loads(x) for x in (await r.text()).splitlines()]
    assert r.headers["Content-Type"].startswith("application/x-ndjson") and [x["id"] for x in lines] == ["t0", "t1"]
    evs = await (await c.get("/api/timer-history", headers=auth)).json()
    assert evs["total"] == 1 and evs["events"][0]["name"] == "pasta timer"


async def test_core_shows_conversations_to_a_person_never_a_token(tmp_path, monkeypatch, aiohttp_client, services,
                                                                  toolset):
    from pathlib import Path

    from homespeak.core.auth import Sessions
    from homespeak.core.secretstore import Secrets
    from homespeak.core.store import Store
    from homespeak.core.web import TOKEN_DENIED, Core
    from homespeak.importer import import_voice
    from homespeak.voice.app import Server
    from homespeak.voice.auth import DeviceAuth, hash_token
    from homespeak.voice.config import load_home
    from homespeak.voice.control import control_app

    house = Path(__file__).resolve().parent.parent / "evals" / "house"
    env = {"HA_URL": "http://x:8123"}
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path / "data"))
    cfgdir = tmp_path / "config"
    import_voice(house, cfgdir, env=env)
    cfg = load_home(cfgdir, env=env)
    log = TurnLog(tmp_path / "turns.sqlite", tmp_path / "audio")
    _seed(log)
    log.save(TurnRecord(id="t9", started_at=2000, device="voice-left", session="s-9", heard="hi"), b"\1\0" * 160)
    srv = Server(cfg, services, Hub(cfg, services, toolset, lambda n: None, log), log, DeviceAuth({}))
    ctl = await aiohttp_client(control_app(srv, lambda: load_home(cfgdir, env=env), "ctl"))
    assert (await ctl.get("/conversations")).status == 401          # the control token, as ever
    monkeypatch.setattr("homespeak.core.web.read_token", lambda: "ctl")
    tok = "full-api-token-0123456789abcdef0"
    rtok = "turn-log-reader-0123456789abcdef"     # --scope conversations (D126)
    secrets = Secrets(tmp_path / "data" / "secrets.yaml",
                      env={"ADMIN_PASSWORD": "pw",
                           "API_TOKENS": f"ci={hash_token(tok)},reader={hash_token(rtok)}:conversations"})
    core = Core(Store(cfgdir), secrets, Sessions(tmp_path / "data" / "key", lambda: "pw"),
                control_url=str(ctl.make_url("")).rstrip("/"), screens_url="http://127.0.0.1:9")
    api = await aiohttp_client(core.app())
    assert "/api/conversations" in TOKEN_DENIED
    for path in ("/api/conversations", "/api/conversations/s-a", "/api/conversations/export",
                 "/api/conversations/audio/t9.in.wav", "/api/conversations/timers", "/api/conversations/turns",
                 "/api/reports/cost", "/api/reports/cost/sessions"):
        assert (await api.get(path)).status == 401, path                         # not signed in
        assert (await api.get(path, headers={"Authorization": f"Bearer {tok}"})).status == 403, path
    # the conversations scope reads the turn log, and only that: no audio, no reports, no writes, nothing else
    rd = {"Authorization": f"Bearer {rtok}"}
    d = await (await api.get("/api/conversations?device=voice-left", headers=rd)).json()
    assert d["total"] == 2
    assert [t["id"] for t in (await (await api.get("/api/conversations/s-a", headers=rd)).json())["turns"]] == ["t0", "t1"]
    assert [t["id"] for t in (await (await api.get("/api/conversations/turns?q=time", headers=rd)).json())["turns"]] == ["t2"]
    assert (await (await api.get("/api/conversations/timers", headers=rd)).json())["total"] == 1
    r = await api.get("/api/conversations/export?device=voice-left", headers=rd)
    assert r.status == 200 and [json.loads(x)["id"] for x in (await r.text()).splitlines()] == ["t0", "t1", "t9"]
    for path in ("/api/conversations/audio/t9.in.wav", "/api/reports/cost", "/api/settings/secrets", "/api/devices",
                 "/api/agents", "/api/chat/me", "/api/timers"):
        assert (await api.get(path, headers=rd)).status == 403, path
    assert (await api.post("/api/conversations/s-a", json={}, headers=rd)).status in (403, 405)
    await api.post("/api/login", json={"user": "admin", "password": "pw"}, headers={"X-Homespeak": "1"})
    d = await (await api.get("/api/conversations")).json()
    assert d["total"] == 4 and [s["id"] for s in d["sessions"]] == ["s-9", "s-3", "s-2", "s-a"]
    assert d["devices"] == ["voice-left", "voice-right", "web"] and "problems" not in d["statuses"]
    a = next(s for s in d["sessions"] if s["id"] == "s-a")
    assert a["turns"] == 2 and a["problems"] == 1 and a["room"] == "bedroom"
    d = await (await api.get("/api/conversations?status=error")).json()
    assert [s["id"] for s in d["sessions"]] == ["s-2"]
    d = await (await api.get("/api/conversations?device=voice-left&limit=1")).json()
    assert d["total"] == 2 and d["next_offset"] == 1
    one = await (await api.get("/api/conversations/s-a")).json()
    assert [t["id"] for t in one["turns"]] == ["t0", "t1"] and one["timers"][0]["event"] == "created"
    assert (await api.get("/api/conversations/nope")).status == 404
    turns = await (await api.get("/api/conversations/turns?q=time")).json()
    assert [t["id"] for t in turns["turns"]] == ["t2"]
    r = await api.get("/api/conversations/export?device=voice-left")
    assert r.status == 200 and [json.loads(x)["id"] for x in (await r.text()).splitlines()] == ["t0", "t1", "t9"]
    r = await api.get("/api/conversations/audio/t9.in.wav")
    assert r.status == 200 and r.headers["Content-Type"] == "audio/wav" and (await r.read())[:4] == b"RIFF"
    assert (await api.get("/api/conversations/audio/nope.wav")).status == 404
    assert (await api.get("/api/conversations/audio/..%2Fturns.sqlite")).status == 404
    assert (await (await api.get("/api/conversations/timers")).json())["total"] == 1
    # the Reports pages (#141): what the turns cost, per person and month, and per conversation
    cost = await (await api.get("/api/reports/cost")).json()
    assert cost["ok"] and cost["total"]["sessions"] == 4 and cost["months"] and "users" in cost
    assert cost["timezone"] == cfg.timezone
    by = await (await api.get("/api/reports/cost/sessions?sort=cost&limit=2")).json()
    assert by["total"] == 4 and len(by["sessions"]) == 2 and by["next_offset"] == 2
    assert (await api.get("/api/reports/cost?since=soon")).status == 400



def test_the_conversations_scope_reads_the_turn_log_only():
    from homespeak.core.web import conversations_read, scope_allows, split_token_scope
    _, scopes = split_token_scope("a" * 64 + ":conversations")
    assert scopes == {"conversations"}
    for path in ("/api/conversations", "/api/conversations/s-a", "/api/conversations/turns",
                 "/api/conversations/timers", "/api/conversations/export"):
        assert conversations_read(scopes, "GET", path) and conversations_read(scopes, "HEAD", path), path
        assert not conversations_read(scopes, "POST", path) and not conversations_read(scopes, "DELETE", path), path
        assert not conversations_read({"*"}, "GET", path) and not conversations_read({"screens"}, "GET", path), path
    for path in ("/api/conversations/audio/t9.in.wav", "/api/conversations/audio", "/api/conversations/s-a/x",
                 "/api/conversationsx", "/api/reports/cost", "/api/settings/secrets"):
        assert not conversations_read(scopes, "GET", path), path
    assert not scope_allows(scopes, "GET", "/api/devices") and not scope_allows(scopes, "GET", "/api/agents")
