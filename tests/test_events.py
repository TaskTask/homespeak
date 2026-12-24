# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Text alerts on screens (#92): the event model, the store, delivery to screens, Got it, and the API's scope."""
import asyncio

import pytest

from homespeak.core.web import scope_allows, split_token_scope
from homespeak.events import EventError, EventStore, parse_event
from homespeak.events.ack import is_ack_phrase
from homespeak.events.model import DEFAULT_EXPIRES_S, source_line
from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.brains.llm import ScriptedLLM
from homespeak.voice.devices.hub import Hub
from homespeak.voice.speech.fake import FakeSTT, FakeTTS
from homespeak.voice.turnlog.store import TurnLog

from test_chain_and_hub import FakeLink, connect, speech_frame

NOW = 1_800_000_000.0


def ev(**kw):
    return parse_event({"title": "High Wind Warning", **kw}, "api:home-assistant", NOW)


# ------------------------------------------------------------------ the model
def test_defaults_by_severity():
    e = ev(severity="urgent")
    assert e.kind == "alert" and e.ack == "required" and e.expires_at == NOW + DEFAULT_EXPIRES_S
    assert ev().severity == "normal" and ev().ack == "optional"
    assert e.source == "via Home Assistant"
    assert ev(source_label="National Weather Service").source == "National Weather Service, via Home Assistant"
    assert source_line("", "ryan") == "via ryan"


def test_expiry_and_targets():
    assert ev(expires_s=60).expires_at == NOW + 60
    assert ev(expires_at="2027-01-15T08:30:00Z").expires_at == pytest.approx(1_800_000_000.0 + 1800)
    assert ev(to={"screens": "all"}).to == []
    assert ev(to={"screens": ["nightstand-a1b2c3", "Kitchen", "nightstand-a1b2c3"]}).to == ["nightstand-a1b2c3", "Kitchen"]
    assert ev(to="bedroom").to == ["bedroom"]


def test_a_banner_is_info_for_15_s_with_no_got_it():
    b = ev(show="banner")
    assert (b.show, b.show_s, b.severity, b.ack, b.expires_at) == ("banner", 15, "info", "optional", NOW + 15)
    n = b.notice()
    assert n["show"] == "banner" and n["show_s"] == 15 and n["expires_at"] == NOW + 15
    assert ev(show="banner", show_s=40, severity="normal").expires_at == NOW + 40
    # a card's notice is as before (no new fields)
    assert "show" not in ev().notice() and ev().show == "card"


@pytest.mark.parametrize("body,why", [
    ({"title": ""}, "title is required"),
    ({"severity": "loud"}, "severity"),
    ({"kind": "doorbell"}, "kind"),
    ({"icon": "fa:bell"}, "icon"),
    ({"expires_s": 0}, "expires_s"),
    ({"expires_at": "2020-01-01T00:00:00+00:00"}, "past"),
    ({"expires_at": "2027-01-01T00:00:00"}, "offset"),
    ({"expires_s": 60, "expires_at": NOW + 60}, "not both"),
    ({"to": {"phones": ["x"]}}, "unknown"),
    ({"ack": "maybe"}, "ack"),
    ({"show": "popup"}, "show must be"),
    ({"show": "banner", "severity": "urgent"}, "urgent alert can't be a banner"),
    ({"show": "banner", "ack": "required"}, "no Got it"),
    ({"show": "banner", "expires_s": 60}, "give show_s"),
    ({"show": "banner", "show_s": 2}, "show_s must be 5 to 60"),
    ({"show": "banner", "show_s": 61}, "show_s must be 5 to 60"),
    ({"show_s": 15}, "show_s is for show: banner"),
])
def test_bad_payloads_say_what_is_wrong(body, why):
    with pytest.raises(EventError, match=why):
        parse_event({"title": "x", **body}, "api:ha", NOW)


def test_untrusted_text_is_cut_not_changed():
    e = ev(title="A" * 200, text="line one\nline two\x07")
    assert len(e.title) == 120 and e.title.endswith("...")
    assert e.text == "line one\nline two"


def test_ack_phrases():
    for t in ("Got it.", "OK", "okay thanks", "dismiss the alert", "Clear that warning please", "Understood"):
        assert is_ack_phrase(t), t
    for t in ("OK what's the weather", "set a timer", "OK add 5 minutes", "turn off the lights", ""):
        assert not is_ack_phrase(t), t


# ------------------------------------------------------------------ the store
async def test_store_dedupe_close_expire_and_history(tmp_path):
    t = {"now": NOW}
    store = EventStore(tmp_path / "events.jsonl", now=lambda: t["now"])
    shown, closed = [], []

    async def on_shown(e, old):
        shown.append((e.id, old.id if old else None))

    async def on_closed(gone):
        closed.extend(e.id for e in gone)
    store.on_shown, store.on_closed = on_shown, on_closed
    a = ev(dedupe="wind", expires_s=60)
    b = ev(dedupe="wind", title="Wind Warning extended")
    await store.add(a)
    assert await store.add(b) is a and [e.id for e in store.active()] == [b.id]
    assert shown == [(a.id, None), (b.id, a.id)]
    c = ev(expires_s=10)
    await store.add(c)
    t["now"] += 11
    assert [e.id for e in await store.expire()] == [c.id]
    assert [e.id for e in await store.close([b.id], "acked", by="nightstand-left")] == [b.id]
    assert closed == [c.id, b.id] and store.active() == []
    hist = {r["id"]: r for r in store.history()}
    assert hist[a.id]["closed"] == "replaced" and hist[b.id]["acked_by"] == "nightstand-left"
    assert hist[c.id]["closed"] == "expired"


async def test_an_alert_up_survives_a_restart(tmp_path):
    p = tmp_path / "events.jsonl"
    store = EventStore(p, now=lambda: NOW)
    up, gone = ev(severity="urgent"), ev(expires_s=5)
    await store.add(up)
    await store.add(gone)
    again = EventStore(p, now=lambda: NOW + 60)
    assert [e.id for e in again.active()] == [up.id]   # the expired one stays down
    old = EventStore(p, now=lambda: NOW + 8 * 24 * 3600)
    assert old.active() == [] and p.read_text() == ""   # a week later: pruned


async def test_seven_days_while_running(tmp_path):
    t = {"now": NOW}
    p = tmp_path / "events.jsonl"
    store = EventStore(p, now=lambda: t["now"])
    old = ev()
    await store.add(old)
    await store.close([old.id], "acked", by="nightstand-left")
    t["now"] += 8 * 24 * 3600
    assert store.history() == []                   # filtered at once
    new = ev(title="Garage open")
    await store.add(new)
    await store.expire()                          # the hourly prune: the file drops the old records
    assert old.id not in p.read_text() and new.id in p.read_text()


async def test_a_slow_screen_never_gets_a_notice_after_its_close():
    store = EventStore(None, now=lambda: NOW)
    sent: list[tuple[str, str]] = []

    async def on_shown(e, old):
        if old is not None:
            sent.append(("close", old.id))
        await asyncio.sleep(0.05 if e.title == "first" else 0)   # the first delivery is slow
        sent.append(("notice", e.id))

    async def on_closed(gone):
        sent.extend(("close", e.id) for e in gone)
    store.on_shown, store.on_closed = on_shown, on_closed
    a, b = ev(title="first", dedupe="k"), ev(title="second", dedupe="k")
    await asyncio.gather(store.add(a), store.add(b))
    assert sent == [("notice", a.id), ("close", a.id), ("notice", b.id)]


# ------------------------------------------------------------------ delivery
@pytest.fixture
def hub(cfg, services, toolset):
    def make(stt_text="Got it."):
        brain = ChainBrain("test", "S", ScriptedLLM([]), FakeSTT(stt_text), FakeTTS())
        h = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
        h.brain = brain
        return h
    return make


def notices(link):
    return [m for m in link.text if m["t"].startswith("notice")]


async def test_alert_goes_to_the_screens_it_names_and_got_it_takes_it_down_everywhere(hub, services):
    h = hub()
    left, right = FakeLink(), FakeLink()
    s_left = await h.screen_connected("nightstand-left", left)
    await h.screen_connected("nightstand-right", right)
    every = ev(severity="urgent")
    await h.events.add(every)
    only_left = ev(title="Garage open", to={"screens": ["voice-left"]})   # by the paired voice device's ID
    await h.events.add(only_left)
    by_area = ev(title="Bedroom too warm", to={"screens": ["Bedroom"]})
    await h.events.add(by_area)
    assert [m["id"] for m in notices(left)] == [every.id, only_left.id, by_area.id]
    assert [m["id"] for m in notices(right)] == [every.id, by_area.id]
    m = notices(left)[0]
    assert m["severity"] == "urgent" and m["ack"] == "required" and m["source"] == "via Home Assistant"
    # a screen that links later gets what is up for it
    late = FakeLink()
    await h.screen_connected("nightstand-right", late)
    assert [m["id"] for m in notices(late)] == [every.id, by_area.id]
    # Got it on the left screen: down on both
    await h.screen_message(s_left, {"t": "notice.ack", "id": every.id})
    assert {"t": "notice.close", "id": every.id} in notices(left)
    assert {"t": "notice.close", "id": every.id} in notices(late)
    assert [e.id for e in h.events.active()] == [only_left.id, by_area.id]
    assert {r["id"]: r for r in services.events.history()}[every.id]["acked_by"] == "nightstand-left"


async def test_a_newer_alert_with_the_same_dedupe_replaces_it(hub):
    h = hub()
    link = FakeLink()
    await h.screen_connected("nightstand-left", link)
    a, b = ev(dedupe="wind"), ev(dedupe="wind", title="Wind Warning extended")
    await h.events.add(a)
    await h.events.add(b)
    assert notices(link)[1:] == [{"t": "notice.close", "id": a.id}, {"t": "notice", **b.notice()}]


async def until(cond, timeout=2.0):
    end = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


async def speak(h, sat):
    h.turn_done.clear()
    await h.start_turn(sat, tap=True)
    for _ in range(12):
        h.satellite_audio(sat, sat.turn.number, speech_frame())
    await until(lambda: sat.turn is None or sat.turn.phase == "listening")
    if sat.turn:
        sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(h.turn_done.wait(), 2)


async def test_got_it_said_to_the_device_acknowledges_the_alert_on_its_screen(hub):
    h = hub("Got it.")
    sat, _ = await connect(h)
    link = FakeLink()
    await h.screen_connected("nightstand-left", link)
    info, urgent = ev(severity="info", title="Laundry done"), ev(severity="urgent")
    await h.events.add(info)
    await h.events.add(urgent)
    await speak(h, sat)
    assert [e.id for e in h.events.active()] == [info.id]     # the urgent one; an info chip isn't "up"
    assert h.brain.llm.requests == []                         # the server's, not the model's
    rec = [r for r in h.turnlog.recent(5) if r.heard == "Got it."][0]
    assert rec.tool_calls[0]["name"] == "dismiss_alert" and rec.tool_calls[0]["result"]["dismissed"] == ["High Wind Warning"]
    assert {r["id"]: r for r in h.events.history()}[urgent.id]["acked_by"] == "voice-left"


async def test_got_it_takes_the_urgent_alert_down_before_a_newer_normal_one(hub):
    h = hub()
    sat, _ = await connect(h)
    await h.screen_connected("nightstand-left", FakeLink())
    urgent, normal = ev(severity="urgent", title="High Wind Warning"), ev(title="Garage door open")
    await h.events.add(urgent)
    await h.events.add(normal)
    await speak(h, sat)
    await until(lambda: [e.id for e in h.events.active()] == [normal.id])


async def test_got_it_with_no_alert_up_goes_to_the_model_as_before(hub):
    h = hub("Got it.")
    sat, _ = await connect(h)
    await h.screen_connected("nightstand-left", FakeLink())
    await h.events.add(ev(to={"screens": ["nightstand-right"]}))   # up, but not on this device's screen
    await speak(h, sat)
    rec = [r for r in h.turnlog.recent(5) if r.heard == "Got it."][0]
    assert not any(c["name"] == "dismiss_alert" for c in rec.tool_calls)
    assert len(h.events.active()) == 1


async def test_ok_never_acknowledges_an_alert_its_offline_screen_hasnt_shown(hub):
    h = hub("OK.")
    sat, _ = await connect(h)                     # nightstand-left isn't linked: the alert is only queued for it
    queued = ev(severity="urgent")
    await h.events.add(queued)
    await speak(h, sat)
    rec = [r for r in h.turnlog.recent(5) if r.heard == "OK."][0]
    assert not any(c["name"] == "dismiss_alert" for c in rec.tool_calls)
    assert [e.id for e in h.events.active()] == [queued.id]
    link = FakeLink()                              # it links: shown now, and still up to acknowledge
    await h.screen_connected("nightstand-left", link)
    assert [m["id"] for m in notices(link)] == [queued.id]
    assert [e.id for e in h.alerts_for_device("voice-left")] == [queued.id]


# ------------------------------------------------------------------ the API's scope
def test_the_events_scope():
    _, scopes = split_token_scope("a" * 64 + ":events")
    assert scopes == {"events"}
    assert scope_allows(scopes, "POST", "/api/events") and scope_allows(scopes, "DELETE", "/api/events/abc")
    assert not scope_allows(scopes, "GET", "/api/screens") and not scope_allows(scopes, "GET", "/api/agents")
    assert not scope_allows({"screens"}, "POST", "/api/events")


async def test_a_stalled_screen_doesnt_hold_up_the_others(hub, monkeypatch):
    import homespeak.voice.devices.hub as hubmod
    monkeypatch.setattr(hubmod, "NOTICE_SEND_S", 0.05)
    h = hub()

    class Stalled(FakeLink):
        async def send_str(self, s):
            await asyncio.sleep(10)
    ok = FakeLink()
    await h.screen_connected("nightstand-left", ok)
    stalled = Stalled()
    from homespeak.voice.devices.hub import Screen
    h.screens["nightstand-right"] = Screen("nightstand-right", "voice-right", stalled)
    a = ev()
    await asyncio.wait_for(h.events.add(a), 1)
    await asyncio.wait_for(h.events.close([a.id], "acked", by="nightstand-left"), 1)
    assert [m["t"] for m in notices(ok)] == ["notice", "notice.close"]


async def test_many_stalled_screens_cost_one_wait_not_one_each(hub, monkeypatch):
    import homespeak.voice.devices.hub as hubmod
    monkeypatch.setattr(hubmod, "NOTICE_SEND_S", 0.2)
    h = hub()

    class Stalled(FakeLink):
        async def send_str(self, s):
            await asyncio.sleep(10)
    from homespeak.voice.devices.hub import Screen
    for i in range(6):
        h.screens[f"panel-{i}"] = Screen(f"panel-{i}", "", Stalled())
    t0 = asyncio.get_running_loop().time()
    _, shown = await h.events.put(ev())
    assert asyncio.get_running_loop().time() - t0 < 0.6       # 6 x 0.2 s if sent one after another
    assert shown == {"delivered": [], "failed": [f"panel-{i}" for i in range(6)]}


async def test_a_screen_that_links_never_gets_an_alert_closed_meanwhile(hub):
    h = hub()
    a, b = ev(title="A"), ev(title="B")
    await h.events.add(a)
    await h.events.add(b)

    class Slow(FakeLink):
        async def send_str(self, s):
            await asyncio.sleep(0.02)
            await super().send_str(s)
    link = Slow()
    joining = asyncio.create_task(h.screen_connected("nightstand-left", link))
    await asyncio.sleep(0.01)
    await h.events.close([b.id], "acked", by="nightstand-right")   # waits for the replay, then closes
    await joining
    got = notices(link)
    assert {"t": "notice", **a.notice()} in got
    # closed before its replay reached it: never sent (and so nothing to close); if sent first, its close follows
    if {"t": "notice", **b.notice()} in got:
        assert got.index({"t": "notice", **b.notice()}) < got.index({"t": "notice.close", "id": b.id})


async def test_a_voice_device_with_its_own_display_gets_alerts(hub):
    h = hub()
    sat, link = await connect(h)
    sat.display = True       # caps.display: it shows its own UI (its screen is itself in devices.yaml)
    h.cfg.devices["voice-left"].screen = "voice-left"
    a = ev()
    await h.events.add(a)
    assert {"t": "notice", **a.notice()} in link.text
    await h.satellite_message(sat, {"t": "notice.ack", "id": a.id})
    assert h.events.active() == [] and {"t": "notice.close", "id": a.id} in link.text


async def test_a_display_only_screen_gets_alerts_for_its_area_and_counts_as_queued(hub):
    h = hub()
    h.cfg.screens["panel-office"] = ""               # devices.yaml: capabilities [display], area Office
    h.cfg.screen_areas = {"panel-office": "Office"}
    assert "panel-office" in h.known_screens()
    link = FakeLink()
    await h.screen_connected("panel-office", link)
    office, bedroom = ev(to={"screens": ["office"]}), ev(to={"screens": ["Bedroom"]})
    await h.events.add(office)
    await h.events.add(bedroom)
    assert [m["id"] for m in notices(link)] == [office.id]
    h.cfg.screen_areas = {"panel-office": "Bedroom"}   # moved at reload while the Office alert is up
    await h.screen_message(h.screens["panel-office"], {"t": "notice.ack", "id": office.id})
    assert notices(link)[-1] == {"t": "notice.close", "id": office.id}


# ------------------------------------------------------------------ the whole way: core's /api/events
async def test_api_events_through_core(tmp_path, monkeypatch, aiohttp_client, services, toolset):
    from pathlib import Path

    from homespeak.core.auth import Sessions
    from homespeak.core.secretstore import Secrets
    from homespeak.core.store import Store
    from homespeak.core.web import Core
    from homespeak.importer import import_voice
    from homespeak.voice.app import Server
    from homespeak.voice.auth import DeviceAuth, hash_token
    from homespeak.voice.config import load_home
    from homespeak.voice.control import control_app

    house = Path(__file__).resolve().parent.parent / "evals" / "house"
    env = {"HA_URL": "http://x:8123"}
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path / "data"))
    cfgdir = tmp_path / "config"
    import_voice(house, cfgdir, env={**env, "VOICE_SCREEN": "nightstand-jordan"})
    cfg = load_home(cfgdir, env=env)
    h = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))
    srv = Server(cfg, services, h, TurnLog(None), DeviceAuth({}))
    ctl = await aiohttp_client(control_app(srv, lambda: load_home(cfgdir, env=env), "ctl"))
    monkeypatch.setattr("homespeak.core.web.read_token", lambda: "ctl")
    ha_tok, agents_tok = "home-assistant-events-token-0123", "agents-token-for-tests-0123456"
    secrets = Secrets(tmp_path / "data" / "secrets.yaml", env={
        "ADMIN_PASSWORD": "pw",
        "API_TOKENS": f"home-assistant={hash_token(ha_tok)}:events,agents={hash_token(agents_tok)}:agents"})
    core = Core(Store(cfgdir), secrets, Sessions(tmp_path / "data" / "key", lambda: "pw"),
                control_url=str(ctl.make_url("")).rstrip("/"), screens_url="http://127.0.0.1:9")
    api = await aiohttp_client(core.app())
    link = FakeLink()
    await h.screen_connected("nightstand-jordan", link)
    auth = {"Authorization": f"Bearer {ha_tok}"}

    r = await api.post("/api/events", headers=auth, json={
        "severity": "urgent", "title": "High Wind Warning", "source_label": "National Weather Service",
        "expires_s": 3600, "dedupe": "nws-wind"})
    body = await r.json()
    assert r.status == 202 and body["delivered"] == ["nightstand-jordan"] and body["failed"] == []
    assert body["queued"] == [n for n in h.known_screens() if n != "nightstand-jordan"]
    m = notices(link)[0]
    assert m["id"] == body["id"] and m["source"] == "National Weather Service, via Home Assistant"
    r = await api.post("/api/events", headers=auth, json={"title": "x", "severity": "loud"})
    assert r.status == 422 and "severity" in (await r.json())["error"]
    r = await api.get("/api/events?active=1", headers=auth)
    assert [e["id"] for e in (await r.json())["events"]] == [body["id"]]
    assert (await api.post("/api/events", headers={"Authorization": f"Bearer {agents_tok}"},
                           json={"title": "x"})).status == 403
    r = await api.delete("/api/events?dedupe=nws-wind", headers=auth)
    assert r.status == 200 and (await r.json())["closed"] == [body["id"]]
    assert notices(link)[-1] == {"t": "notice.close", "id": body["id"]}
    assert (await api.delete(f"/api/events/{body['id']}", headers=auth)).status == 404


# ------------------------------------------------------------------ voice devices' LED rings (#95, protocol 1.7)
async def ring_device(h, name="voice-right"):
    """A voice device that shows alerts on its LED ring (hello caps.notices); its screen isn't linked."""
    link = FakeLink()
    sat = await h.satellite_connected(name, link)
    await h.satellite_message(sat, {"t": "hello", "fw": "test", "caps": {"notices": True}, "mute": False})
    return sat, link


async def test_a_voice_device_with_an_led_ring_gets_alerts_and_ok_takes_them_down(hub):
    h = hub("OK.")
    sat, link = await ring_device(h)
    assert sat.notices
    urgent = ev(severity="urgent")
    await h.events.add(urgent)
    assert {"t": "notice", **urgent.notice()} in link.text
    # one up already when it links: sent with the rest of the welcome
    late = FakeLink()
    sat2 = await h.satellite_connected("voice-right", late)
    await h.satellite_message(sat2, {"t": "hello", "fw": "test", "caps": {"notices": True}, "mute": False})
    assert {"t": "notice", **urgent.notice()} in late.text
    await speak(h, sat2)                       # "OK." said to it: its own ring's alert goes
    await until(lambda: h.events.active() == [])
    assert h.brain.llm.requests == []
    assert {"t": "notice.close", "id": urgent.id} in late.text


async def test_ok_to_a_ring_device_never_takes_a_normal_alert_its_ring_doesnt_show(hub):
    h = hub("OK.")
    sat, link = await ring_device(h)
    normal = ev(severity="normal", title="Garage door open")
    await h.events.add(normal)
    assert {"t": "notice", **normal.notice()} in link.text      # sent, but the ring shows only urgent ones
    await speak(h, sat)
    assert [e.id for e in h.events.active()] == [normal.id]


async def test_a_device_without_caps_notices_gets_no_alerts(hub):
    h = hub()
    sat, link = await connect(h, "voice-right")
    await h.events.add(ev(severity="urgent"))
    assert not notices(link)


async def test_the_button_acks_an_alert_on_the_ring(hub):
    h = hub()
    sat, link = await ring_device(h)
    a = ev(severity="urgent")
    await h.events.add(a)
    await h.satellite_message(sat, {"t": "notice.ack", "id": a.id})
    assert h.events.active() == []


async def test_doorbell_goes_to_ring_devices_but_quiet_ones_at_night(hub):
    h = hub()
    await ring_device(h, "voice-right")
    _, left = await ring_device(h, "voice-left")
    assert sorted(await h.doorbell([])) == ["voice-left", "voice-right"]
    assert {"t": "doorbell"} in left.text
    left.text.clear()
    assert await h.doorbell(["Voice-Left"]) == ["voice-right"]       # quiet at night: names as devices.yaml has them
    assert {"t": "doorbell"} not in left.text


async def test_doorbell_skips_devices_without_caps_notices(hub):
    h = hub()
    _, link = await connect(h, "voice-left")
    assert await h.doorbell([]) == [] and {"t": "doorbell"} not in link.text


async def test_a_banner_reaches_its_screen_and_goes_by_itself(tmp_path):
    t = {"now": NOW}
    store = EventStore(tmp_path / "events.jsonl", now=lambda: t["now"])
    b = parse_event({"title": "Steller's Jay", "show": "banner", "to": {"screens": ["pi-60fbc6"]}}, "api:ha", NOW)
    await store.add(b)
    t["now"] += 14
    assert await store.expire() == []
    t["now"] += 2
    assert [e.id for e in await store.expire()] == [b.id] and store.active() == []
    # after a restart it isn't put back (it has gone), and the history keeps it as a banner
    again = EventStore(tmp_path / "events.jsonl", now=lambda: t["now"])
    assert again.active() == []
    rec = {r["id"]: r for r in again.history()}[b.id]
    assert rec["show"] == "banner" and rec["closed"] == "expired"
