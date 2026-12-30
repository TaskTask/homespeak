# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Homespeak phase 1: the config directory, the store and its history, the web page's API, the voice engine's
reload between turns, the control API and the supervisor."""
import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from aiohttp import web

from homespeak.core.auth import COOKIE, Sessions
from homespeak.core.secretstore import Secrets
from homespeak.core.store import Store, StoreError
from homespeak.core.web import Core
from homespeak.importer import import_voice, strip_blocks
from homespeak.voice.app import Server
from homespeak.voice.config import load_config, load_home
from homespeak.voice.control import control_app

ROOT = Path(__file__).parent.parent
HOUSE = ROOT / "evals" / "house"
ENV = {"HA_URL": "http://x:8123"}
LIVE_ENV = {**ENV, "VOICE_SCREEN": "voice_dev", "VOICE_DEVICE_AGENTS": "voice-jordan=rocky"}


@pytest.fixture
def cfgdir(tmp_path, monkeypatch):
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path / "data"))
    out = tmp_path / "config"
    import_voice(HOUSE, out, env=LIVE_ENV)
    return out


def test_import_keeps_every_agents_prompt_voice_and_device(cfgdir):
    old = load_config(HOUSE / "voice.yaml", env=LIVE_ENV)
    new = load_home(cfgdir, env=ENV)
    assert sorted(new.agents.agents) == sorted(old.agents.agents) == ["default", "rocky"]
    for a in old.agents.agents:
        assert new.prompt_for(a) == old.prompt_for(a)
        assert new.agent(a).tts == old.agent(a).tts and new.agent(a).lines == old.agent(a).lines
    assert new.prompt_hash == "93210f9ab036"                      # the default agent's, as the evals were recorded
    assert new.agents.devices == {"voice-jordan": "rocky"} and new.agents.default == "default"
    # the voice devices; a screen alone (wall-panel, #159) is a display device in devices.yaml, not a voice one
    assert {n: (d.room, d.screen) for n, d in new.devices.items()} == \
        {n: (d.room, d.screen) for n, d in old.devices.items() if "voice" in d.capabilities}
    assert "wall-panel" in new.screens
    assert new.brains == old.brains and new.features == old.features and new.tls.port == old.tls.port
    assert new.data_dir.name == "voice"


def test_strip_blocks_takes_out_what_moved():
    text = "a: 1\n# about agents\nagents:\n  x: {}\n\n  y: {}\nb: 2\nserver:\n  port: 1\n  data_dir: d\nprompt: p\n"
    assert strip_blocks(text) == "a: 1\nb: 2\nserver:\n  port: 1\n"


def test_voice_yaml_may_not_hold_agents(cfgdir):
    p = cfgdir / "voice" / "voice.yaml"
    p.write_text(p.read_text() + "\nagent: rocky\n")
    with pytest.raises(Exception, match="agents are in agents/"):
        load_home(cfgdir, env=ENV)


def test_agent_model_override_only_for_that_agent(cfgdir):
    st = Store(cfgdir)
    a = st.agent("rocky")
    st.save_agent("rocky", {**a["settings"], "llm": {"model": "anthropic/claude-sonnet-5.5"}}, a["persona"], "admin")
    c = load_home(cfgdir, env=ENV)
    rocky = c.agent("rocky").brain_cfg(c.brains["chain-haiku"])
    assert rocky["llm"]["model"] == "anthropic/claude-sonnet-5.5" and rocky["llm"]["effort"] == "low"
    assert c.agent("default").brain_cfg(c.brains["chain-haiku"])["llm"]["model"] == "anthropic/claude-haiku-5.5"


def test_store_refuses_a_save_the_engine_would_refuse(cfgdir):
    st = Store(cfgdir)
    a = st.agent("rocky")
    before = (cfgdir / "agents" / "rocky.md").read_text()
    with pytest.raises(StoreError, match="rules"):
        st.save_agent("rocky", a["settings"], "no placeholder here", "admin")
    with pytest.raises(StoreError, match="brain"):
        st.save_agent("rocky", {**a["settings"], "brain": "nope"}, a["persona"], "admin")
    with pytest.raises(StoreError, match="name"):
        st.save_agent("Bad Name", a["settings"], a["persona"], "admin")
    assert (cfgdir / "agents" / "rocky.md").read_text() == before
    assert st.history() == []


def test_history_and_restore(cfgdir):
    st = Store(cfgdir)
    a = st.agent("default")
    first = a["persona"]
    st.save_agent("default", a["settings"], first.replace("Be warm but brief", "Be warm and brief"), "admin")
    h = st.history("agents/default.")
    assert len(h) == 1 and h[0]["who"] == "admin" and "+- Never pretend" in h[0]["diff"]["agents/default.md"]
    assert st.save_agent("default", st.agent("default")["settings"], st.agent("default")["persona"], "admin")["unchanged"]
    # put back the state before the save: restore the import's text via a second save and restore the first
    st.save_agent("default", a["settings"], first, "admin")
    assert st.agent("default")["persona"] == first
    st.restore(h[0]["id"], "admin")
    assert "Be warm and brief" in st.agent("default")["persona"]
    assert len(st.history()) == 3
    with pytest.raises(StoreError):
        st.restore("../../etc", "admin")
    for bad in ("../voice/voice", "../../x", ".history"):
        with pytest.raises(StoreError):
            st.agent(bad)
        with pytest.raises(StoreError):
            st.delete_agent(bad, "admin")
        with pytest.raises(StoreError):
            st.create_agent("ok", bad, "admin")
    with pytest.raises(StoreError):
        st.commit({"../outside.yaml": "x"}, "admin", "no")
    with pytest.raises(StoreError):
        st.commit({".history/x.json": "{}"}, "admin", "no")


def test_devices_and_default_agent(cfgdir):
    st = Store(cfgdir)
    st.set_device_agent("voice-jordan", None, "admin")
    assert load_home(cfgdir, env=ENV).agents.devices == {}
    st.set_device_agent("voice-mac", "rocky", "admin")
    assert load_home(cfgdir, env=ENV).agents.devices == {"voice-mac": "rocky"}
    with pytest.raises(StoreError, match="not one of"):
        st.set_device_agent("voice-mac", "nobody", "admin")
    with pytest.raises(StoreError, match="no device"):
        st.set_device_agent("voice-nope", "rocky", "admin")
    with pytest.raises(StoreError, match="use rocky"):
        st.delete_agent("rocky", "admin")
    st.set_default_agent("rocky", "admin")
    c = load_home(cfgdir, env=ENV)
    assert c.agents.default == "rocky" and c.agents.devices == {}
    st.create_agent("night", "default", "admin")
    st.delete_agent("night", "admin")
    assert "night" not in load_home(cfgdir, env=ENV).agents.agents


def test_login_counts_each_try_before_checking(tmp_path):
    s = Sessions(tmp_path / "key", lambda: "pw")
    for _ in range(5):
        assert s.try_password("nope", "a") is False
    assert s.try_password("pw", "a") is None     # this client is locked, even with the right password
    for i in range(5):
        assert s.try_password("nope", f"b{i}") is False
    assert s.try_password("pw", "c") is None     # and everyone is, after FAIL_MAX in all
    s2 = Sessions(tmp_path / "key", lambda: "pw")
    assert s2.try_password("pw", "a") is True and s2.fails == []


def test_session_cookie_csrf_and_revoke(tmp_path):
    pw = {"v": "pw"}
    s = Sessions(tmp_path / "core" / "key", lambda: pw["v"])
    c = s.issue()
    assert s.user(c) == "admin" and s.csrf(c) and s.check_csrf(c, s.csrf(c))
    assert not s.check_csrf(c, "") and not s.check_csrf(c, s.csrf(s.issue()))     # each session its own token
    assert s.user(c.replace("admin", "root")) is None
    other = Sessions(tmp_path / "core" / "key", lambda: pw["v"])       # the other process: same key file
    assert other.user(c) == "admin"
    assert s.revoke(c) and s.user(c) is None and other.user(c) is None  # signed out everywhere
    c2 = s.issue()
    pw["v"] = "new"
    assert s.user(c2) is None                                           # a new password signs everyone out


def test_secrets_are_write_only_and_env_wins(tmp_path):
    s = Secrets(tmp_path / "secrets.yaml", env={"HA_TOKEN": "from-env"})
    s.set("OPENROUTER_API_KEY", "sk-store")
    s.set("HA_TOKEN", "from-store")
    assert (tmp_path / "secrets.yaml").stat().st_mode & 0o777 == 0o600
    assert s.get("HA_TOKEN") == "from-env" and s.get("OPENROUTER_API_KEY") == "sk-store"
    st = s.status()
    assert st["HA_TOKEN"]["from"] == "environment" and st["OPENROUTER_API_KEY"]["from"] == "store"
    assert "sk-store" not in json.dumps(st)
    assert s.child_env() == {"OPENROUTER_API_KEY": "sk-store"}
    with pytest.raises(KeyError):
        s.set("ANYTHING", "x")


# ---------------------------------------------------------------- the web API
@pytest.fixture
async def web_client(cfgdir, tmp_path, aiohttp_client, monkeypatch):
    reloads = []

    async def reload(req):
        assert req.headers["Authorization"] == "Bearer tok"
        reloads.append(1)
        return web.json_response({"ok": True, "agent": "default", "device_agents": {}, "restart_needed_for": []})

    async def status(req):
        return web.json_response({"devices": {"voice-jordan": {"connected": True}}, "ha": True})

    chats = []

    async def chat(req):
        assert req.headers["Authorization"] == "Bearer tok"
        if req.path == "/chat/audio":
            chats.append({"pcm": len(await req.read()), "agent": req.query["agent"], "user": req.query["user"]})
        else:
            chats.append(await req.json())
        resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
        await resp.prepare(req)
        for ev in ({"t": "heard", "text": "x"}, {"t": "delta", "text": "Done."}, {"t": "done", "text": "Done."}):
            await resp.write((json.dumps(ev) + "\n").encode())
        await resp.write_eof()
        return resp

    async def speak(req):
        return web.Response(body=b"RIFF....WAVE", content_type="audio/wav")

    streams = []

    async def stream(req):
        """The voice engine's /chat/stream, scripted: partial words while audio comes, the rest on "stop"."""
        assert req.headers["Authorization"] == "Bearer tok"
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        got = {"query": dict(req.query), "bytes": 0, "texts": []}
        streams.append(got)
        async for m in ws:
            if m.type == web.WSMsgType.BINARY:
                got["bytes"] += len(m.data)
                await ws.send_str(json.dumps({"t": "partial", "text": "turn on"}))
            else:
                got["texts"].append(json.loads(m.data))
                if got["texts"][-1]["t"] == "stop":
                    for ev in ({"t": "listened"}, {"t": "heard", "text": "turn on the lamp"},
                               {"t": "delta", "text": "Done."}, {"t": "done", "text": "Done."}):
                        await ws.send_str(json.dumps(ev))
                    break
                if got["texts"][-1]["t"] == "cancel":
                    break
        await ws.close()
        return ws

    ctl = web.Application()
    ctl.router.add_get("/chat/stream", stream)
    ctl.router.add_post("/reload", reload)
    ctl.router.add_get("/status", status)
    ctl.router.add_post("/chat", chat)
    ctl.router.add_post("/chat/audio", chat)
    ctl.router.add_post("/speak", speak)
    ctl_client = await aiohttp_client(ctl)
    monkeypatch.setattr("homespeak.core.web.read_token", lambda: "tok")
    from homespeak.voice.auth import hash_token
    secrets = Secrets(tmp_path / "data" / "secrets.yaml",
                      env={"ADMIN_PASSWORD": "pw", "API_TOKENS": f"bot={hash_token(AGENT_TOKEN)},other={'0' * 64},"
                                                         f"scoped={hash_token(SCOPED_TOKEN)}:screens+agents+events+timers"})
    core = Core(Store(cfgdir), secrets, Sessions(tmp_path / "data" / "key", lambda: secrets.get("ADMIN_PASSWORD")),
                control_url=str(ctl_client.make_url("")).rstrip("/"))
    client = await aiohttp_client(core.app())
    client.reloads = reloads
    client.chats = chats
    client.streams = streams
    return client


H = {"X-Homespeak": "1"}


async def signin(c) -> dict:
    """Sign in; the headers a write needs (the custom header and the session's CSRF token)."""
    r = await c.post("/api/login", json={"password": "pw"}, headers=H)
    assert r.status == 200
    return {**H, "X-CSRF-Token": (await r.json())["csrf"]}


AGENT_TOKEN = "agent-token-for-tests-0123456789"
T = {"Authorization": f"Bearer {AGENT_TOKEN}"}
SCOPED_TOKEN = "scoped-token-for-tests-0123456789"
S = {"Authorization": f"Bearer {SCOPED_TOKEN}"}    # every scope but conversations: still not the settings (D137)


async def test_web_login_and_csrf(web_client):
    c = web_client
    assert (await c.get("/api/agents")).status == 401
    assert (await (await c.get("/api/me")).json()) == {"user": None, "password_set": True, "version": "0.1.0"}
    r = await c.get("/", allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "signin"          # the sign-in page, not a pop-up
    r = await c.get("/signin")
    assert r.status == 200 and "WWW-Authenticate" not in r.headers and 'type="password"' in await r.text()
    assert r.headers["X-Frame-Options"] == "DENY" and "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert (await c.post("/api/login", json={"password": "pw"})).status == 403    # no custom header: not from our page
    assert (await c.post("/api/login", json={"password": "nope"}, headers=H)).status == 401
    r = await c.post("/api/login", json={"password": "pw"}, headers=H)
    assert r.status == 200 and COOKIE in r.cookies
    m = r.cookies[COOKIE]
    assert m["httponly"] and m["samesite"] == "Lax" and m["path"] == "/"
    csrf = (await r.json())["csrf"]
    me = await (await c.get("/api/me")).json()
    assert me["user"] == "admin" and me["csrf"] == csrf
    assert (await c.get("/api/agents")).status == 200
    assert (await c.get("/", allow_redirects=False)).status == 200
    assert (await c.get("/signin", allow_redirects=False)).status == 303
    put = ("/api/devices/voice-mac/agent", {"agent": "rocky"})
    assert (await c.put(put[0], json=put[1])).status == 403                         # no header
    assert (await c.put(put[0], json=put[1], headers=H)).status == 403              # no CSRF token
    assert (await c.put(put[0], json=put[1], headers={**H, "X-CSRF-Token": "x" * 43})).status == 403
    assert (await c.put(put[0], json=put[1], headers={**H, "X-CSRF-Token": csrf})).status == 200
    assert (await c.get("/healthz")).status == 200
    for p in ("/manifest.webmanifest", "/favicon.ico", "/ui/icon.svg", "/ui/apple-touch-icon.png"):
        assert (await c.get(p)).status == 200, p
    # sign out: the session is revoked on the server, so the old cookie is no good even if sent again
    old = c.session.cookie_jar.filter_cookies(c.make_url("/"))[COOKIE].value
    assert (await c.post("/api/logout", headers={**H, "X-CSRF-Token": csrf})).status == 200
    c.session.cookie_jar.update_cookies({COOKIE: old})
    assert (await c.get("/api/agents")).status == 401


async def test_web_secure_cookie_behind_a_tls_proxy(web_client):
    r = await web_client.post("/api/login", json={"password": "pw"}, headers={**H, "X-Forwarded-Proto": "https"})
    assert r.cookies[COOKIE]["secure"]


async def test_web_chat_relays_the_voice_engines_events(web_client):
    c = web_client
    assert (await c.post("/api/chat", json={"text": "hi"}, headers=H)).status == 401
    h = await signin(c)
    assert (await c.post("/api/chat", json={"text": "hi"}, headers=H)).status == 403        # CSRF
    r = await c.post("/api/chat", json={"text": "turn on the lamp", "agent": "rocky", "conversation": "c9"}, headers=h)
    assert r.status == 200 and r.headers["Content-Type"].startswith("application/x-ndjson")
    lines = [json.loads(x) for x in (await r.text()).splitlines()]
    assert [x["t"] for x in lines] == ["heard", "delta", "done"]
    assert c.chats[-1] == {"user": "admin", "agent": "rocky", "text": "turn on the lamp", "conversation": "c9"}
    assert (await c.post("/api/chat", json={"text": ""}, headers=h)).status == 400
    r = await c.post("/api/chat/audio?agent=default&conversation=c9", data=b"\0\0" * 1600,
                     headers={**h, "Content-Type": "application/octet-stream"})
    assert r.status == 200 and c.chats[-1] == {"pcm": 3200, "agent": "default", "user": "admin"}
    assert (await c.post("/api/chat/audio", data=b"\0" * 3, headers=h)).status == 400
    r = await c.post("/api/chat/speak", json={"agent": "rocky", "text": "Hi."}, headers=h)
    assert r.status == 200 and r.headers["Content-Type"] == "audio/wav"
    assert (await c.post("/api/chat", json={"text": "hi"}, headers=T)).status == 403        # not with an API token


async def test_web_chat_stream_relays_the_mic_and_the_live_words(web_client):
    """Tap to talk: a websocket the page opens once its mic is on. Signed in only, the CSRF token in the first
    message (a websocket can't carry headers), then mic audio up and the turn's events (live words first) down."""
    c = web_client
    assert (await c.get("/api/chat/stream")).status == 401                    # not signed in: no upgrade
    h = await signin(c)
    ws = await c.ws_connect("/api/chat/stream")
    await ws.send_str(json.dumps({"t": "start", "csrf": "wrong", "agent": "rocky"}))
    assert json.loads((await ws.receive()).data)["message"].startswith("bad or missing CSRF")
    await ws.receive()
    assert ws.closed and not c.streams

    ws = await c.ws_connect("/api/chat/stream")
    await ws.send_str(json.dumps({"t": "start", "csrf": h["X-CSRF-Token"], "agent": "rocky", "conversation": "c7"}))
    await ws.send_bytes(b"\0\0" * 1600)
    assert json.loads((await ws.receive()).data) == {"t": "partial", "text": "turn on"}      # live, before the end
    await ws.send_str(json.dumps({"t": "stop"}))
    events = [json.loads(m.data) async for m in ws]
    assert [e["t"] for e in events] == ["listened", "heard", "delta", "done"]
    s = c.streams[-1]
    assert s["query"] == {"user": "admin", "agent": "rocky", "conversation": "c7"} and s["bytes"] == 3200
    assert s["texts"] == [{"t": "stop"}]

    ws = await c.ws_connect("/api/chat/stream")                      # cancel reaches the engine too
    await ws.send_str(json.dumps({"t": "start", "csrf": h["X-CSRF-Token"]}))
    await ws.send_str(json.dumps({"t": "cancel"}))
    async for _ in ws:
        pass
    await asyncio.sleep(0.05)
    assert c.streams[-1]["texts"] == [{"t": "cancel"}]
    r = await c.get("/api/chat/stream", headers={**T, "Connection": "Upgrade", "Upgrade": "websocket",
                                                 "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "x" * 22 + "=="})
    assert r.status == 403                                            # not with an API token


async def test_web_save_agent_reloads_voice(web_client, cfgdir):
    c = web_client
    H = await signin(c)
    d = await (await c.get("/api/agents")).json()
    rocky = next(a for a in d["agents"] if a["name"] == "rocky")
    assert rocky["used_by"] == ["voice-jordan"] and "chain-haiku" in d["options"]["brains"]
    settings = {**rocky["settings"], "human_name": "Sam"}
    r = await c.put("/api/agents/rocky", json={"settings": settings, "persona": rocky["persona"]}, headers=H)
    body = await r.json()
    assert r.status == 200 and body["reload"]["ok"] and c.reloads == [1]
    assert load_home(cfgdir, env=ENV).agent("rocky").human_name == "Sam"
    r = await c.put("/api/agents/rocky", json={"settings": settings, "persona": "no rules"}, headers=H)
    assert r.status == 422 and "rules" in (await r.json())["error"] and c.reloads == [1]
    r = await c.put("/api/devices/voice-mac/agent", json={"agent": "rocky"}, headers=H)
    assert r.status == 200 and load_home(cfgdir, env=ENV).agents.devices["voice-mac"] == "rocky"
    hist = await (await c.get("/api/history?path=agents/rocky.")).json()
    assert len(hist["history"]) == 1
    s = await (await c.get("/api/settings/secrets")).json()
    assert s["secrets"]["ADMIN_PASSWORD"]["from"] == "environment"
    assert (await c.put("/api/settings/secrets/OPENROUTER_API_KEY", json={"value": "sk-zz-secret"}, headers=H)).status == 200
    assert "sk-zz-secret" not in await (await c.get("/api/settings/secrets")).text()


async def test_web_agent_token(web_client, cfgdir):
    """An agent with an API token reads, validates and saves agents and device agents with no cookie and no
    X-Homespeak header; a wrong token is refused outright. A whole-API token also uses the settings (D137): it sets
    secrets (never reads them back), API_TOKENS too; a scoped token never reaches them."""
    c = web_client
    assert (await c.get("/api/agents", headers={"Authorization": "Bearer nope"})).status == 401
    assert (await c.get("/api/agents", headers={"Authorization": "Bearer " + "x" * 40})).status == 401
    assert (await (await c.get("/api/me", headers=T)).json())["user"] == "api:bot"
    rocky = (await (await c.get("/api/agents/rocky", headers=T)).json())["agent"]
    assert rocky["used_by"] == ["voice-jordan"]
    assert (await c.get("/api/agents/nobody", headers=T)).status == 404
    settings = {**rocky["settings"], "human_name": "Sam"}
    r = await c.post("/api/agents/rocky/validate", json={"settings": settings, "persona": "no rules"}, headers=T)
    assert r.status == 422 and "rules" in (await r.json())["error"]
    r = await c.post("/api/agents/rocky/validate", json={"settings": {**settings, "brain": "nope"},
                                                          "persona": rocky["persona"]}, headers=T)
    assert r.status == 422
    r = await c.post("/api/agents/rocky/validate", json={"settings": settings, "persona": rocky["persona"]}, headers=T)
    assert r.status == 200 and c.reloads == []
    assert load_home(cfgdir, env=ENV).agent("rocky").human_name != "Sam"          # validate wrote nothing
    r = await c.put("/api/agents/rocky", json={"settings": settings, "persona": rocky["persona"]}, headers=T)
    assert r.status == 200 and c.reloads == [1]
    assert load_home(cfgdir, env=ENV).agent("rocky").human_name == "Sam"
    r = await c.put("/api/devices/voice-mac/agent", json={"agent": "rocky"}, headers=T)
    assert r.status == 200 and load_home(cfgdir, env=ENV).agents.devices["voice-mac"] == "rocky"
    hist = (await (await c.get("/api/history?path=devices.yaml", headers=T)).json())["history"]
    assert hist[0]["who"] == "api:bot"
    assert (await c.get("/api/settings/secrets", headers=S)).status == 403
    assert (await c.put("/api/settings/secrets/OPENROUTER_API_KEY", json={"value": "x"}, headers=S)).status == 403
    assert (await c.put("/api/settings/night", json={"start": "22:00", "end": "07:00"}, headers=S)).status == 403
    assert (await c.post("/api/settings/integrations/openrouter/test", json={}, headers=S)).status == 403
    assert (await c.post("/api/chat", json={"text": "hi"}, headers=T)).status == 403      # still a person's (D26)
    assert (await c.get("/api/pairing", headers=T)).status == 403
    r = await c.put("/api/settings/secrets/OPENROUTER_API_KEY", json={"value": "sk-tok-secret"}, headers=T)
    assert r.status == 200 and (await r.json())["ok"]
    s = await (await c.get("/api/settings/secrets", headers=T)).json()
    assert s["secrets"]["OPENROUTER_API_KEY"]["from"] == "store" and "sk-tok-secret" not in json.dumps(s)
    assert (await c.get("/api/settings/integrations", headers=T)).status == 200
    assert (await c.get("/api/settings/household", headers=T)).status == 200
    r = await c.put("/api/settings/night", json={"start": "22:30", "end": "06:45"}, headers=T)
    assert r.status == 200
    hist = (await (await c.get("/api/history?path=voice/voice.yaml", headers=T)).json())["history"]
    assert hist[0]["who"] == "api:bot"
    # dot segments land on the person-only path (403) or on nothing (404), never past the guard
    assert (await c.post("/api/settings/../chat", json={"text": "hi"}, headers=T)).status in (403, 404)
    assert (await c.post("/api/settings/%2E%2E/chat", json={"text": "hi"}, headers=T)).status in (403, 404)
    # the whole API sets the tokens too (here the server's environment holds them, and it still wins)
    r = await c.put("/api/settings/secrets/API_TOKENS", json={"value": f"next={'1' * 64}"}, headers=T)
    assert r.status == 200
    assert (await c.get("/api/agents", headers=T)).status == 200


async def test_web_locked_without_password(cfgdir, tmp_path, aiohttp_client):
    secrets = Secrets(tmp_path / "s.yaml", env={})
    core = Core(Store(cfgdir), secrets, Sessions(tmp_path / "key", lambda: secrets.get("ADMIN_PASSWORD")))
    c = await aiohttp_client(core.app())
    assert (await c.post("/api/login", json={"password": ""}, headers=H)).status == 401
    assert (await (await c.get("/api/me")).json())["password_set"] is False


# ---------------------------------------------------------------- reload in the voice engine
def _server(cfg):
    made = []
    factory = SimpleNamespace(clear=lambda: made.append("cleared"))
    hub = SimpleNamespace(satellites={}, screens={}, brain_factory=factory)
    srv = Server(cfg, SimpleNamespace(ha=SimpleNamespace(connected=True), exposure=SimpleNamespace(entities={})),
                 hub, None, None)
    return srv, hub, made


async def test_reload_waits_for_the_turn_and_swaps_agents(cfgdir):
    cfg = load_home(cfgdir, env=ENV)
    srv, hub, made = _server(cfg)
    sat = SimpleNamespace(turn=object(), secure=True, fw="")
    hub.satellites["voice-jordan"] = sat
    dev = cfg.devices["voice-jordan"]
    Store(cfgdir).set_device_agent("voice-jordan", "default", "admin")
    task = asyncio.create_task(srv.reload(load_home(cfgdir, env=ENV), idle_poll_s=0.01))
    await asyncio.sleep(0.05)
    assert not task.done() and cfg.agents.for_device("voice-jordan").name == "rocky"     # mid-turn: unchanged
    sat.turn = None
    r = await asyncio.wait_for(task, 1)
    assert r["ok"] and r["device_agents"] == {} and r["restart_needed_for"] == []
    assert cfg.agents.for_device("voice-jordan").name == "default" and dev.agent is None and made == ["cleared"]
    assert srv.status()["devices"]["voice-jordan"]["agent"] == "default"


async def test_reload_reports_device_changes_needing_a_restart(cfgdir):
    cfg = load_home(cfgdir, env=ENV)
    srv, _, _ = _server(cfg)
    d = yaml.safe_load((cfgdir / "devices.yaml").read_text())
    d["devices"]["voice-jordan"]["room"] = "office"
    (cfgdir / "devices.yaml").write_text(yaml.safe_dump(d))
    r = await srv.reload(load_home(cfgdir, env=ENV))
    assert r["restart_needed_for"] == ["voice-jordan"]


async def test_reload_adds_new_devices_and_screens_without_a_restart(cfgdir):
    """A device just paired must be able to connect: additions apply at reload (pairing, step 1)."""
    cfg = load_home(cfgdir, env=ENV)
    srv, _, _ = _server(cfg)
    d = yaml.safe_load((cfgdir / "devices.yaml").read_text())
    d["devices"]["voice-new"] = {"capabilities": ["voice"], "room": "bedroom"}
    d["devices"]["panel-new"] = {"capabilities": ["display"], "room": "kitchen"}
    (cfgdir / "devices.yaml").write_text(yaml.safe_dump(d))
    r = await srv.reload(load_home(cfgdir, env=ENV))
    assert r["restart_needed_for"] == []
    assert cfg.device("voice-new") is not None and cfg.device("voice-new").room == "bedroom"
    assert "panel-new" in cfg.screens and cfg.screen_areas["panel-new"] == "kitchen"
    # a screen given to a voice device that had none applies now too; a room change still needs a restart
    d["devices"]["voice-new"]["screen"] = "voice-new-screen"
    d["devices"]["voice-new"]["capabilities"] = ["voice", "display"]
    (cfgdir / "devices.yaml").write_text(yaml.safe_dump(d))
    r = await srv.reload(load_home(cfgdir, env=ENV))
    assert r["restart_needed_for"] == [] and cfg.device("voice-new").screen == "voice-new-screen"
    assert cfg.screens["voice-new-screen"] == "voice-new"


async def test_reload_moves_and_removes_a_screen_pairing_without_a_restart(cfgdir):
    """#222 (the #128 bench run, Dec 28): a changed or removed screen pairing waited for a restart ("needs a
    restart for devices [...]"), so a device kept a screen it no longer had. It applies at the reload now, and a
    linked screen whose voice device changed takes the new one."""
    cfg = load_home(cfgdir, env=ENV)
    srv, hub, _ = _server(cfg)
    relinked = []

    async def screen_paired(name):
        relinked.append((name, cfg.screens.get(name)))
    hub.screen_paired = screen_paired
    d = yaml.safe_load((cfgdir / "devices.yaml").read_text())
    # the screen moves from voice-jordan to voice-mac
    d["devices"]["voice-jordan"].pop("screen")
    d["devices"]["voice-mac"]["screen"] = "voice_dev"
    (cfgdir / "devices.yaml").write_text(yaml.safe_dump(d))
    r = await srv.reload(load_home(cfgdir, env=ENV))
    assert r["restart_needed_for"] == []
    assert cfg.device("voice-jordan").screen is None and cfg.device("voice-mac").screen == "voice_dev"
    assert cfg.screens["voice_dev"] == "voice-mac" and relinked == [("voice_dev", "voice-mac")]
    # and is taken away: the screen stays known, with no voice device
    d["devices"]["voice-mac"].pop("screen")
    (cfgdir / "devices.yaml").write_text(yaml.safe_dump(d))
    r = await srv.reload(load_home(cfgdir, env=ENV))
    assert r["restart_needed_for"] == [] and cfg.device("voice-mac").screen is None
    assert cfg.screens["voice_dev"] == "" and relinked[-1] == ("voice_dev", "")
    # a reload that changes no pairing relinks nothing
    n = len(relinked)
    await srv.reload(load_home(cfgdir, env=ENV))
    assert len(relinked) == n and srv.voices_off == set() and srv.screens_off == set()
    # the display turned off and a voice taken out: neither links until they are back (#221), no restart
    closed = []
    hub.screens["voice_dev"] = SimpleNamespace(link=SimpleNamespace(close=lambda **kw: closed.append(kw) or _done()))
    del d["devices"]["voice_dev"]
    del d["devices"]["voice-mac"]
    (cfgdir / "devices.yaml").write_text(yaml.safe_dump(d))
    await srv.reload(load_home(cfgdir, env=ENV))
    assert srv.screens_off == {"voice_dev"} and srv.voices_off == {"voice-mac"}
    assert [c["code"] for c in closed] == [4006]
    d["devices"]["voice-mac"] = {"capabilities": ["voice"], "room": "bedroom"}
    (cfgdir / "devices.yaml").write_text(yaml.safe_dump(d))
    await srv.reload(load_home(cfgdir, env=ENV))
    assert srv.voices_off == set() and srv.screens_off == {"voice_dev"}
    assert [c["code"] for c in closed] == [4006, 4006]     # every reload closes what is off and still linked


async def _done():
    return None


async def test_control_api_needs_the_token(cfgdir, aiohttp_client):
    cfg = load_home(cfgdir, env=ENV)
    srv, _, _ = _server(cfg)
    c = await aiohttp_client(control_app(srv, lambda: load_home(cfgdir, env=ENV), "tok"))
    assert (await c.post("/reload")).status == 401
    assert (await c.post("/reload", headers={"Authorization": "Bearer nope"})).status == 401
    r = await c.post("/reload", headers={"Authorization": "Bearer tok"})
    assert r.status == 200 and (await r.json())["ok"]
    (cfgdir / "agents" / "default.md").write_text("broken")
    r = await c.post("/reload", headers={"Authorization": "Bearer tok"})
    assert r.status == 422 and "rules" in (await r.json())["error"]
    assert (await c.get("/status", headers={"Authorization": "Bearer tok"})).status == 200
    assert control_app(srv, lambda: None, "") is not None
    c2 = await aiohttp_client(control_app(srv, lambda: None, ""))
    assert (await c2.get("/status", headers={"Authorization": "Bearer "})).status == 401


# ---------------------------------------------------------------- the supervisor
async def test_supervisor_restarts_a_process_that_exits(monkeypatch, tmp_path):
    from homespeak import supervisor as sup
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path))
    starts = []

    class P:
        def __init__(self, code):
            self.pid, self.returncode, self.code = len(starts), None, code

        async def wait(self):
            await asyncio.sleep(0.01)
            self.returncode = self.code
            return self.code

    async def fake_exec(*args, env=None):
        starts.append(args[-1])
        return P(1)

    monkeypatch.setattr(sup.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(sup, "BACKOFF_MAX_S", 0.02)
    s = sup.Supervisor(("screens",))
    t = asyncio.create_task(s.keep("screens"))
    await asyncio.sleep(0.3)
    s.stopping.set()
    await asyncio.wait_for(t, 1)
    assert len(starts) >= 3 and set(starts) == {"screens"}


def test_example_config_loads():
    c = load_home(ROOT / "config.example", env=ENV)
    assert sorted(c.agents.agents) == ["default", "rocky"] and c.prompt_path.name == "base.md"


def test_one_device_record_whatever_it_can_do(cfgdir):
    d = yaml.safe_load((cfgdir / "devices.yaml").read_text())
    assert d["devices"]["voice-jordan"]["capabilities"] == ["voice"]
    assert d["devices"]["voice_dev"]["capabilities"] == ["display"]        # the paired screen, a record of its own
    d["devices"]["both"] = {"capabilities": ["voice", "display"], "room": "bedroom", "board": "rpi",
                            "sensors": ["light", "presence"]}
    d["devices"]["old"] = {"kind": "voice", "room": "bedroom"}
    (cfgdir / "devices.yaml").write_text(yaml.safe_dump(d))
    c = load_home(cfgdir, env=ENV)
    assert sorted(c.devices) == ["both", "old", "voice-jordan", "voice-mac"] and "voice_dev" in c.screens
    with pytest.raises(StoreError, match="no voice"):
        Store(cfgdir).set_device_agent("voice_dev", "rocky", "admin")
    d["devices"]["odd"] = {"capabilities": ["teleport"], "room": "x"}
    (cfgdir / "devices.yaml").write_text(yaml.safe_dump(d))
    with pytest.raises(Exception, match="capabilities"):
        load_home(cfgdir, env=ENV)


def test_control_token_refuses_a_shared_run_directory(tmp_path):
    from homespeak.voice.control import make_token, read_token
    good = tmp_path / "run" / "control.token"
    tok = make_token(good)
    assert read_token(good) == tok and (good.stat().st_mode & 0o777) == 0o600
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o777)
    shared.chmod(0o777)
    with pytest.raises(SystemExit):
        make_token(shared / "control.token")
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "run")
    with pytest.raises(SystemExit):
        make_token(link / "control.token")


def test_agents_ui_omits_device_usage_labels_but_keeps_delete_guard():
    js = (ROOT / "src" / "homespeak" / "core" / "ui" / "app.js").read_text(encoding="utf-8")
    assert "on ${a.used_by" not in js
    assert "Answers on ${a.used_by" not in js
    assert "No device uses it yet" not in js
    assert '"no device"' not in js
    assert "disabled: a.default || a.used_by.length > 0" in js


async def test_a_whole_api_token_can_not_restore_firmware_settings_or_set_a_key_s_server(web_client, cfgdir):
    """D137 opens the settings, not the rules that keep a saved key at its address or a restore from changing a
    device's updates (D133: a whole-API token sets those with PUT /api/firmware/settings instead)."""
    c = web_client
    st = Store(cfgdir)
    first = st.set_device_firmware("voice-jordan", "ryan", updates=True)
    st.set_device_firmware("voice-jordan", "ryan", updates=False)
    r = await c.post(f"/api/history/{first['id']}/restore", headers=T)
    assert r.status == 422 and "firmware" in (await r.json())["error"]
    r = await c.put("/api/settings/secrets/IMMICH_KEY_URL", json={"value": "https://evil.example"}, headers=T)
    assert r.status == 422
    H = await signin(c)
    assert (await c.put("/api/settings/secrets/MQTT_HOST", json={"value": "mqtt.lan"}, headers=H)).status == 200
    assert (await c.put("/api/settings/secrets/MQTT_PASSWORD", json={"value": "pw"}, headers=H)).status == 200
    r = await c.put("/api/settings/secrets/MQTT_HOST", json={"value": "evil.example"}, headers=T)
    assert r.status == 422 and "MQTT_PASSWORD" in (await r.json())["error"]
    assert (await c.put("/api/settings/secrets/MQTT_HOST", json={"value": "mqtt.lan"}, headers=T)).status == 200
    assert (await c.put("/api/settings/secrets/MQTT_PASSWORD", json={"value": ""}, headers=T)).status == 200
    assert (await c.put("/api/settings/secrets/MQTT_HOST", json={"value": "mqtt2.lan"}, headers=T)).status == 200
