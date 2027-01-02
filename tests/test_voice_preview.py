# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The agent editor's voice preview (D66): the form's unsaved voice says a short sample. The voice engine speaks it
(webchat.preview, control /speak/preview); core checks who asks, caches by voice, settings and text, and rate-limits
each person (core/previews.py, /api/chat/voice-preview)."""
import io
import wave

import pytest
from aiohttp import web

from homespeak.core.auth import Sessions
from homespeak.core.previews import PreviewCache, PreviewLimit
from homespeak.core.secretstore import Secrets
from homespeak.core.store import Store
from homespeak.core.web import Core
from homespeak.voice.agents import AgentError, preview_tts
from homespeak.voice.speech.fake import FakeTTS
from homespeak.voice.webchat import ChatError
from test_homespeak import AGENT_TOKEN, H, T, cfgdir, signin  # noqa: F401 (fixtures)
from test_webchat import make_chat  # noqa: F401 (fixture)


# ---------------------------------------------------------------- the voice a preview may ask for
def test_preview_tts_keeps_only_checked_keys():
    assert preview_tts(None) == {} and preview_tts({}) == {} and preview_tts({"vendor": ""}) == {}
    assert preview_tts({"vendor": "elevenlabs", "voice": "21m00Tcm4TlvDq8ikWAM", "model": "", "speed": "1.1",
                        "temperature": 0.3, "fallback": {"vendor": "x"}}) == {
        "vendor": "elevenlabs", "voice": "21m00Tcm4TlvDq8ikWAM", "speed": 1.1}
    assert preview_tts({"vendor": "fish", "voice": "6dd07916890445e59c5f019ad0fc7879", "model": "s2.1-pro-free",
                        "speed": 1.1, "temperature": 0.5, "latency": "normal"}) == {
        "vendor": "fish", "voice": "6dd07916890445e59c5f019ad0fc7879", "model": "s2.1-pro-free",
        "temperature": 0.5, "latency": "normal"}


@pytest.mark.parametrize("raw", [
    {"vendor": "openai", "voice": "x"},
    {"vendor": "elevenlabs", "voice": ""},
    {"vendor": "elevenlabs", "voice": "../../v1/user"},
    {"vendor": "elevenlabs", "voice": "abc?x=1"},
    {"vendor": "elevenlabs", "voice": "a" * 129},
    {"vendor": "elevenlabs", "voice": "abc", "model": "m/../x"},
    {"vendor": "elevenlabs", "voice": "abc", "speed": 3},
    {"vendor": "elevenlabs", "voice": "abc", "speed": "fast"},
    {"vendor": "fish", "voice": "abc", "latency": "instant"},
    "elevenlabs",
])
def test_preview_tts_refuses_what_could_reach_anything_else(raw):
    with pytest.raises(AgentError):
        preview_tts(raw)


# ---------------------------------------------------------------- the voice engine speaks it
async def test_engine_preview_speaks_in_the_unsaved_voice_without_a_fallback(make_chat, monkeypatch):  # noqa: F811
    chat = make_chat([])
    made = []

    def fake_make_tts(cfg, local_fallback=True):
        assert local_fallback is False                  # nor the local voice behind it (D154)
        made.append(cfg)
        return FakeTTS()
    monkeypatch.setattr("homespeak.voice.brains.factory.make_tts", fake_make_tts)
    wav = await chat.preview(None, {"vendor": "fish", "voice": "abc"}, "Hello there friend.")
    with wave.open(io.BytesIO(wav)) as w:
        assert w.getframerate() == 16000 and w.getnframes() == 3 * 320
    assert made == [{"vendor": "fish", "voice": "abc"}]                      # no fallback: a failure shows
    with pytest.raises(ChatError):
        await chat.preview(None, {"vendor": "fish", "voice": "abc"}, "x" * 301)
    with pytest.raises(ChatError):
        await chat.preview(None, {"vendor": "fish", "voice": "abc"}, "  ")
    with pytest.raises(ChatError):
        await chat.preview("nobody", {"vendor": "fish", "voice": "abc"}, "Hi.")


async def test_engine_preview_server_default_is_the_brains_own_voice(make_chat, cfg, monkeypatch):  # noqa: F811
    chat = make_chat([])
    made = []
    monkeypatch.setattr("homespeak.voice.brains.factory.make_tts", lambda c, **_: made.append(c) or FakeTTS())
    with pytest.raises(ChatError, match="no voice of its own"):
        await chat.preview(None, {}, "Hi.")
    cfg.brains[cfg.brain] = {**cfg.brains[cfg.brain], "tts": {"vendor": "elevenlabs", "voice": "own",
                                                              "fallback": {"vendor": "elevenlabs", "voice": "x"}}}
    await chat.preview(None, {}, "Hi.")
    assert made == [{"vendor": "elevenlabs", "voice": "own"}]


async def test_engine_preview_provider_failure_is_raised(make_chat, monkeypatch):  # noqa: F811
    chat = make_chat([])

    class Broken:
        async def synthesize(self, text):
            raise RuntimeError("tts 401: invalid_api_key")
            yield b""
    monkeypatch.setattr("homespeak.voice.brains.factory.make_tts", lambda c, **_: Broken())
    with pytest.raises(RuntimeError, match="401"):
        await chat.preview(None, {"vendor": "elevenlabs", "voice": "abc"}, "Hi.")


# ---------------------------------------------------------------- core: cache and limit
def test_cache_keeps_by_voice_settings_and_text_and_expires():
    now = [0.0]
    c = PreviewCache(clock=lambda: now[0])
    k1 = PreviewCache.key({"vendor": "fish", "voice": "a"}, "Hi.")
    assert k1 == PreviewCache.key({"voice": "a", "vendor": "fish"}, "Hi.")                 # order doesn't matter
    assert k1 != PreviewCache.key({"vendor": "fish", "voice": "a", "temperature": 0.5}, "Hi.")
    assert k1 != PreviewCache.key({"vendor": "fish", "voice": "a"}, "Hi!")
    assert PreviewCache.key({}, "Hi.", "rocky") != PreviewCache.key({}, "Hi.", "default")
    c.put(k1, b"wav1")
    assert c.get(k1) == b"wav1"
    now[0] = PreviewCache.TTL_S + 1
    assert c.get(k1) is None and len(c) == 0


def test_cache_drops_the_oldest_past_its_size():
    c = PreviewCache()
    c.MAX_ENTRIES = 2
    for i in range(3):
        c.put(str(i), b"x")
    assert c.get("0") is None and c.get("1") == b"x" and c.get("2") == b"x"
    c.MAX_BYTES = 10
    c.put("big", b"y" * 10)
    assert len(c) == 1 and c.get("big")


def test_limit_per_person_per_minute_and_hour():
    now = [0.0]
    lim = PreviewLimit(clock=lambda: now[0])
    assert all(lim.take("a") == 0 for _ in range(PreviewLimit.PER_MINUTE))
    assert lim.take("a") == 60
    assert lim.take("b") == 0                                                     # each person their own
    now[0] = 30
    assert lim.take("a") == 30
    for minute in range(1, 7):
        now[0] = minute * 61.0
        while lim.take("a") == 0:
            pass
    assert lim.take("a") > 60                                                     # the hour's cap now


# ---------------------------------------------------------------- core: the page's endpoint
@pytest.fixture
async def preview_client(cfgdir, tmp_path, aiohttp_client, monkeypatch):  # noqa: F811
    calls = []
    fail = {}

    async def speak_preview(req):
        assert req.headers["Authorization"] == "Bearer tok"
        calls.append(await req.json())
        if fail:
            return web.json_response({"ok": False, "error": fail["error"]}, status=fail["status"])
        return web.Response(body=b"RIFF....WAVE" + str(len(calls)).encode(), content_type="audio/wav")

    ctl = web.Application()
    ctl.router.add_post("/speak/preview", speak_preview)
    ctl_client = await aiohttp_client(ctl)
    monkeypatch.setattr("homespeak.core.web.read_token", lambda: "tok")
    from homespeak.voice.auth import hash_token
    secrets = Secrets(tmp_path / "data" / "secrets.yaml",
                      env={"ADMIN_PASSWORD": "pw", "API_TOKENS": f"bot={hash_token(AGENT_TOKEN)}"})
    core = Core(Store(cfgdir), secrets, Sessions(tmp_path / "data" / "key", lambda: secrets.get("ADMIN_PASSWORD")),
                control_url=str(ctl_client.make_url("")).rstrip("/"))
    client = await aiohttp_client(core.app())
    client.calls, client.fail, client.core = calls, fail, core
    return client


ELEVEN = {"vendor": "elevenlabs", "voice": "21m00Tcm4TlvDq8ikWAM", "model": "eleven_flash_v2_5", "speed": 1.05}
FISH = {"vendor": "fish", "voice": "6dd07916890445e59c5f019ad0fc7879", "model": "s2.1-pro-free"}


async def test_preview_signed_in_only_and_cached(preview_client):
    c = preview_client
    body = {"agent": "rocky", "tts": ELEVEN, "text": "Hi  Jordan, it's Rocky."}
    assert (await c.post("/api/chat/voice-preview", json=body, headers=H)).status == 401
    assert (await c.post("/api/chat/voice-preview", json=body, headers=T)).status == 403     # API tokens can't
    h = await signin(c)
    r = await c.post("/api/chat/voice-preview", json=body, headers=h)
    assert r.status == 200 and r.headers["Content-Type"] == "audio/wav" and r.headers["X-Preview-Cache"] == "miss"
    first = await r.read()
    assert c.calls == [{"agent": "rocky", "tts": ELEVEN, "text": "Hi Jordan, it's Rocky.",
                        "user": "admin"}]   # who asked: the preview's cost is theirs (#141)
    r = await c.post("/api/chat/voice-preview", json={**body, "agent": "default"}, headers=h)  # same voice: cached
    assert r.headers["X-Preview-Cache"] == "hit" and await r.read() == first and len(c.calls) == 1
    r = await c.post("/api/chat/voice-preview", json={**body, "tts": {**ELEVEN, "speed": 0.9}}, headers=h)
    assert r.headers["X-Preview-Cache"] == "miss" and len(c.calls) == 2                       # new settings
    r = await c.post("/api/chat/voice-preview", json={**body, "tts": FISH}, headers=h)
    assert r.status == 200 and c.calls[-1]["tts"] == FISH
    # "Server default": the agent's brain's own voice, so the agent is part of the key
    await c.post("/api/chat/voice-preview", json={**body, "tts": {}}, headers=h)
    await c.post("/api/chat/voice-preview", json={**body, "tts": {}, "agent": "default"}, headers=h)
    assert [x["agent"] for x in c.calls[-2:]] == ["rocky", "default"]


async def test_preview_refuses_bad_input_before_the_engine(preview_client):
    c = preview_client
    h = await signin(c)
    for body, status in (({"tts": ELEVEN, "text": ""}, 400), ({"tts": ELEVEN, "text": "x" * 301}, 400),
                         ({"tts": {**ELEVEN, "voice": "../x"}, "text": "Hi."}, 422),
                         ({"tts": {"vendor": "openai", "voice": "x"}, "text": "Hi."}, 422)):
        assert (await c.post("/api/chat/voice-preview", json=body, headers=h)).status == status, body
    assert (await c.post("/api/chat/voice-preview", data="[]", headers=h)).status == 400
    assert c.calls == []


async def test_preview_provider_failure_is_plain_and_not_cached(preview_client):
    c = preview_client
    h = await signin(c)
    c.fail.update(status=502, error="tts 401: invalid_api_key")
    r = await c.post("/api/chat/voice-preview", json={"tts": FISH, "text": "Hi."}, headers=h)
    assert r.status == 502 and (await r.json())["error"] == "tts 401: invalid_api_key"
    c.fail.clear()
    r = await c.post("/api/chat/voice-preview", json={"tts": FISH, "text": "Hi."}, headers=h)
    assert r.status == 200 and r.headers["X-Preview-Cache"] == "miss" and len(c.calls) == 2


async def test_preview_rate_limited_per_person(preview_client):
    c = preview_client
    h = await signin(c)
    for i in range(PreviewLimit.PER_MINUTE):
        r = await c.post("/api/chat/voice-preview", json={"tts": FISH, "text": f"Sample {i}."}, headers=h)
        assert r.status == 200
    r = await c.post("/api/chat/voice-preview", json={"tts": FISH, "text": "One more."}, headers=h)
    assert r.status == 429 and "try again" in (await r.json())["error"] and int(r.headers["Retry-After"]) > 0
    r = await c.post("/api/chat/voice-preview", json={"tts": FISH, "text": "Sample 0."}, headers=h)
    assert r.status == 200 and r.headers["X-Preview-Cache"] == "hit"          # a cached one still plays
    assert len(c.calls) == PreviewLimit.PER_MINUTE


async def test_preview_engine_down_is_503(preview_client):
    c = preview_client
    h = await signin(c)
    c.core.control_url = "http://127.0.0.1:9"
    r = await c.post("/api/chat/voice-preview", json={"tts": FISH, "text": "Hi."}, headers=h)
    assert r.status == 503 and "not reachable" in (await r.json())["error"]


async def test_control_speak_preview(make_chat, monkeypatch, aiohttp_client):  # noqa: F811
    """The voice engine's endpoint: checked tts in, WAV out; a bad voice is 422, a provider failure 502."""
    from types import SimpleNamespace

    from homespeak.voice.control import control_app
    chat = make_chat([])
    monkeypatch.setattr("homespeak.voice.brains.factory.make_tts", lambda c, **_: FakeTTS())
    app = control_app(SimpleNamespace(webchat=chat), lambda: None, "tok")
    c = await aiohttp_client(app)
    A = {"Authorization": "Bearer tok"}
    r = await c.post("/speak/preview", json={"tts": FISH, "text": "Hi there."}, headers=A)
    assert r.status == 200 and r.headers["Content-Type"] == "audio/wav"
    r = await c.post("/speak/preview", json={"tts": {**FISH, "voice": "a/b"}, "text": "Hi."}, headers=A)
    assert r.status == 422
    assert (await c.post("/speak/preview", json={"tts": FISH, "text": "Hi."})).status == 401

    class Broken:
        async def synthesize(self, text):
            raise RuntimeError("fish tts 402: no credit")
            yield b""
    monkeypatch.setattr("homespeak.voice.brains.factory.make_tts", lambda c, **_: Broken())
    r = await c.post("/speak/preview", json={"tts": FISH, "text": "Hi."}, headers=A)
    assert r.status == 502 and "402" in (await r.json())["error"]
