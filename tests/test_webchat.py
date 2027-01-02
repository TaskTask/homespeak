# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The page's chat with the agents (voice/webchat.py): the browser as device "web" through the normal turn pipeline."""
import asyncio
import io
import wave

import pytest

from homespeak.voice.agents import Agent, Agents
from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.brains.llm import ScriptedLLM
from homespeak.voice.devices.hub import Hub
from homespeak.voice.speech.fake import FakeSTT, FakeTTS
from homespeak.voice.tools import travel as travel_tool
from homespeak.voice.travel.fake import FAKE_HOME, FakeTravel
from homespeak.voice.turnlog.store import TurnLog
from homespeak.voice.webchat import DEVICE_TOOLS, ChatError, Listening, WebChat
from test_chain_and_hub import DONE, text, tool


@pytest.fixture
def make_chat(cfg, services, toolset):
    def make(responses, stt_text="turn off my lamp", agents=None):
        llm = ScriptedLLM(responses)
        made = {}
        tts = FakeTTS()

        def factory(name):
            if name not in made:
                made[name] = ChainBrain(name, "S", llm, FakeSTT(stt_text), tts)
            return made[name]
        if agents:
            cfg.agents = agents
        hub = Hub(cfg, services, toolset, factory, TurnLog(None))
        chat = WebChat(hub)
        chat.llm, chat.made, chat.tts = llm, made, tts
        return chat
    return make


class Sink:
    def __init__(self):
        self.events = []

    async def __call__(self, ev):
        self.events.append(ev)

    def kinds(self):
        return [e["t"] for e in self.events]


async def test_typed_message_runs_the_turn_and_logs_it_as_web(make_chat, services):
    services.ha.set_state("light.lamp_left", "on")
    chat = make_chat([[tool("ha_control", {"target": "left lamp", "action": "turn_off"}), DONE], [text("Lamp's off."), DONE]])
    out = Sink()
    done = await chat.run(out, user="admin", agent=None, conversation="c1", text="turn off the lamp")
    assert out.kinds() == ["heard", "tool", "tool_result", "delta", "done"]
    assert done["text"] == "Lamp's off." and done["agent"] == "default" and not done["ended"]
    assert services.ha.calls and services.ha.calls[0].entity_ids == ["light.lamp_left"]
    # no device tools offered, and the "Now:" line says this is the web page
    offered = set(chat.llm.requests[0]["tools"])
    assert not offered & DEVICE_TOOLS and "ha_control" in offered and "get_time" in offered
    assert "Homespeak web page" in chat.llm.requests[0]["messages"][-1]["text"]
    rec = chat.hub.turnlog.recent(5)[0]
    assert rec.device == "web" and rec.wake["web"] and rec.wake["user"] == "admin" and rec.wake["agent"] == "default"
    assert rec.heard == "turn off the lamp" and rec.reply == "Lamp's off."
    assert chat.tts.spoken == []                      # text only: speech is asked for separately


async def test_a_slow_tool_tells_the_page_to_wait(make_chat, services, monkeypatch):
    """#59: the page gets "wait" while a slow tool runs (it shows "One moment…" and plays the earcon)."""
    from homespeak.voice.brains import base as brain_base
    from test_realtime import slow_down
    monkeypatch.setattr(brain_base, "SLOW_TOOL_S", 0.01)
    chat = make_chat([[tool("ha_control", {"target": "left lamp", "action": "turn_off"}), DONE], [text("Off."), DONE]])
    slow_down(monkeypatch, chat.hub.toolset)
    out = Sink()
    await chat.run(out, user="admin", agent=None, conversation="c1", text="turn off the lamp")
    assert out.kinds() == ["heard", "tool", "wait", "tool_result", "delta", "done"]
    assert chat.tts.spoken == []                      # the page speaks for itself; no filler in the reply


async def test_a_fallback_retry_gives_no_second_wait(make_chat, cfg, monkeypatch):
    """#31 (Codex review): the first brain gave the "working on it" cue, then failed before any words; the fallback
    answers with the request's cue already used, so the page gets one "wait"."""
    from homespeak.voice.brains.base import TurnEvent
    seen = {}

    class CueThenBoom(ChainBrain):
        async def run_turn(self, turn):
            await turn.emit(TurnEvent("heard_final", {"text": "how do I make banana bread"}))
            turn.waited = True
            await turn.emit(TurnEvent("tool_wait", {"names": [], "working": True}))
            raise RuntimeError("vendor timed out")

    class Fallback(ChainBrain):
        async def run_turn(self, turn):
            seen["waited"] = turn.waited
            return await super().run_turn(turn)

    chat = make_chat([[text("Here's banana bread."), DONE]])
    cfg.fallback_brain = "fb"
    first = CueThenBoom("x", "S", ScriptedLLM([]), None, None)
    fb = Fallback("fb", "S", chat.llm, None, None)
    chat.hub.brain_factory = lambda n: fb if n == "fb" else first
    out = Sink()
    await chat.run(out, user="admin", agent=None, conversation="c1", text="how do I make banana bread")
    assert out.events[-1]["t"] == "done" and seen["waited"] is True
    assert out.kinds().count("wait") == 1


async def test_safe_mode_refusal_reaches_the_page(make_chat, services):
    chat = make_chat([[tool("ha_control", {"target": "garage door", "action": "open"}), DONE],
                      [text("I can't open that."), DONE]])
    out = Sink()
    await chat.run(out, user="admin", agent=None, conversation="c1", text="open the garage")
    res = next(e for e in out.events if e["t"] == "tool_result")
    assert res["ok"] is False and "refused" in res
    assert not services.ha.calls


async def test_a_conversation_keeps_its_state_and_a_new_one_starts_fresh(make_chat):
    chat = make_chat([[text("Hi."), DONE], [text("Again."), DONE], [text("New."), DONE]])
    await chat.run(Sink(), user="admin", agent=None, conversation="c1", text="hello")
    await chat.run(Sink(), user="admin", agent=None, conversation="c1", text="hello again")
    assert [m["role"] for m in chat.llm.requests[1]["messages"]][:2] == ["user", "assistant"]   # history went in
    a = chat.convs["admin|c1|default"].conv
    assert a.turn_index == 2         # confirmations count exchanges per conversation, as they do per device
    await chat.run(Sink(), user="admin", agent=None, conversation="c2", text="hi")
    assert len(chat.llm.requests[2]["messages"]) == 1 and chat.convs["admin|c2|default"].conv is not a


async def test_ending_words_end_the_conversation_without_the_model(make_chat):
    chat = make_chat([[text("Hi."), DONE]])
    await chat.run(Sink(), user="admin", agent=None, conversation="c1", text="hello")
    out = Sink()
    done = await chat.run(out, user="admin", agent=None, conversation="c1", text="never mind")
    assert done["ended"] and len(chat.llm.requests) == 1 and chat.convs["admin|c1|default"].history == []


async def test_push_to_talk_uses_the_agents_speech_to_text(make_chat):
    chat = make_chat([[text("Okay."), DONE]], stt_text="what time is it")
    out = Sink()
    done = await chat.run(out, user="admin", agent=None, conversation="c1", pcm=b"\1\0" * 16000)
    assert out.kinds()[:2] == ["partial", "heard"] and out.events[1]["text"] == "what time is it"
    assert done["t"] == "done"
    rec = chat.hub.turnlog.recent(1)[0]
    assert rec.wake["mic"] is True and rec.heard == "what time is it"


# ---------------------------------------------------------------- tap to talk: the mic streamed in (Listening)
LOUD = (b"\x00\x40" * 320)          # 20 ms the VAD calls speech
QUIET = b"\0\0" * 320


class WordsSTT:
    """A streaming STT: a partial per `every` frames with words, and the final text after `end_after` frames (its own
    endpoint), or when the audio ends. `words=False` never hears a word (room noise)."""
    partials = True

    def __init__(self, text="what time is it", every=5, end_after=None, words=True):
        self.name, self.text, self.every, self.end_after, self.words = "words-stt", text, every, end_after, words
        self.frames = 0

    async def transcribe(self, audio, on_partial):
        from homespeak.voice.speech.base import Transcript
        heard = self.text.split()
        async for _ in audio:
            self.frames += 1
            if self.words and self.frames % self.every == 0:
                await on_partial(" ".join(heard[:max(1, self.frames // self.every)]))
            if self.end_after and self.frames >= self.end_after:
                break
        return Transcript(self.text if self.words else "")


@pytest.fixture
def stream_chat(make_chat, monkeypatch):
    """A chat whose STT streams partials; the hub's quiet and no-words caps short, so tests don't wait seconds."""
    monkeypatch.setattr("homespeak.voice.devices.hub.QUIET_END_S", 0.3)
    monkeypatch.setattr("homespeak.voice.devices.hub.NO_WORDS_S", 0.6)

    def make(responses, stt):
        chat = make_chat(responses)
        for b in list(chat.made.values()):
            b.stt = stt
        orig = chat.hub.brain_factory

        def factory(name):
            b = orig(name)
            b.stt = stt
            return b
        chat.hub.brain_factory = factory
        return chat
    return make


async def _talk(chat, out, listening, frames, gap=0.0):
    task = asyncio.create_task(chat.run(out, user="jordan", agent=None, conversation="v1", listening=listening))
    for f in frames:
        listening.feed(f)
        await asyncio.sleep(gap)
    return await asyncio.wait_for(task, 5)


async def test_tap_to_talk_shows_words_as_heard_and_ends_on_the_stts_endpoint(stream_chat):
    stt = WordsSTT(end_after=20)
    chat = stream_chat([[text("It's noon."), DONE]], stt)
    out, lis = Sink(), Listening()
    done = await _talk(chat, out, lis, [LOUD] * 40, gap=0.001)
    kinds = out.kinds()
    assert kinds.count("partial") >= 3 and kinds.index("partial") < kinds.index("heard") < kinds.index("delta")
    assert [e["text"] for e in out.events if e["t"] == "partial"][:2] == ["what", "what time"]  # live, word by word
    assert out.events[kinds.index("heard")]["text"] == "what time is it" and done["t"] == "done"
    assert stt.frames == 20 and lis.ended                  # the page never tapped: the STT's endpoint ended it
    rec = chat.hub.turnlog.recent(1)[0]
    assert rec.wake["stream"] and rec.wake["mic"] and rec.wake["user"] == "jordan" and rec.heard == "what time is it"
    assert rec.partials[:2] == ["what", "what time"]


async def test_tap_to_talk_ends_after_quiet_like_a_nightstand(stream_chat):
    """No endpoint from the STT: the hub's QUIET_END_S after the last speech ends the audio, and the page is told
    to stop its mic ("listened") before the answer comes."""
    chat = stream_chat([[text("Okay."), DONE]], WordsSTT())
    out, lis = Sink(), Listening()
    task = asyncio.create_task(chat.run(out, user="jordan", agent=None, conversation="v1", listening=lis))
    for _ in range(15):
        lis.feed(LOUD)
        await asyncio.sleep(0.005)
    for _ in range(200):                     # the page keeps sending room quiet; the server stops listening anyway
        if task.done() or "listened" in out.kinds():
            break
        lis.feed(QUIET)
        await asyncio.sleep(0.02)
    done = await asyncio.wait_for(task, 5)
    kinds = out.kinds()
    assert "listened" in kinds and kinds.index("listened") < kinds.index("heard") and done["t"] == "done"


async def test_tap_to_talk_noise_without_words_stops_listening(stream_chat):
    """Room noise the VAD calls speech but the STT never turns into a word: NO_WORDS_S ends it, nothing is asked."""
    chat = stream_chat([], WordsSTT(words=False))
    out, lis = Sink(), Listening()
    task = asyncio.create_task(chat.run(out, user="jordan", agent=None, conversation="v1", listening=lis))
    for _ in range(300):
        if task.done() or "listened" in out.kinds():
            break
        lis.feed(LOUD)
        await asyncio.sleep(0.01)
    done = await asyncio.wait_for(task, 5)
    assert "listened" in out.kinds() and out.events[out.kinds().index("heard")]["text"] == ""
    assert done["t"] == "done" and not chat.llm.requests


async def test_tap_to_talk_a_second_tap_sends_now(stream_chat):
    chat = stream_chat([[text("Sure."), DONE]], WordsSTT())
    out, lis = Sink(), Listening()
    task = asyncio.create_task(chat.run(out, user="jordan", agent=None, conversation="v1", listening=lis))
    for _ in range(12):
        lis.feed(LOUD)
        await asyncio.sleep(0.001)
    lis.end()                                    # the page's "stop"
    done = await asyncio.wait_for(task, 2)
    assert done["t"] == "done" and "listened" in out.kinds() and len(chat.hub.turnlog.recent(1)[0].partials) >= 1


async def test_tap_to_talk_cancel_drops_the_turn_and_logs_it(stream_chat):
    chat = stream_chat([[text("Never said."), DONE]], WordsSTT())
    out, lis = Sink(), Listening()
    task = asyncio.create_task(chat.run(out, user="jordan", agent=None, conversation="v1", listening=lis))
    lis.feed(LOUD * 3)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not chat.llm.requests and chat.hub.turnlog.recent(1)[0].error == "cancelled"


def test_listening_reframes_any_chunk_size_and_caps_the_length():
    lis = Listening(max_bytes=640 * 3)
    lis.feed(b"\0" * 1000)
    lis.feed(b"\0" * 280)                      # 1280 bytes: two 20 ms frames
    assert lis.queue.qsize() == 2 and not lis.ended
    lis.feed(b"\0" * 5000)                     # past the cap: one more frame, then the end
    assert lis.ended and [lis.queue.get_nowait() for _ in range(4)][-1] is None
    lis.feed(LOUD)
    assert lis.queue.empty()


async def test_agent_choice_and_bad_requests(make_chat, cfg):
    agents = Agents("default", {"default": Agent(), "rocky": Agent(name="rocky")})
    chat = make_chat([[text("Rocky here."), DONE]], agents=agents)
    await chat.run(Sink(), user="admin", agent="rocky", conversation="c1", text="hi")
    assert list(chat.made) == [f"rocky/{cfg.brain}"]
    with pytest.raises(ChatError):
        await chat.run(Sink(), user="admin", agent="nobody", conversation="c1", text="hi")
    with pytest.raises(ChatError):
        await chat.run(Sink(), user="admin", agent=None, conversation="c1", text="x" * 5000)
    with pytest.raises(ChatError):
        await chat.run(Sink(), user="admin", agent=None, conversation="c1", text="   ")


async def test_a_failed_brain_is_reported_not_raised(make_chat):
    chat = make_chat([])            # the scripted model has nothing to say: it raises
    out = Sink()
    done = await chat.run(out, user="admin", agent=None, conversation="c1", text="hello")
    assert done["t"] == "error" and out.events[-1] is done
    assert chat.hub.turnlog.recent(1)[0].error


async def test_speak_returns_the_agents_voice_as_wav(make_chat):
    chat = make_chat([])
    wav = await chat.speak(None, "Lamp is off now.")
    with wave.open(io.BytesIO(wav)) as w:
        assert w.getframerate() == 16000 and w.getnframes() == 4 * 320
    assert chat.tts.spoken == ["Lamp is off now."]
    with pytest.raises(ChatError):
        await chat.speak(None, "")


async def test_speech_the_page_asks_for_is_in_the_costs(make_chat):
    """#141 (Codex on #145): a reply read out on the page is text to speech outside any turn, for who asked."""
    chat = make_chat([])
    await chat.speak(None, "Lamp is off now.", user="admin")
    rows = list(chat.hub.turnlog._spend_rows(None, None, None))
    assert len(rows) == 1 and rows[0][1] == "" and rows[0][2] in ("admin", "ryan")
    assert chat.hub.turnlog.db.execute("SELECT kind, usage FROM speech_spend").fetchone()[0] == "speak"
    assert '"chars": 16' in chat.hub.turnlog.db.execute("SELECT usage FROM speech_spend").fetchone()[0]


# ---------------------------------------------------------------- the voice engine's page: a form, not a pop-up
async def test_voice_page_signs_in_with_a_form_and_shares_the_session(cfg, services, monkeypatch, tmp_path,
                                                                     aiohttp_client):
    import base64
    from types import SimpleNamespace

    from homespeak.core.auth import COOKIE, Sessions
    from homespeak.voice.app import Server
    from homespeak.voice.auth import DeviceAuth
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path))
    srv = Server(cfg, services, hub=SimpleNamespace(satellites={}, screens={}), turnlog=TurnLog(None),
                 auth=DeviceAuth({}))
    c = await aiohttp_client(srv.app())
    r = await c.get("/?x=1", allow_redirects=False)
    from urllib.parse import parse_qs, urlsplit
    loc = urlsplit(r.headers["Location"])
    assert r.status == 303 and loc.path == "/signin" and parse_qs(loc.query)["next"] == ["/?x=1"]
    assert "WWW-Authenticate" not in r.headers
    r = await c.get("/api/turns")
    assert r.status == 401 and "WWW-Authenticate" not in r.headers          # no browser pop-up, ever
    page = await (await c.get("/signin?next=/evals/x")).text()
    assert 'type=password' in page and 'value="/evals/x"' in page
    base = str(c.make_url("")).rstrip("/")
    form = {"password": "nope", "next": "/"}
    assert (await c.post("/signin", data=form)).status == 403                # no Origin: not from our form
    r = await c.post("/signin", data=form, headers={"Origin": base})
    assert r.status == 401 and "isn&#x27;t right" in await r.text()
    r = await c.post("/signin", data={"password": "pw", "next": "//evil.example/"}, headers={"Origin": base},
                     allow_redirects=False)
    assert r.status == 303 and r.headers["Location"] == "/" and r.cookies[COOKIE]["httponly"]
    assert r.cookies[COOKIE]["samesite"] == "Lax"
    from homespeak.voice.app import _local_path
    for bad in ("//evil.example/", "/\t/evil.example", "/\\evil", "https://evil.example/", "/x\ny", "evil"):
        assert _local_path(bad) == "/", bad
    assert _local_path("/evals/run-1?x=1") == "/evals/run-1?x=1"
    assert (await c.get("/api/turns")).status == 200
    assert "Homespeak · turns" in await (await c.get("/")).text()
    # core's page reads the same key: its cookie works here too
    core_cookie = Sessions(tmp_path / "core" / "session.key", lambda: "pw").issue()
    c.session.cookie_jar.clear()
    c.session.cookie_jar.update_cookies({COOKIE: core_cookie})
    assert (await c.get("/api/turns")).status == 200
    r = await c.post("/signout", headers={"Origin": base}, allow_redirects=False)
    assert r.status == 303
    c.session.cookie_jar.update_cookies({COOKIE: core_cookie})
    assert (await c.get("/api/turns")).status == 401                         # revoked
    # scripts keep HTTP Basic
    auth = {"Authorization": "Basic " + base64.b64encode(b"admin:pw").decode()}
    c.session.cookie_jar.clear()
    assert (await c.get("/api/turns", headers=auth)).status == 200
    assert (await c.get("/icon.svg")).status == 200 and (await c.get("/favicon.ico")).status == 200
    # behind a TLS proxy, the form's https Origin is this server as the browser saw it
    r = await c.post("/signin", data={"password": "pw"}, allow_redirects=False,
                     headers={"Origin": "https://homespeak.example", "X-Forwarded-Proto": "https",
                              "X-Forwarded-Host": "homespeak.example"})
    assert r.status == 303 and r.cookies[COOKIE]["secure"]


async def test_a_chat_has_no_device_screen_and_does_not_push_route_maps(make_chat, services):
    """Typed web chat has no paired physical screen, so route maps stay in chat text and are never pushed to an
    arbitrary hardcoded screen."""
    agents = Agents("default", {"default": Agent(), "rocky": Agent(name="rocky")},
                    devices={"voice-left": "rocky"})
    chat = make_chat([[text("Hi."), DONE]], agents=agents)
    assert services.display_screen("web") == ""
    assert services.display_screen("voice-left") == "nightstand-left"
    services.ha.exact_home = (FAKE_HOME.lat, FAKE_HOME.lon)
    services.travel = FakeTravel([{"name": "Maple Middle School", "address": "100 Maple Ave, Faketown",
                                   "north_km": 2, "east_km": 1}])
    shown = []

    async def show(screen, jpeg, caption, timeout):
        shown.append(screen)
        return True
    services.show_picture = show
    chat = make_chat([[tool("get_travel_time", {"destination": "Maple Middle School"}), DONE],
                      [text("About eight minutes."), DONE]], agents=agents)
    out = Sink()
    await chat.run(out, user="admin", agent="rocky", conversation="c1", text="how long to Maple Middle School")
    assert next(e for e in out.events if e["t"] == "tool_result")["ok"]
    await asyncio.gather(*list(travel_tool.PENDING))
    assert shown == []


# ---------------------------------------------------------------- the voice engine's /chat/stream websocket
async def test_control_chat_stream_websocket(stream_chat, aiohttp_client):
    import json
    from types import SimpleNamespace

    from homespeak.voice.control import control_app
    chat = stream_chat([[text("It's noon."), DONE]], WordsSTT(end_after=25))
    c = await aiohttp_client(control_app(SimpleNamespace(webchat=chat), lambda: None, "tok"))
    assert (await c.get("/chat/stream")).status == 401                           # the control token, as ever
    ws = await c.ws_connect("/chat/stream?user=jordan&conversation=v2", headers={"Authorization": "Bearer tok"})
    for _ in range(10):
        await ws.send_bytes(LOUD * 3)          # 60 ms per message: the page's chunks needn't be 20 ms
    events = []
    async for m in ws:
        events.append(json.loads(m.data))
    kinds = [e["t"] for e in events]
    assert "partial" in kinds and kinds[-1] == "done" and events[-1]["text"] == "It's noon."
    assert chat.hub.turnlog.recent(1)[0].wake["user"] == "jordan"

    # "cancel" (or the page going away) drops the turn: nothing reaches the model
    chat2 = stream_chat([[text("Never."), DONE]], WordsSTT())
    c2 = await aiohttp_client(control_app(SimpleNamespace(webchat=chat2), lambda: None, "tok"))
    ws = await c2.ws_connect("/chat/stream?user=jordan", headers={"Authorization": "Bearer tok"})
    await ws.send_bytes(LOUD * 5)
    await ws.send_str(json.dumps({"t": "cancel"}))
    async for _ in ws:
        pass
    await asyncio.sleep(0.05)
    assert not chat2.llm.requests and chat2.hub.turnlog.recent(1)[0].error == "cancelled"

    # an unknown agent is told to the page, then the socket closes
    ws = await c2.ws_connect("/chat/stream?user=jordan&agent=nobody", headers={"Authorization": "Bearer tok"})
    msgs = [json.loads(m.data) async for m in ws]
    assert msgs == [{"t": "error", "message": "no agent 'nobody'"}]


async def test_speak_says_a_translation_in_its_own_language(make_chat):
    """#36 (Codex review on #130): "Speak replies" sends the whole reply back; the translation line in it is said as
    the translated text alone, in its language, and the rest in the agent's voice."""
    from homespeak.voice.speech.elevenlabs import ElevenLabsTTS

    args = {"text": "Where is the train station?", "language": "Spanish",
            "translation": "¿Dónde está la estación de tren?"}
    chat = make_chat([[tool("say_translation", args), DONE], [text("That's the polite form."), DONE]])
    done = await chat.run(Sink(), user="admin", agent=None, conversation="c1", text="how do you say it in Spanish")
    assert done["text"] == ("Spanish: ¿Dónde está la estación de tren? — “Where is the train station?” "
                            "That's the polite form.")
    await chat.speak(None, done["text"])
    assert chat.tts.spoken == ["¿Dónde está la estación de tren?", "That's the polite form."]

    calls = []

    class Eleven(ElevenLabsTTS):
        async def synthesize(self, text, previous_text="", next_text="", language=None):
            calls.append((text, language))
            yield b"\x00" * 640

    for b in chat.made.values():
        b.tts = Eleven(voice="v")
    await chat.speak(None, "Sure. " + done["text"])
    assert calls == [("Sure.", None), ("¿Dónde está la estación de tren?", "es"), ("That's the polite form.", None)]


async def test_a_failure_after_an_action_is_not_tried_again_on_the_fallback(make_chat, cfg, services):
    """#237: the first brain turned the lamp off, then failed before any words; the fallback must not do it again."""
    services.ha.set_state("light.lamp_left", "on")

    class OffThenBoom(ChainBrain):
        async def run_turn(self, turn):
            turn.text = "turn off the lamp"
            return await super().run_turn(turn)

    chat = make_chat([[tool("ha_control", {"target": "left lamp", "action": "turn_off"}), DONE], [text("Off."), DONE]])
    cfg.fallback_brain = "fb"
    # its second round (the words after the tool) has no script, so it fails there
    first = OffThenBoom("x", "S", ScriptedLLM([[tool("ha_control", {"target": "left lamp", "action": "turn_off"}),
                                                 DONE]]), None, None)
    fb = ChainBrain("fb", "S", chat.llm, None, None)
    chat.hub.brain_factory = lambda n: fb if n == "fb" else first
    out = Sink()
    await chat.run(out, user="admin", agent=None, conversation="c1", text="turn off the lamp")
    assert out.events[-1]["t"] == "error"
    assert not chat.llm.requests                       # the fallback was never asked
    assert len(services.ha.calls) == 1                 # the lamp was turned off once
