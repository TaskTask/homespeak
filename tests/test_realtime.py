# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""RealtimeBrain against a minimal OpenAI-Realtime-protocol server."""
import base64
import json

import numpy as np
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
