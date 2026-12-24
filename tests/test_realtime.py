# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""RealtimeBrain against a minimal OpenAI-Realtime-protocol server."""
import base64
import json

import numpy as np
import pytest
from aiohttp import web

from homespeak.voice.brains.base import Turn
from homespeak.voice.brains.realtime import RealtimeBrain


def fake_realtime(log):
    async def handler(req):
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        log.append(("auth", req.headers.get("Authorization"), req.query.get("model")))
        responses = 0
        async for m in ws:
            ev = json.loads(m.data)
            log.append(ev["type"])
            t = ev["type"]
            if t == "session.update":
                log.append(("session", ev["session"]))
            elif t == "input_audio_buffer.append":
                n = sum(1 for x in log if x == "input_audio_buffer.append")
                if n == 5:
                    await ws.send_json({"type": "input_audio_buffer.speech_stopped"})
                    await ws.send_json({"type": "conversation.item.input_audio_transcription.completed",
                                        "transcript": "turn off my lamp"})
                    await ws.send_json({"type": "response.function_call_arguments.done", "call_id": "c1",
                                        "name": "ha_control",
                                        "arguments": json.dumps({"target": "my lamp", "action": "turn_off"})})
                    await ws.send_json({"type": "response.done", "response": {"status": "completed"}})
            elif t == "response.create":
                responses += 1
                if "text" in json.dumps(log):
                    pass
                if any(isinstance(x, dict) for x in []):
                    pass
                outputs = [x for x in log if x == "conversation.item.create"]
                if responses == 1 and req.query.get("model") == "text-model":
                    await ws.send_json({"type": "response.function_call_arguments.done", "call_id": "c1",
                                        "name": "ha_control",
                                        "arguments": json.dumps({"target": "my lamp", "action": "turn_off"})})
                    await ws.send_json({"type": "response.done", "response": {"status": "completed"}})
                else:
                    pcm = (np.zeros(2400, dtype="<i2")).tobytes()
                    await ws.send_json({"type": "response.output_audio.delta", "delta": base64.b64encode(pcm).decode()})
                    await ws.send_json({"type": "response.output_audio_transcript.delta", "delta": "Lamp's off."})
                    await ws.send_json({"type": "response.output_text.delta", "delta": ""})
                    await ws.send_json({"type": "response.done", "response": {"status": "completed", "usage": {"total_tokens": 9}}})
        return ws
    app = web.Application()
    app.router.add_get("/v1/realtime", handler)
    return app


async def test_realtime_text_mode_tool_flow(aiohttp_server, toolset, ctx, services):
    log = []
    srv = await aiohttp_server(fake_realtime(log))
    services.ha.set_state("light.lamp_left", "on")
    b = RealtimeBrain("rt", "SYSTEM", "openrouter", "text-model", url=str(srv.make_url("/v1/realtime")).replace("http", "ws"),
                      api_key="k")
    events = []

    async def emit(ev):
        events.append(ev)

    added = await b.run_turn(Turn(id="t", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=emit,
                                  text="turn off my lamp", context="[Now: x]"))
    assert log[0] == ("auth", "Bearer k", "text-model")
    sess = next(x[1] for x in log if isinstance(x, tuple) and x[0] == "session")
    assert sess["output_modalities"] == ["text"] and "[Now: x]" in sess["instructions"]
    assert {t["name"] for t in sess["tools"]} >= {"ha_control", "play_sound"}
    assert services.ha.calls[0].entity_ids == ["light.lamp_left"]
    kinds = [e.kind for e in events]
    assert kinds[0] == "heard_final" and "tool_result" in kinds and kinds[-1] == "reply_done"
    assert events[-1].data["text"] == "Lamp's off."
    assert added[0] == {"role": "user", "text": "turn off my lamp"}
    assert log.count("response.create") == 2


async def test_realtime_audio_mode(aiohttp_server, toolset, ctx, services):
    log = []
    srv = await aiohttp_server(fake_realtime(log))
    b = RealtimeBrain("rt", "S", "openrouter", "audio-model", voice="marin", transcribe_model="gpt-transcribe",
                      url=str(srv.make_url("/v1/realtime")).replace("http", "ws"), api_key="k")
    events = []

    async def emit(ev):
        events.append(ev)

    async def audio():
        for _ in range(20):
            yield b"\0" * 640

    await b.run_turn(Turn(id="t", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=emit, audio_in=audio()))
    sess = next(x[1] for x in log if isinstance(x, tuple) and x[0] == "session")
    assert sess["audio"]["input"]["format"] == {"type": "audio/pcm", "rate": 24000}
    assert sess["audio"]["output"]["voice"] == "marin"
    kinds = [e.kind for e in events]
    assert "end_of_speech" in kinds and "heard_final" in kinds and "reply_audio" in kinds
    audio_out = b"".join(e.audio for e in events if e.kind == "reply_audio")
    assert len(audio_out) == 1600 * 2               # 2400 samples at 24 kHz -> 1600 at 16 kHz
    assert ctx.conversation.user_text == "turn off my lamp"


def looping_realtime(log, obey_tool_choice=True):
    """A server whose model asks for a tool on every response, unless told tool_choice none (and obeys)."""
    async def handler(req):
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        n = 0
        async for m in ws:
            ev = json.loads(m.data)
            if ev["type"] != "response.create":
                continue
            log.append(ev)
            n += 1
            if obey_tool_choice and (ev.get("response") or {}).get("tool_choice") == "none":
                await ws.send_json({"type": "response.output_text.delta", "delta": "The lamp is on; that's all I got."})
            else:
                await ws.send_json({"type": "response.function_call_arguments.done", "call_id": f"c{n}",
                                    "name": "ha_state", "arguments": json.dumps({"target": "my lamp"})})
            await ws.send_json({"type": "response.done", "response": {"status": "completed"}})
        return ws
    app = web.Application()
    app.router.add_get("/v1/realtime", handler)
    return app


async def _looping_turn(aiohttp_server, toolset, ctx, obey):
    log = []
    srv = await aiohttp_server(looping_realtime(log, obey))
    b = RealtimeBrain("rt", "SYSTEM", "openrouter", "text-model",
                      url=str(srv.make_url("/v1/realtime")).replace("http", "ws"), api_key="k")
    events = []

    async def emit(ev):
        events.append(ev)

    await b.run_turn(Turn(id="t", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=emit,
                          text="check everything", context="[Now: x]"))
    return log, events


async def test_realtime_last_round_answers_instead_of_failing(aiohttp_server, toolset, ctx, services):
    """#56: past the round limit the realtime brain asks once more with tools off and speaks that, not an error."""
    from homespeak.voice.brains.realtime import LAST_ROUND_NOTE, MAX_ROUNDS
    services.ha.set_state("light.lamp_left", "on")
    log, events = await _looping_turn(aiohttp_server, toolset, ctx, obey=True)
    assert len(log) == MAX_ROUNDS
    assert all("response" not in ev for ev in log[:-1])
    last = log[-1]["response"]
    assert last["tool_choice"] == "none"
    assert last["instructions"].startswith("SYSTEM") and "[Now: x]" in last["instructions"]
    assert last["instructions"].endswith(LAST_ROUND_NOTE)
    assert sum(e.kind == "tool_call" for e in events) == MAX_ROUNDS - 1
    assert events[-1].kind == "reply_done" and events[-1].data["text"] == "The lamp is on; that's all I got."


async def test_realtime_last_round_ignored_says_a_line(aiohttp_server, toolset, ctx, services):
    from homespeak.voice.brains.realtime import MAX_ROUNDS, OUT_OF_STEPS
    log, events = await _looping_turn(aiohttp_server, toolset, ctx, obey=False)
    assert len(log) == MAX_ROUNDS
    assert sum(e.kind == "tool_call" for e in events) == MAX_ROUNDS - 1     # the last one never ran
    assert events[-1].data["text"] == OUT_OF_STEPS


def slow_down(monkeypatch, toolset, name="ha_control", delay=0.1):
    import asyncio
    t = toolset.tools[name]
    fast = t.handler

    async def slow(args, ctx):
        await asyncio.sleep(delay)
        return await fast(args, ctx)
    monkeypatch.setattr(t, "handler", slow)


async def test_realtime_slow_tool_plays_the_earcon(aiohttp_server, toolset, ctx, services, monkeypatch):
    """#59: the realtime model speaks for itself, so a slow tool gets a short earcon, before the answer's audio."""
    from homespeak.voice.brains import base as brain_base
    from homespeak.voice.brains.realtime import EARCON
    monkeypatch.setattr(brain_base, "SLOW_TOOL_S", 0.01)
    slow_down(monkeypatch, toolset)
    log = []
    srv = await aiohttp_server(fake_realtime(log))
    b = RealtimeBrain("rt", "S", "openrouter", "audio-model", url=str(srv.make_url("/v1/realtime")).replace("http", "ws"),
                      api_key="k")
    events = []

    async def emit(ev):
        events.append(ev)

    async def audio():
        for _ in range(20):
            yield b"\0" * 640

    await b.run_turn(Turn(id="t", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=emit, audio_in=audio()))
    audio_ev = [e for e in events if e.kind == "reply_audio"]
    assert audio_ev[0].data == {"filler": True, "filler_start": True} and audio_ev[0].audio == EARCON
    assert len(audio_ev) == 2 and audio_ev[1].data == {}
    assert 0.2 < len(EARCON) / 2 / 16000 < 0.4


async def test_realtime_text_mode_has_no_earcon(aiohttp_server, toolset, ctx, services, monkeypatch):
    from homespeak.voice.brains import base as brain_base
    monkeypatch.setattr(brain_base, "SLOW_TOOL_S", 0.01)
    slow_down(monkeypatch, toolset)
    log = []
    srv = await aiohttp_server(fake_realtime(log))
    b = RealtimeBrain("rt", "S", "openrouter", "text-model", url=str(srv.make_url("/v1/realtime")).replace("http", "ws"),
                      api_key="k")
    events = []

    async def emit(ev):
        events.append(ev)

    await b.run_turn(Turn(id="t", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=emit, text="turn off my lamp"))
    assert "tool_wait" in [e.kind for e in events]
    assert not any(e.kind == "reply_audio" and e.data.get("filler") for e in events)


async def test_realtime_working_earcon_never_lands_inside_the_answer(toolset, ctx, services):
    """#31 (Codex review): the watchdog's earcon and the answer's audio take turns; an earcon still waiting when
    the answer's first audio arrives is dropped, and one already playing finishes before the answer starts."""
    import asyncio
    from homespeak.voice.brains.base import TurnEvent
    from homespeak.voice.brains.realtime import EARCON, Session
    b = RealtimeBrain("rt", "S", "openrouter", "audio-model", api_key="k")
    events = []

    async def emit(ev):
        events.append(ev)
        await asyncio.sleep(0.02)                    # sending takes a moment, as on a real link

    s = Session(b, None, Turn(id="t", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=emit, audio_in=None),
                False)
    # the answer got the audio first: the earcon waiting behind it is dropped
    async with s.audio_lock:
        late = asyncio.create_task(s._earcon())
        await asyncio.sleep(0)
        s.cue.said()
        await emit(TurnEvent("reply_audio", audio=b"\1\0"))
    await late
    assert [e.audio for e in events] == [b"\1\0"]
    # an earcon already playing: the answer waits for it
    events.clear()
    s2 = Session(b, None, Turn(id="t2", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=emit, audio_in=None),
                 False)
    first = asyncio.create_task(s2._earcon())
    await asyncio.sleep(0)
    s2.cue.said()
    async with s2.audio_lock:
        events.append("answer")
    await first
    assert events[0].audio == EARCON and events[1] == "answer"


async def test_realtime_transcript_before_audio_does_not_call_off_the_cue(toolset, ctx, services, monkeypatch):
    """#31 (Codex review): on a spoken turn only the answer's audio counts as said; its transcript can come first
    while the audio itself is still late, and the cue must still play."""
    import asyncio
    import aiohttp
    from homespeak.voice.brains import base as brain_base
    from homespeak.voice.brains.realtime import EARCON, Session
    monkeypatch.setattr(brain_base, "WORKING_CUE_S", 0.05)

    class Msg:
        def __init__(self, ev):
            self.type, self.data = aiohttp.WSMsgType.TEXT, json.dumps(ev)

    class WS:
        async def send_str(self, s):
            pass

        async def __aiter__(self):
            yield Msg({"type": "input_audio_buffer.speech_stopped"})
            yield Msg({"type": "response.output_audio_transcript.delta", "delta": "Here's banana bread."})
            await asyncio.sleep(0.15)
            yield Msg({"type": "response.output_audio.delta", "delta": base64.b64encode(b"\1\0" * 240).decode()})
            yield Msg({"type": "response.done", "response": {"status": "completed"}})

    events = []

    async def emit(ev):
        events.append(ev)

    b = RealtimeBrain("rt", "S", "openrouter", "audio-model", api_key="k")
    s = Session(b, WS(), Turn(id="t", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=emit, audio_in=None),
                False)
    await s._read()
    await s.cue.stop()
    audio = [e for e in events if e.kind == "reply_audio"]
    assert audio[0].audio == EARCON and audio[0].data.get("filler") and not audio[1].data
    assert [e.kind for e in events].count("tool_wait") == 1


async def test_realtime_typed_turn_cue_covers_a_slow_handshake(aiohttp_server, toolset, ctx, services, monkeypatch):
    """#31 (Codex review): a typed realtime turn's watchdog runs before the socket is opened, so a slow handshake
    still gets the page its "wait" on time (while it is still connecting), and nothing is left running after."""
    import asyncio
    from homespeak.voice.brains import base as brain_base
    monkeypatch.setattr(brain_base, "WORKING_CUE_S", 0.1)
    when = {}

    async def handler(request):
        await asyncio.sleep(0.3)                                       # a slow handshake
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for m in ws:
            if json.loads(m.data).get("type") == "response.create":
                await ws.send_str(json.dumps({"type": "response.output_text.delta", "delta": "Banana bread."}))
                await ws.send_str(json.dumps({"type": "response.done", "response": {"status": "completed"}}))
        return ws

    app = web.Application()
    app.router.add_get("/v1/realtime", handler)
    srv = await aiohttp_server(app)
    b = RealtimeBrain("rt", "S", "openrouter", "text-model", url=str(srv.make_url("/v1/realtime")).replace("http", "ws"),
                      api_key="k")
    events = []
    t0 = asyncio.get_running_loop().time()

    async def emit(ev):
        events.append(ev)
        if ev.kind == "tool_wait":
            when["wait"] = asyncio.get_running_loop().time() - t0

    await b.run_turn(Turn(id="t", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=emit, text="bread?"))
    assert [e.kind for e in events].count("tool_wait") == 1 and when["wait"] < 0.25      # during the handshake
    assert not any(e.kind == "reply_audio" for e in events)


async def test_realtime_cue_is_stopped_when_setup_fails(toolset, ctx, services, monkeypatch):
    """#31 (Codex review): a turn that fails before reading (the socket closed on response.create) leaves no
    watchdog behind to cue after the turn."""
    import asyncio
    from homespeak.voice.brains import base as brain_base
    from homespeak.voice.brains.realtime import Session
    monkeypatch.setattr(brain_base, "WORKING_CUE_S", 0.05)

    class WS:
        async def send_str(self, s):
            if json.loads(s).get("type") == "response.create":
                raise ConnectionResetError("closed")

    events = []

    async def emit(ev):
        events.append(ev)

    b = RealtimeBrain("rt", "S", "openrouter", "text-model", api_key="k")
    s = Session(b, WS(), Turn(id="t", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=emit, text="bread?"), True)
    with pytest.raises(ConnectionResetError):
        await s.run()
    await asyncio.sleep(0.1)
    assert "tool_wait" not in [e.kind for e in events]


async def test_realtime_typed_turn_the_server_handled_never_asks_the_model(aiohttp_server, toolset, ctx, services):
    """D134 review: a typed "stop" the hub handles itself (it sets cancelled at heard_final) sends the model nothing:
    no user item and no response.create, as the chain brain does."""
    log = []
    srv = await aiohttp_server(fake_realtime(log))
    b = RealtimeBrain("rt", "S", "openrouter", "text-model", url=str(srv.make_url("/v1/realtime")).replace("http", "ws"),
                      api_key="k")
    events = []
    import asyncio
    cancelled = asyncio.Event()

    async def emit(ev):
        events.append(ev)
        if ev.kind == "heard_final":
            cancelled.set()

    added = await b.run_turn(Turn(id="t", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=emit, text="stop",
                                  cancelled=cancelled))
    assert added == [] and "response.create" not in log and "conversation.item.create" not in log
    assert events[-1].kind == "reply_done" and events[-1].data.get("empty")
