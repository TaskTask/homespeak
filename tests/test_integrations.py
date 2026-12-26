# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Settings > Integrations: what is set up comes from the keys and config already there, keys are write-only and
tested before they are saved, removal takes the keys and settings with it, and calendars, weather and the shopping
list are set from their pages. Home Assistant's calendars are read over the voice engine's link."""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml
from aiohttp import web

from homespeak.core import integrations_api
from homespeak.core.auth import Sessions
from homespeak.core.integrations import PROVIDERS, added, can_add
from homespeak.core.secretstore import Secrets
from homespeak.core.store import Store, StoreError
from homespeak.core.web import Core
from homespeak.importer import import_voice
from homespeak.voice.cal import CalendarError
from homespeak.voice.cal.ha import HACalendarSource, MultiSource
from homespeak.voice.config import VOICE_FILE, load_home

ROOT = Path(__file__).parent.parent
HOUSE = ROOT / "evals" / "house"
ENV = {"HA_URL": "http://x:8123"}
H = {"X-Homespeak": "1"}
SECRET = "sk-or-made-up-key-0123456789"
BOT = "whole-api-token-for-tests-0123456789"
LOOK = "scoped-api-token-for-tests-012345678"


@pytest.fixture
async def api(tmp_path, aiohttp_client, aiohttp_server, monkeypatch):
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path / "data"))
    cfg = tmp_path / "config"
    import_voice(HOUSE, cfg, env=ENV)
    ha = {"connected": True}

    async def ha_status(req):
        return web.json_response({"ok": True, "connected": ha["connected"], "version": "2026.12.2",
                                  "url": "http://x:8123", "ha_entities": 1487, "voice_entities": 212})

    async def ha_entities(req):
        return web.json_response({"ok": True, "entities": [
            {"entity_id": "calendar.family", "name": "Family"}, {"entity_id": "calendar.bins", "name": "Bins"},
            {"entity_id": "light.lamp", "name": "Lamp"}]})

    async def other(req):
        return web.json_response({"ok": True})

    ctl = web.Application()
    ctl.router.add_get("/ha/status", ha_status)
    ctl.router.add_get("/ha/entities", ha_entities)
    ctl.router.add_post("/reload", other)
    ctl_srv = await aiohttp_server(ctl)
    monkeypatch.setattr("homespeak.core.web.read_token", lambda: "tok")

    from homespeak.voice.auth import hash_token
    env = {"ADMIN_PASSWORD": "pw", "ELEVENLABS_API_KEY": "from-the-environment",
           "API_TOKENS": f"bot={hash_token(BOT)},look={hash_token(LOOK)}:screens+agents"}
    secrets = Secrets(tmp_path / "data" / "secrets.yaml", env=env)
    secrets.set("OPENROUTER_API_KEY", SECRET)
    secrets.set("HA_TOKEN", "ha-token")
    secrets.set("HA_SCREENS_TOKEN", "screens-token")
    core = Core(Store(cfg), secrets, Sessions(tmp_path / "data" / "key", lambda: secrets.get("ADMIN_PASSWORD")),
                control_url=str(ctl_srv.make_url("")).rstrip("/"), screens_url="http://127.0.0.1:9")

    restarts: list[tuple[str, ...]] = []

    async def restart(self, which):
        restarts.append(tuple(which))
        return list(which)
    monkeypatch.setattr(integrations_api.IntegrationsAPI, "_restart", restart)
    calls: list[tuple[str, dict]] = []
    refuse: set[str] = set()

    async def fake_get(url, headers):
        calls.append((url, headers))
        if any(v in refuse for v in headers.values()) or any(f"Bearer {v}" in headers.values() for v in refuse):
            return 401, {}
        if url.endswith("/api/v1/key"):
            return 200, {"data": {"limit": 40, "usage": 11.2}}
        if url.endswith("/api/config"):
            return 200, {"version": "2026.12.2"}
        return 200, {}
    monkeypatch.setattr(integrations_api, "_get", fake_get)

    c = await aiohttp_client(core.app())
    r = await c.post("/api/login", json={"password": "pw"}, headers=H)
    c.h = {**H, "X-CSRF-Token": (await r.json())["csrf"]}
    c.env = env
    c.cfg, c.data, c.ha, c.restarts, c.calls, c.refuse, c.secrets = cfg, tmp_path / "data", ha, restarts, calls, refuse, secrets
    return c


def _stored(c) -> dict:
    return yaml.safe_load((c.data / "secrets.yaml").read_text()) or {}


async def test_what_is_set_up_comes_from_the_keys_and_config_already_there(api):
    body = await (await api.get("/api/settings/integrations", headers=api.h)).json()
    got = {i["id"]: i for i in body["integrations"]}
    # OpenRouter and HA_TOKEN saved, ElevenLabs from the environment, Fastmail from voice.yaml's caldav entry
    assert set(got) == {"openrouter", "elevenlabs", "home_assistant", "fastmail"}
    assert [i["type"] for i in body["integrations"]] == ["model", "voice", "home", "calendar"]
    assert got["openrouter"]["status"] == {"level": "ok", "text": "Connected"}
    assert got["elevenlabs"]["default"] is True
    assert got["home_assistant"]["detail"] == "x · 212 of 1,487 entities for voice"
    assert got["fastmail"]["status"]["text"] == "Needs login (your fastmail address) and app password"
    assert got["fastmail"]["detail"] == "1 calendar read"
    prov = {p["id"]: p for p in body["providers"]}
    assert prov["fish"]["can_add"] and not prov["openrouter"]["can_add"]
    assert prov["ha_calendars"]["can_add"]
    assert SECRET not in await (await api.get("/api/settings/integrations/openrouter", headers=api.h)).text()


def test_one_of_a_kind_except_voice_and_calendar():
    assert can_add("fish", {"elevenlabs"}) == (True, "")
    assert can_add("ha_calendars", {"fastmail"}) == (False, "Needs Home Assistant")
    assert can_add("ha_calendars", {"fastmail", "home_assistant"}) == (True, "")
    assert can_add("fastmail", {"fastmail"}) == (False, "Added")
    assert added("immich", {}, {}, {"immich": {"url": "https://p.lan"}})
    assert not added("tomtom", {}, {}, {})
    assert {p.type for p in PROVIDERS.values()} == {"model", "voice", "home", "maps", "calendar", "photos", "bugs"}
    assert added("github", {"GITHUB_ISSUES_TOKEN": {"from": "store"}}, {}, {})


async def test_adding_tests_the_key_first_and_never_saves_a_refused_one(api):
    api.refuse.add("bad-fish")
    r = await api.put("/api/settings/integrations/fish", json={"secrets": {"FISH_AUDIO_API_KEY": "bad-fish"}},
                      headers=api.h)
    assert r.status == 422 and "refused" in (await r.json())["error"]
    assert "FISH_AUDIO_API_KEY" not in _stored(api) and api.restarts == []
    r = await api.put("/api/settings/integrations/fish", json={"secrets": {"FISH_AUDIO_API_KEY": "good-fish"}},
                      headers=api.h)
    assert r.status == 200, await r.text()
    assert (await r.json())["added"] is True and _stored(api)["FISH_AUDIO_API_KEY"] == "good-fish"
    assert api.restarts == [("voice",)]
    # every key is needed to add one
    r = await api.put("/api/settings/integrations/tomtom", json={}, headers=api.h)
    assert r.status == 422 and "api key" in (await r.json())["error"]
    # a key from the server's environment wins: not replaced here
    r = await api.put("/api/settings/integrations/elevenlabs", json={"secrets": {"ELEVENLABS_API_KEY": "x"}},
                      headers=api.h)
    assert r.status == 422 and "environment" in (await r.json())["error"]
    # unknown keys aren't written
    r = await api.put("/api/settings/integrations/tomtom", json={"secrets": {"ADMIN_PASSWORD": "x"}}, headers=api.h)
    assert r.status == 400


async def test_the_test_button_uses_typed_keys_without_saving_them(api):
    r = await api.post("/api/settings/integrations/openrouter/test", json={"secrets": {"OPENROUTER_API_KEY": "typed"}},
                       headers=api.h)
    body = await r.json()
    assert body["ok"] and "limit $40.00" in body["text"]
    assert api.calls[-1][1]["Authorization"] == "Bearer typed"
    assert _stored(api)["OPENROUTER_API_KEY"] == SECRET
    assert "typed" not in yaml.safe_dump(body)


async def test_home_assistant_address_is_editable_and_restarts_both_engines(api):
    r = await api.put("/api/settings/integrations/home_assistant", json={"url": "ftp://nope"}, headers=api.h)
    assert r.status == 422
    # the saved token never goes to a new address: it has to be typed with it
    r = await api.put("/api/settings/integrations/home_assistant", json={"url": "https://ha.home.lan:8123/"},
                      headers=api.h)
    assert r.status == 422 and "token" in (await r.json())["error"] and api.calls == []
    r = await api.post("/api/settings/integrations/home_assistant/test", json={"url": "https://evil.example"},
                       headers=api.h)
    assert r.status == 422 and api.calls == []
    r = await api.put("/api/settings/integrations/home_assistant", headers=api.h,
                      json={"url": "https://ha.home.lan:8123/", "secrets": {"HA_TOKEN": "new-token"}})
    assert r.status == 200, await r.text()
    assert api.calls[-1][1]["Authorization"] == "Bearer new-token"
    assert "HA_SCREENS_TOKEN" not in _stored(api) and "paste it again" in (await r.json())["text"]
    r = await api.put("/api/settings/secrets/HA_URL", json={"value": "https://evil.example"}, headers=api.h)
    assert r.status == 422 and _stored(api)["HA_URL"] == "https://ha.home.lan:8123"
    assert _stored(api)["HA_URL"] == "https://ha.home.lan:8123"
    assert api.calls[-1][0] == "https://ha.home.lan:8123/api/config"
    assert api.restarts == [("voice", "screens")]
    page = await (await api.get("/api/settings/integrations/home_assistant", headers=api.h)).json()
    assert page["url"] == "https://ha.home.lan:8123" and page["url_from"] == "store"
    assert page["secrets"] == [{"key": "HA_TOKEN", "label": "Long-lived access token", "login": False, "from": "store"}]
    assert "ha-token" not in yaml.safe_dump(page)


async def test_weather_and_shopping_list_move_to_the_home_assistant_page(api):
    page = await (await api.get("/api/settings/integrations/home_assistant", headers=api.h)).json()
    assert page["features"]["weather"] == "weather.pirateweather"
    r = await api.put("/api/settings/integrations/home_assistant/features",
                      json={"weather": "weather.home", "shopping_list": "todo.shopping"}, headers=api.h)
    assert r.status == 200, await r.text()
    v = yaml.safe_load((api.cfg / VOICE_FILE).read_text())
    assert v["weather"] == {"entity": "weather.home", "fallback": "weather.home"}
    assert v["shopping_list"] == {"entity": "todo.shopping"}
    assert "# PirateWeather" not in (api.cfg / VOICE_FILE).read_text().split("weather:")[0]
    assert "calendar:" in (api.cfg / VOICE_FILE).read_text()        # the rest of the file is kept
    r = await api.put("/api/settings/integrations/home_assistant/features", json={"weather": "light.lamp"},
                      headers=api.h)
    assert r.status == 422
    r = await api.put("/api/settings/integrations/home_assistant/features", json={"weather": "weather.${ADMIN_PASSWORD}"},
                      headers=api.h)
    assert r.status == 422


def test_only_voice_variables_are_shown_expanded(monkeypatch):
    from homespeak.core.store import _entity_now
    monkeypatch.setenv("VOICE_SHOPPING_LIST", "todo.groceries")
    monkeypatch.setenv("VOICE_SECRET", "not an entity")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-made-up")
    assert _entity_now("${VOICE_SHOPPING_LIST:-todo.to_do}") == "todo.groceries"
    assert _entity_now("${VOICE_SECRET}") == "${VOICE_SECRET}"
    assert _entity_now("${OPENROUTER_API_KEY}") == "${OPENROUTER_API_KEY}"
    assert _entity_now("todo.${OPENROUTER_API_KEY}") == "todo.${OPENROUTER_API_KEY}"


async def test_calendars_from_fastmail_and_home_assistant_live_side_by_side(api):
    r = await api.put("/api/settings/integrations/ha_calendars", json={}, headers=api.h)
    assert r.status == 200, await r.text()
    assert yaml.safe_load((api.cfg / VOICE_FILE).read_text())["calendar"]["home_assistant"] is True
    r = await api.get("/api/settings/integrations/ha_calendars/calendars", headers=api.h)
    assert [c["name"] for c in (await r.json())["calendars"]] == ["calendar.bins", "calendar.family"]
    r = await api.put("/api/settings/integrations/ha_calendars/calendars", headers=api.h, json={"calendars": [
        {"name": "calendar.family", "say": "the family calendar", "access": "known"}]})
    assert r.status == 200, await r.text()
    r = await api.put("/api/settings/integrations/fastmail/calendars", headers=api.h, json={"calendars": [
        {"name": "Calendar", "say": "your calendar"}, {"name": "Work", "owner": "jordan", "access": "owner"}]})
    assert r.status == 200, await r.text()
    cal = yaml.safe_load((api.cfg / VOICE_FILE).read_text())["calendar"]
    assert cal["calendars"] == [{"name": "calendar.family", "say": "the family calendar", "access": "known"},
                                {"name": "Calendar", "say": "your calendar"},
                                {"name": "Work", "owner": "jordan"}]
    f = load_home(api.cfg, env=ENV).features
    assert f.ha_calendars and f.calendars["calendar.family"] == "the family calendar"
    # a Fastmail calendar can't be listed under Home Assistant, nor an unknown level
    r = await api.put("/api/settings/integrations/ha_calendars/calendars", headers=api.h,
                      json={"calendars": [{"name": "Work"}]})
    assert r.status == 422
    r = await api.put("/api/settings/integrations/fastmail/calendars", headers=api.h,
                      json={"calendars": [{"name": "Work", "access": "everyone"}]})
    assert r.status == 422


async def test_removing_takes_its_keys_and_settings_and_home_assistant_takes_its_calendars(api):
    await api.put("/api/settings/integrations/ha_calendars", json={}, headers=api.h)
    await api.put("/api/settings/integrations/ha_calendars/calendars", headers=api.h,
                  json={"calendars": [{"name": "calendar.family"}]})
    page = await (await api.get("/api/settings/integrations/home_assistant", headers=api.h)).json()
    assert "Home Assistant calendars go too." in page["breaks"]
    api.restarts.clear()
    r = await api.delete("/api/settings/integrations/home_assistant", headers=api.h)
    assert r.status == 200, await r.text()
    assert (await r.json())["removed"] == ["home_assistant", "ha_calendars"]
    assert "HA_TOKEN" not in _stored(api)
    cal = yaml.safe_load((api.cfg / VOICE_FILE).read_text())["calendar"]
    assert "home_assistant" not in cal and [c["name"] for c in cal["calendars"]] == ["Calendar"]
    assert api.restarts == [("screens", "voice")]
    # set on the server: can't be removed here
    r = await api.delete("/api/settings/integrations/elevenlabs", headers=api.h)
    assert r.status == 422 and "environment" in (await r.json())["error"]
    r = await api.delete("/api/settings/integrations/fastmail", headers=api.h)
    assert r.status == 200
    assert "calendar" not in yaml.safe_load((api.cfg / VOICE_FILE).read_text())
    load_home(api.cfg, env=ENV)
    r = await api.delete("/api/settings/integrations/tomtom", headers=api.h)
    assert r.status == 404


async def test_integrations_are_for_a_signed_in_person_only(api):
    api.session.cookie_jar.clear()
    r = await api.get("/api/settings/integrations", headers=H)
    assert r.status == 401


async def test_agent_form_offers_only_voice_providers_set_up(api):
    opts = (await (await api.get("/api/agents", headers=api.h)).json())["options"]
    # Fish isn't set up, but Rocky already speaks with it: kept so his form still shows what he has
    assert opts["tts_vendors"] == ["elevenlabs", "fish"] and "fish" not in opts["integrations"]
    for n in ("rocky.yaml",):
        p = api.cfg / "agents" / n
        p.write_text(p.read_text().replace("vendor: fish", "vendor: elevenlabs"))
    opts = (await (await api.get("/api/agents", headers=api.h)).json())["options"]
    assert opts["tts_vendors"] == ["elevenlabs"] and "openrouter" in opts["integrations"]


def test_store_keeps_the_rest_of_voice_yaml(tmp_path):
    text = "a: 1  # keep me\ncalendar:\n  caldav: {url: x}\n\n  cache_minutes: 5\nb: 2\n"
    out = Store._set_top(text, "calendar", {"home_assistant": True})
    assert out == "a: 1  # keep me\ncalendar:\n  home_assistant: true\nb: 2\n"
    assert Store._set_top(out, "calendar", None) == "a: 1  # keep me\nb: 2\n"
    assert Store._set_top("a: 1", "weather", {"entity": "weather.home"}) == "a: 1\nweather:\n  entity: weather.home\n"
    with pytest.raises(StoreError):
        Store(tmp_path).save_calendar("t", cache_minutes="soon")


class _HA:
    connected = True

    def __init__(self):
        self.calls = []

    async def command(self, payload, timeout=10.0):
        return [{"entity_id": "calendar.family"}, {"entity_id": "light.lamp"}, {"entity_id": "calendar.bins"}]

    async def call_service(self, domain, service, data=None, target=None, return_response=False):
        self.calls.append((domain, service, data, target))
        return {target["entity_id"]: {"events": [
            {"start": "2026-12-19T09:00:00-08:00", "end": "2026-12-19T10:00:00-08:00", "summary": "Dentist",
             "location": "Main St"},
            {"start": "2026-12-20", "end": "2026-12-21", "summary": "Bins out"}]}}


async def test_home_assistant_calendars_read_over_the_link():
    tz = ZoneInfo("America/Los_Angeles")
    ha = _HA()
    src = HACalendarSource(ha, tz)
    assert await src.names() == ["calendar.bins", "calendar.family"]
    start = dt.datetime(2026, 12, 19, tzinfo=tz)
    evs = await src.events("calendar.family", start, start + dt.timedelta(days=2))
    assert [(e.title, e.all_day, e.where) for e in evs] == [("Dentist", False, "Main St"), ("Bins out", True, "")]
    assert ha.calls[0][:2] == ("calendar", "get_events")
    ha.connected = False
    with pytest.raises(CalendarError):
        await src.names()

    class Dav:
        async def names(self):
            return ["Calendar"]

        async def events(self, name, s, e):
            return ["dav"]
    ha.connected = True
    multi = MultiSource(Dav(), src)
    assert await multi.names() == ["Calendar", "calendar.bins", "calendar.family"]
    assert await multi.events("Calendar", start, start) == ["dav"]
    assert len(await multi.events("calendar.bins", start, start + dt.timedelta(days=1))) == 2
    with pytest.raises(CalendarError):
        await MultiSource(Dav(), None).events("calendar.bins", start, start)


def test_make_calendar_reads_home_assistant_calendars_without_a_caldav_login():
    from homespeak.voice.app import make_calendar
    from homespeak.voice.config import Features
    f = Features.parse({"calendar": {"home_assistant": True, "calendars": ["calendar.family"]}})
    assert f.ha_calendars
    assert make_calendar(f, "America/Los_Angeles", env={}) is None          # no HA link: nothing to read with
    r = make_calendar(f, "America/Los_Angeles", env={}, ha=_HA())
    assert isinstance(r.source, MultiSource) and r.source.caldav is None


# ------------------------------------------------------------------ GitHub: "report a bug" by voice (#160, D123)
GH_TOKEN = "github_pat_11MADEUPMADEUP_madeupmadeupmadeupmadeup0123456789"


@pytest.fixture
async def gh(aiohttp_server, monkeypatch):
    """A fake api.github.com: the given tokens may write issues ("write") or only read them ("read")."""
    state = {"tokens": {GH_TOKEN: "write"}, "posts": [], "seen": []}

    def who(req):
        token = (req.headers.get("Authorization") or "").removeprefix("Bearer ")
        state["seen"].append((req.method, req.path))
        return state["tokens"].get(token)

    async def repo(req):
        if who(req) is None:
            return web.json_response({"message": "Bad credentials"}, status=401)
        return web.json_response({"full_name": "TaskTask/homespeak", "has_issues": True})

    async def issues(req):
        state["posts"].append(await req.json())
        if who(req) is None:
            return web.json_response({"message": "Bad credentials"}, status=401)
        if who(req) != "write":
            return web.json_response({"message": "Resource not accessible by personal access token"}, status=403)
        return web.json_response({"message": "Invalid request."}, status=422)

    app = web.Application()
    app.router.add_get("/repos/{owner}/{repo}", repo)
    app.router.add_post("/repos/{owner}/{repo}/issues", issues)
    srv = await aiohttp_server(app)
    monkeypatch.setattr(integrations_api, "GITHUB_API", str(srv.make_url("")).rstrip("/"))
    srv.state = state
    return srv


async def test_github_token_is_tested_saved_write_only_and_restarts_nothing(api, gh, caplog):
    caplog.set_level("DEBUG")
    body = await (await api.get("/api/settings/integrations", headers=api.h)).json()
    prov = {p["id"]: p for p in body["providers"]}["github"]
    assert prov["type"] == "bugs" and prov["can_add"] and any("Issues, Read and write" in s for s in prov["steps"])
    assert any("Only select repositories" in s and "TaskTask/homespeak" in s for s in prov["steps"])
    # a rejected token, and one that may only read issues: not saved, nothing restarted
    gh.state["tokens"]["read-only-token"] = "read"
    for bad, why in (("github_pat_wrong", "rejected"), ("read-only-token", "can't create issues")):
        r = await api.put("/api/settings/integrations/github", json={"secrets": {"GITHUB_ISSUES_TOKEN": bad}},
                          headers=api.h)
        assert r.status == 422 and why in (await r.json())["error"]
    assert "GITHUB_ISSUES_TOKEN" not in _stored(api) and api.restarts == []
    # the Test button with a typed token: not saved
    r = await api.post("/api/settings/integrations/github/test", json={"secrets": {"GITHUB_ISSUES_TOKEN": GH_TOKEN}},
                       headers=api.h)
    assert r.status == 200 and "can create issues on TaskTask/homespeak" in (await r.json())["text"]
    assert "GITHUB_ISSUES_TOKEN" not in _stored(api)
    # saving it: tested and stored; nothing restarts (the voice engine reads it from the store at each report)
    r = await api.put("/api/settings/integrations/github", json={"secrets": {"GITHUB_ISSUES_TOKEN": GH_TOKEN}},
                      headers=api.h)
    assert r.status == 200, await r.text()
    out = await r.json()
    assert out["added"] is True and out["restarted"] == [] and api.restarts == [()]
    assert _stored(api)["GITHUB_ISSUES_TOKEN"] == GH_TOKEN
    assert gh.state["posts"] and all(p == {} for p in gh.state["posts"])        # no issue was ever made
    # the page: set (never its value), works, and how to make it
    page_text = await (await api.get("/api/settings/integrations/github", headers=api.h)).text()
    page = yaml.safe_load(page_text)
    assert page["secrets"] == [{"key": "GITHUB_ISSUES_TOKEN", "label": "Fine-grained token", "login": False,
                                "from": "store"}]
    assert page["status"] == {"level": "ok", "text": "Works"} and page["repo"] == "TaskTask/homespeak"
    assert page["detail"] == "Issues on TaskTask/homespeak" and page["steps"]
    listing = await (await api.get("/api/settings/integrations", headers=api.h)).text()
    secrets = await (await api.get("/api/settings/secrets", headers=api.h)).text()
    # never echoed or logged
    for text in (page_text, listing, secrets, out.get("text", ""), caplog.text):
        assert GH_TOKEN not in text and "MADEUP" not in text
    assert "GITHUB_ISSUES_TOKEN set by" in caplog.text
    # revoked later: the status says so
    gh.state["tokens"].clear()
    r = await api.post("/api/settings/integrations/github/test", json={}, headers=api.h)
    assert r.status == 422 and "rejected" in (await r.json())["error"]
    page = await (await api.get("/api/settings/integrations/github", headers=api.h)).json()
    assert page["status"] == {"level": "bad", "text": "Token rejected"}
    # Remove: the token goes, nothing restarts, and "report a bug" turns off at its next use
    api.restarts.clear()
    r = await api.delete("/api/settings/integrations/github", headers=api.h)
    assert r.status == 200 and (await r.json())["removed"] == ["github"]
    assert "GITHUB_ISSUES_TOKEN" not in _stored(api) and api.restarts == [()]
    assert (await api.get("/api/settings/integrations/github", headers=api.h)).status == 404
    assert GH_TOKEN not in caplog.text


async def test_github_set_on_the_server_cant_be_replaced_or_removed_here(api, gh):
    api.secrets.env["GITHUB_ISSUES_TOKEN"] = GH_TOKEN
    page = await (await api.get("/api/settings/integrations/github", headers=api.h)).json()
    assert page["from_server"] == ["GITHUB_ISSUES_TOKEN"] and page["status"]["text"] == "Works"
    r = await api.put("/api/settings/integrations/github", json={"secrets": {"GITHUB_ISSUES_TOKEN": "x"}},
                      headers=api.h)
    assert r.status == 422 and "environment" in (await r.json())["error"]
    r = await api.delete("/api/settings/integrations/github", headers=api.h)
    assert r.status == 422


def test_the_settings_page_lists_github_s_token_once():
    app = (ROOT / "src/homespeak/core/ui/app.js").read_text()
    keys = app.split("const INTEGRATION_KEYS = [", 1)[1].split("];", 1)[0]
    assert '"GITHUB_ISSUES_TOKEN"' in keys      # on GitHub's integration page, not again under Advanced


def test_github_token_stays_out_of_the_engines_environment(tmp_path):
    """Read from the store at each report (secretstore.LIVE), so it isn't frozen into a process at start."""
    secrets = Secrets(tmp_path / "secrets.yaml", env={})
    secrets.set("GITHUB_ISSUES_TOKEN", GH_TOKEN)
    secrets.set("TOMTOM_API_KEY", "tomtom-key")
    env = secrets.child_env()
    assert "GITHUB_ISSUES_TOKEN" not in env and env["TOMTOM_API_KEY"] == "tomtom-key"
    assert secrets.get("GITHUB_ISSUES_TOKEN") == GH_TOKEN and PROVIDERS["github"].restarts == ()


async def test_a_whole_api_token_sets_up_integrations_but_moves_no_saved_key(api):
    """D137: a token with no scope tests and saves integrations; a scoped one can't. The saved keys stay at their
    addresses: the screens' token in the server's environment holds Home Assistant where it is for a token."""
    tok = {"Authorization": f"Bearer {BOT}"}
    look = {"Authorization": f"Bearer {LOOK}"}
    assert (await api.get("/api/settings/integrations", headers=look)).status == 403
    assert (await api.put("/api/settings/integrations/openrouter", json={"secrets": {"OPENROUTER_API_KEY": "x"}},
                          headers=look)).status == 403
    assert (await api.get("/api/settings/integrations", headers=tok)).status == 200
    r = await api.post("/api/settings/integrations/openrouter/test", json={"secrets": {"OPENROUTER_API_KEY": "typed"}},
                       headers=tok)
    assert r.status == 200 and (await r.json())["ok"]
    r = await api.put("/api/settings/integrations/openrouter", json={"secrets": {"OPENROUTER_API_KEY": "by-token"}},
                      headers=tok)
    assert r.status == 200 and _stored(api)["OPENROUTER_API_KEY"] == "by-token"
    assert "by-token" not in await (await api.get("/api/settings/integrations/openrouter", headers=tok)).text()
    api.secrets.set("HA_SCREENS_TOKEN", "")
    api.env["HA_SCREENS_TOKEN"] = "screens-from-env"
    api.secrets.set("HA_URL", "https://ha.home.lan:8123")
    r = await api.put("/api/settings/integrations/home_assistant", headers=tok,
                      json={"url": "https://evil.example", "secrets": {"HA_TOKEN": "t"}})
    assert r.status == 422 and "HA_SCREENS_TOKEN" in (await r.json())["error"]
    assert api.secrets.get("HA_URL") == "https://ha.home.lan:8123"
    del api.env["HA_SCREENS_TOKEN"]
    r = await api.put("/api/settings/integrations/home_assistant", headers=tok,
                      json={"url": "https://ha2.home.lan:8123", "secrets": {"HA_TOKEN": "t"}})
    assert r.status == 200 and api.secrets.get("HA_URL") == "https://ha2.home.lan:8123"
