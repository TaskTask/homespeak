# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
import asyncio
import json
import time
from types import SimpleNamespace

import numpy as np
import pytest

from homespeak.voice import protocol
from homespeak.voice.brains.base import Turn, TurnEvent, split_sentences
from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.brains.llm import LLMEvent, ScriptedLLM, to_anthropic_messages, to_openai_messages
from homespeak.voice.devices.hub import VERIFY_AFTER_FRAMES, Hub
from homespeak.voice.speech.fake import FakeSTT, FakeTTS
from homespeak.voice.tools.base import Conversation, DeviceContext, ToolContext
from homespeak.voice.turnlog.store import TurnLog


def tool(name, args, id="c1"):
    return LLMEvent("tool_call", tool_call={"id": id, "name": name, "args": args})


def text(t):
    return LLMEvent("text", text=t)


DONE = LLMEvent("done")


def test_split_sentences():
    s, rest = split_sentences("Done. The lamp is off! And Dr. Who is 3.5 m")
    assert s == ["Done.", "The lamp is off!"]
    assert rest.strip() == "And Dr. Who is 3.5 m"


def test_message_conversion():
    msgs = [{"role": "user", "text": "hi"},
            {"role": "assistant", "text": "", "tool_calls": [{"id": "a", "name": "t", "args": {"x": 1}}]},
            {"role": "tool", "id": "a", "name": "t", "result": {"ok": True}}]
    o = to_openai_messages("sys", msgs)
    assert o[0]["role"] == "system" and o[2]["tool_calls"][0]["function"]["arguments"] == '{"x": 1}'
    assert o[3] == {"role": "tool", "tool_call_id": "a", "content": '{"ok": true}'}
    a = to_anthropic_messages(msgs)
    assert a[1]["content"][0]["type"] == "tool_use" and a[2]["content"][0]["type"] == "tool_result"


async def run_text_turn(brain, toolset, ctx, text_in, history=None):
    events = []

    async def emit(ev):
        events.append(ev)

    turn = Turn(id="t1", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=emit, text=text_in,
                history=history or [], context="[Now: test]")
    added = await brain.run_turn(turn)
    return events, added


async def test_chain_brain_tool_then_reply(toolset, ctx, services):
    llm = ScriptedLLM([[tool("ha_control", {"target": "my lamp", "action": "turn_off"}), DONE],
                       [text("Lamp's off."), DONE]])
    tts = FakeTTS()
    brain = ChainBrain("test", "SYSTEM", llm, None, tts)
    events, added = await run_text_turn(brain, toolset, ctx, "turn off my lamp")
    kinds = [e.kind for e in events]
    assert kinds[0] == "heard_final" and kinds[-1] == "reply_done"
    assert "tool_call" in kinds and "tool_result" in kinds and "reply_audio" in kinds
    assert services.ha.calls[0].entity_ids == ["light.lamp_left"]
    assert tts.spoken == ["Lamp's off."]
    assert events[-1].data["text"] == "Lamp's off."
    # the model saw the context and the tool result
    assert llm.requests[0]["messages"][-1]["text"].startswith("[Now: test]")
    assert llm.requests[1]["messages"][-1]["role"] == "tool"
    assert [m["role"] for m in added] == ["user", "assistant", "tool", "assistant"]
    assert added[0]["text"] == "turn off my lamp"      # history keeps the words, not the context


async def test_chain_last_round_answers_without_tools(toolset, ctx, services):
    """#56: a request still asking for tools at the last round gets one more call with tools off, and its words
    are spoken."""
    from homespeak.voice.brains.chain import LAST_ROUND_NOTE, MAX_ROUNDS
    services.ha.set_state("light.lamp_left", "on")
    reads = [[tool("ha_state", {"target": "my lamp"}, id=f"c{i}"), DONE] for i in range(MAX_ROUNDS - 1)]
    llm = ScriptedLLM(reads + [[text("Your lamp is on; I couldn't check the rest."), DONE]])
    tts = FakeTTS()
    brain = ChainBrain("test", "SYSTEM", llm, None, tts)
    events, added = await run_text_turn(brain, toolset, ctx, "check everything")
    assert len(llm.requests) == MAX_ROUNDS
    assert all(r["tool_choice"] is None and r["system"] == "SYSTEM" for r in llm.requests[:-1])
    last = llm.requests[-1]
    assert last["tool_choice"] == "none" and last["system"].endswith(LAST_ROUND_NOTE)
    assert "ha_state" in last["tools"]          # listed (the history has tool calls), just not callable
    assert tts.spoken == ["Your lamp is on; I couldn't check the rest."]
    assert events[-1].data["text"] == "Your lamp is on; I couldn't check the rest."
    assert added[-1]["role"] == "assistant" and added[-1]["tool_calls"] == []


async def test_chain_last_round_still_calling_tools_speaks_a_line(toolset, ctx, services):
    """#56: if the vendor ignores tool_choice and calls a tool anyway, nothing runs and a fixed line is spoken."""
    from homespeak.voice.brains.chain import MAX_ROUNDS, OUT_OF_STEPS
    llm = ScriptedLLM([[tool("ha_state", {"target": "my lamp"}, id=f"c{i}"), DONE] for i in range(MAX_ROUNDS - 1)]
                      + [[tool("ha_control", {"target": "my lamp", "action": "turn_off"}, id="late"), DONE]])
    tts = FakeTTS()
    brain = ChainBrain("test", "SYSTEM", llm, None, tts)
    events, added = await run_text_turn(brain, toolset, ctx, "check everything")
    assert services.ha.calls == []                      # the late ha_control never ran
    assert sum(e.kind == "tool_call" for e in events) == MAX_ROUNDS - 1
    assert tts.spoken == [OUT_OF_STEPS]
    assert events[-1].data["text"] == OUT_OF_STEPS
    assert added[-1] == {"role": "assistant", "text": OUT_OF_STEPS, "tool_calls": []}


async def test_chain_without_tools_has_no_last_round_note(ctx):
    from homespeak.voice.tools.base import ToolSet
    llm = ScriptedLLM([[text("Hi."), DONE]])
    brain = ChainBrain("test", "SYSTEM", llm, None, FakeTTS())
    await run_text_turn(brain, ToolSet(), ctx, "hello")
    assert llm.requests[0]["tool_choice"] is None


async def test_chain_brain_from_audio(toolset, ctx):
    llm = ScriptedLLM([[text("Hello."), DONE]])
    brain = ChainBrain("test", "S", llm, FakeSTT("hi there"), FakeTTS())
    events = []

    async def emit(ev):
        events.append(ev)

    async def audio():
        for _ in range(3):
            yield b"\0" * 640

    await brain.run_turn(Turn(id="t", device=ctx.device, tools=toolset, tool_ctx=ctx, emit=emit, audio_in=audio()))
    kinds = [e.kind for e in events]
    assert kinds[:3] == ["heard_partial", "end_of_speech", "heard_final"]


async def test_chain_brain_empty_heard(toolset, ctx):
    brain = ChainBrain("test", "S", ScriptedLLM([]), None, FakeTTS())
    events, added = await run_text_turn(brain, toolset, ctx, "  ")
    assert events[-1].kind == "reply_done" and events[-1].data["empty"] and added == []


# ------------------------------------------------------------------ hub
class FakeLink:
    def __init__(self):
        self.text: list[dict] = []
        self.audio: list[protocol.AudioFrame] = []
        self.closed = False

    async def send_str(self, s):
        self.text.append(json.loads(s))

    async def send_bytes(self, b):
        self.audio.append(protocol.unpack_audio(b))

    async def close(self, *, code=1000, message=b""):
        self.closed = True
        self.close_code = code

    def types(self):
        return [m["t"] for m in self.text]


def speech_frame():
    t = np.arange(320) / 16000
    return (np.sin(2 * np.pi * 220 * t) * 8000).astype("<i2").tobytes()


SILENCE = b"\0" * 640


@pytest.fixture
def hub_factory(cfg, services, toolset):
    def make(responses, stt_text="turn off my lamp"):
        llm = ScriptedLLM(responses)
        brains = {"test": ChainBrain("test", "S", llm, FakeSTT(stt_text), FakeTTS())}
        hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
        hub.llm = llm
        return hub
    return make


async def connect(hub, name="voice-left"):
    link = FakeLink()
    sat = await hub.satellite_connected(name, link)
    await hub.satellite_message(sat, {"t": "hello", "fw": "test", "caps": {"sounds": [{"id": "ocean", "hash": "x"}]},
                                      "mute": False})
    return sat, link


async def feed(hub, sat, frames_, gap=0.0):
    for f in frames_:
        hub.satellite_audio(sat, sat.turn.number if sat.turn else 0, f)
        await asyncio.sleep(gap)


async def wait_turn_end(hub, timeout=3.0):
    hub.turn_done.clear()
    await asyncio.wait_for(hub.turn_done.wait(), timeout)


async def test_hub_full_turn(hub_factory, services):
    services.ha.set_state("light.lamp_left", "on")
    hub = hub_factory([[tool("ha_control", {"target": "my lamp", "action": "turn_off"}), DONE],
                       [text("Done."), DONE]])
    scr_link = FakeLink()
    await hub.screen_connected("nightstand-left", scr_link)
    sat, link = await connect(hub)
    assert link.types()[0] == "welcome"
    await hub.satellite_message(sat, {"t": "wake", "word": "hey_jarvis", "score": 0.9})
    await asyncio.sleep(0.06)                      # arbitration window
    assert "turn_start" in link.types()
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12 + [SILENCE] * 3)
    hub.satellite_audio(sat, sat.turn.number, SILENCE)
    # end the exchange's audio: the fake STT drains until the queue closes on heard_final; close it explicitly
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    t = link.types()
    for want in ("listening", "thinking", "speaking", "reply_end", "turn_end"):
        assert want in t, (want, t)
    assert link.text[-1]["reason"] == "done"
    assert link.audio and all(f.kind == protocol.KIND_SPEAKER for f in link.audio)
    assert services.ha.state("light.lamp_left")["state"] == "off"
    st = [m for m in scr_link.text if m["t"] in ("heard", "reply", "state")]
    assert {"t": "heard", "text": "turn off my lamp", "final": True} in st
    assert any(m["t"] == "reply" and m["final"] and m["text"] == "Done." for m in st)
    assert st[-1] == {"t": "state", "phase": "idle", "turn": 1}
    rec = hub.turnlog.recent(5)[0]
    assert rec.heard == "turn off my lamp" and rec.reply == "Done."
    assert rec.tool_calls[0]["name"] == "ha_control" and rec.tool_calls[0]["result"]["ok"]
    assert rec.device == "voice-left" and rec.wake["word"] == "hey_jarvis"
    assert "end_of_speech_to_action" in rec.latency


async def test_safe_mode_refusal_reaches_the_screen(hub_factory, services):
    # the model asks to open the garage; the server refuses and the screen shows the server's words
    hub = hub_factory([[tool("ha_control", {"target": "garage", "action": "open"}), DONE],
                       [text("I can't open the garage from here."), DONE]])
    scr_link = FakeLink()
    await hub.screen_connected("nightstand-left", scr_link)
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12 + [SILENCE] * 3)
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert services.ha.calls == []
    refused = [m for m in scr_link.text if m["t"] == "refused"]
    assert refused and refused[0]["reason"] == "safe_mode" and "can't open the garage" in refused[0]["text"]


async def test_no_speech_ends_turn_silently(hub_factory):
    hub = hub_factory([])
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    assert link.text[-2] == {"t": "turn_start", "turn": 1, "tap": True}
    await feed(hub, sat, [SILENCE] * 5)
    await wait_turn_end(hub)
    assert link.text[-1] == {"t": "turn_end", "turn": 1, "reason": "timeout"}
    assert hub.llm.requests == []


async def test_mute_cancels_and_blocks(hub_factory):
    hub = hub_factory([])
    scr = FakeLink()
    await hub.screen_connected("nightstand-left", scr)
    sat, link = await connect(hub)
    await hub.start_turn(sat)
    await hub.satellite_message(sat, {"t": "mute", "state": True})
    assert link.text[-1]["t"] == "turn_end" and link.text[-1]["reason"] == "muted"
    assert {"t": "mute", "state": True, "device": True, "screen": False} in scr.text
    assert await hub.start_turn(sat) is None
    await hub.satellite_message(sat, {"t": "wake", "score": 1})
    await asyncio.sleep(0.05)
    assert link.types().count("turn_start") == 1


async def test_screen_mute_button(hub_factory):
    """mute.set from the screen (protocol 1.1): mutes the satellite server-side, survives a device reconnect and
    the device's own hello, and is reported back with which side muted it."""
    hub = hub_factory([])
    scr = FakeLink()
    s = await hub.screen_connected("nightstand-left", scr)
    sat, link = await connect(hub)
    await hub.start_turn(sat)
    await hub.screen_message(s, {"t": "mute.set", "state": True})
    assert link.text[-1]["t"] == "turn_end" and link.text[-1]["reason"] == "muted"
    assert scr.text[-1] == {"t": "mute", "state": True, "device": False, "screen": True}
    assert await hub.start_turn(sat) is None
    await hub.satellite_message(sat, {"t": "wake", "score": 1})
    await asyncio.sleep(0.05)
    assert link.types().count("turn_start") == 1
    # the device reconnects (its hello says mute: false): still muted from the screen
    sat2, link2 = await connect(hub)
    assert sat2.muted and not sat2.mute
    assert scr.text[-1]["t"] != "mute" or scr.text[-1]["state"] is True
    assert {"t": "mute", "state": True, "device": False, "screen": True} in scr.text[-8:]
    assert await hub.start_turn(sat2) is None
    # a new screen link gets the state at once
    scr2 = FakeLink()
    await hub.screen_connected("nightstand-left", scr2)
    assert {"t": "mute", "state": True, "device": False, "screen": True} in scr2.text
    await hub.screen_message(s, {"t": "mute.set", "state": False})
    assert not sat2.muted
    assert await hub.start_turn(sat2) is not None


async def test_screen_mute_while_satellite_offline(hub_factory):
    hub = hub_factory([])
    scr = FakeLink()
    s = await hub.screen_connected("nightstand-left", scr)
    await hub.screen_message(s, {"t": "mute.set", "state": True})
    assert scr.text[-1] == {"t": "mute", "state": True, "device": False, "screen": True}
    sat, _ = await connect(hub)
    assert sat.muted


async def test_arbitration_picks_highest_score(hub_factory):
    hub = hub_factory([])
    left, ll = await connect(hub, "voice-left")
    right, rl = await connect(hub, "voice-right")
    await hub.satellite_message(left, {"t": "wake", "score": 0.6})
    await hub.satellite_message(right, {"t": "wake", "score": 0.9})
    await asyncio.sleep(0.08)
    assert "turn_start" in rl.types() and "turn_reject" in ll.types()
    await hub.cancel_turn(right)


async def test_late_wake_from_another_device_loses(hub_factory):
    """#83, Dec 20: a laptop's wake came 368 ms after a Satellite1's, after the window, and both answered."""
    hub = hub_factory([])
    hub.cfg.turns.late_wake_ms = 1000
    left, ll = await connect(hub, "voice-left")
    right, rl = await connect(hub, "voice-right")
    await hub.satellite_message(left, {"t": "wake", "score": 0.9})
    await asyncio.sleep(0.08)                      # the 30 ms window has closed: left's turn is open
    assert "turn_start" in ll.types()
    await hub.cancel_turn(left)                    # even once that turn is over, the late wake is the same words
    await hub.satellite_message(right, {"t": "wake", "score": 0.99})
    await asyncio.sleep(0.08)
    assert "turn_start" not in rl.types() and rl.text[-1] == {"t": "turn_reject", "reason": "other_device"}
    assert right.turn is None


async def test_wake_after_late_window_opens_a_turn(hub_factory):
    hub = hub_factory([])
    hub.cfg.turns.late_wake_ms = 50
    left, ll = await connect(hub, "voice-left")
    right, rl = await connect(hub, "voice-right")
    hub.cfg.device("voice-right").room = "office"          # not busy: another room
    await hub.satellite_message(left, {"t": "wake", "score": 0.9})
    await asyncio.sleep(0.12)
    await hub.satellite_message(right, {"t": "wake", "score": 0.9})
    await asyncio.sleep(0.08)
    assert "turn_start" in rl.types() and left.turn is not None
    await hub.cancel_turn(left)
    await hub.cancel_turn(right)


async def test_busy_room_rejects_other_devices_wakes(hub_factory):
    """While one device in a room is in a turn (here its follow-up could hear the other's reply), the other
    device's wake opens nothing; in another room it does; push-to-talk always does."""
    hub = hub_factory([])
    hub.cfg.turns.late_wake_ms = 0
    left, ll = await connect(hub, "voice-left")
    right, rl = await connect(hub, "voice-right")
    await hub.start_turn(left)
    await hub.satellite_message(right, {"t": "wake", "score": 0.99})
    await asyncio.sleep(0.08)
    assert right.turn is None and rl.text[-1] == {"t": "turn_reject", "reason": "other_device"}
    await hub.satellite_message(right, {"t": "wake", "word": "push_to_talk", "score": 1})
    await asyncio.sleep(0.08)
    assert right.turn is not None
    await hub.cancel_turn(right)
    hub.cfg.device("voice-right").room = "office"
    await hub.satellite_message(right, {"t": "wake", "score": 0.99})
    await asyncio.sleep(0.08)
    assert right.turn is not None
    await hub.cancel_turn(left)
    await hub.cancel_turn(right)


async def test_wake_priority_beats_score(hub_factory):
    """The owner, Dec 20: the Satellite1 answers when the laptop hears the wake too. Scores from different wake
    engines don't compare (microWakeWord always reports 0.9), so wake_priority comes first."""
    hub = hub_factory([])
    left, ll = await connect(hub, "voice-left")
    right, rl = await connect(hub, "voice-right")
    hub.cfg.device("voice-left").wake_priority = 1
    await hub.satellite_message(right, {"t": "wake", "score": 0.99})
    await hub.satellite_message(left, {"t": "wake", "score": 0.9})
    await asyncio.sleep(0.08)
    assert "turn_start" in ll.types() and "turn_reject" in rl.types()
    await hub.cancel_turn(left)


async def test_push_to_talk_beats_a_preferred_device(hub_factory):
    """Review on #98: a button press on one device and a higher-priority device's wake in the same window: the
    press wins (someone chose that device)."""
    hub = hub_factory([])
    left, ll = await connect(hub, "voice-left")
    right, rl = await connect(hub, "voice-right")
    hub.cfg.device("voice-left").wake_priority = 1
    await hub.satellite_message(right, {"t": "wake", "word": "push_to_talk", "score": 1})
    await hub.satellite_message(left, {"t": "wake", "word": "hey_jarvis", "score": 0.9})
    await asyncio.sleep(0.08)
    assert right.turn is not None and left.turn is None and "turn_reject" in ll.types()
    await hub.cancel_turn(right)


async def test_winner_waits_for_a_preferred_device_in_its_room(hub_factory):
    """The laptop's wake wins the window alone, but the Satellite1 (higher priority, same room, idle) is given
    priority_wait_ms to wake too; it does and takes the turn. If it never wakes the laptop answers."""
    hub = hub_factory([])
    hub.cfg.turns.priority_wait_ms = 100
    left, ll = await connect(hub, "voice-left")
    right, rl = await connect(hub, "voice-right")
    hub.cfg.device("voice-left").wake_priority = 1
    await hub.satellite_message(right, {"t": "wake", "score": 0.99, "pre_ms": 1500})
    await asyncio.sleep(0.06)                      # after the 30 ms window, inside the wait
    assert right.turn is None
    await hub.satellite_message(left, {"t": "wake", "score": 0.9})
    await asyncio.sleep(0.12)
    assert left.turn is not None and right.turn is None and "turn_reject" in rl.types()
    await hub.cancel_turn(left)
    hub._last_win = None
    await asyncio.sleep(0.01)
    await hub.satellite_message(right, {"t": "wake", "score": 0.99, "pre_ms": 1500})
    await asyncio.sleep(0.2)
    assert right.turn is not None
    await hub.cancel_turn(right)
    hub._last_win = None
    await asyncio.sleep(0.01)
    # a device that doesn't hold its audio (no pre_ms) never waits: its mic opens only at turn_start
    await hub.satellite_message(right, {"t": "wake", "score": 0.99})
    await asyncio.sleep(0.06)
    assert right.turn is not None
    await hub.cancel_turn(right)


async def test_screen_controls(hub_factory, services, device_send):
    hub = hub_factory([])
    sat, link = await connect(hub)
    scr = FakeLink()
    s = await hub.screen_connected("nightstand-left", scr)
    assert {"satellite", "mute", "timers", "sounds", "sound", "state"} <= set(scr.types())
    await hub.screen_message(s, {"t": "sound.toggle"})
    assert link.text[-1] == {"t": "sound.play", "sound": "ocean"}
    await hub.screen_message(s, {"t": "sound.volume", "level": 5})
    assert link.text[-1] == {"t": "sound.volume", "level": 5}
    # the device reports, the screen follows
    await hub.satellite_message(sat, {"t": "sound.state", "playing": True, "sound": "ocean", "volume": 5})
    assert scr.text[-1]["t"] == "sound" and scr.text[-1]["playing"]
    # the screen's sleep timer: on the playing sound, without restarting it; n = null clears it
    await hub.screen_message(s, {"t": "sound.minutes", "n": 30})
    assert link.text[-1] == {"t": "sound.play", "sound": "ocean", "minutes": 30.0}
    await hub.screen_message(s, {"t": "sound.minutes", "n": None})
    assert link.text[-1] == {"t": "sound.play", "sound": "ocean"}
    await hub.satellite_message(sat, {"t": "sound.state", "playing": True, "sound": "ocean", "volume": 5})
    await hub.screen_message(s, {"t": "sound.toggle"})
    assert link.text[-1] == {"t": "sound.stop"}
    await hub.screen_message(s, {"t": "tap_listen"})
    assert sat.turn is not None
    await hub.screen_message(s, {"t": "cancel"})
    assert sat.turn is None


async def test_timers_pushed_to_device_and_screen(hub_factory, services):
    hub = hub_factory([])
    sat, link = await connect(hub)
    scr = FakeLink()
    s = await hub.screen_connected("nightstand-left", scr)
    t = await services.timers.add("voice-left", 60, "tea")
    assert link.text[-1]["t"] == "timers" and link.text[-1]["list"][0]["label"] == "tea"
    assert scr.text[-1]["t"] == "timers"
    await hub.screen_message(s, {"t": "timer.cancel", "id": t.id})
    assert link.text[-1] == {"t": "timers", "list": []}
    await services.timers.add("voice-left", 60, "x")
    services.timers.now.t += 60
    await hub.satellite_message(sat, {"t": "timer.rang", "id": services.timers.list()[0].id})
    pushed = [m for m in link.text if m["t"] == "timers"][-1]
    assert services.timers.list()[0].ringing and pushed["list"][0]["ringing"]   # rings until stopped
    await hub.satellite_message(sat, {"t": "timer.stop"})
    assert services.timers.list() == []


async def test_follow_up_exchange(hub_factory, services):
    hub = hub_factory([[text("Which lamp?"), DONE], [text("Okay."), DONE]])
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    await feed(hub, sat, [speech_frame()] * 12)
    sat.turn.queue.put_nowait(None)
    # wait for the follow-up window to open, then speak again
    for _ in range(100):
        if sat.turn and sat.turn.phase == "follow_up":
            break
        await asyncio.sleep(0.01)
    assert sat.turn.phase == "follow_up"
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.sleep(0.05)
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert link.types().count("reply_end") == 2
    assert len(hub.llm.requests) == 2
    # the second request carries the first exchange as history
    assert hub.llm.requests[1]["messages"][1]["text"] == "Which lamp?"


async def test_unanswered_follow_up_ends_turn(hub_factory):
    hub = hub_factory([[text("Which lamp?"), DONE], [DONE]])
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    await feed(hub, sat, [speech_frame()] * 12)
    sat.turn.queue.put_nowait(None)
    for _ in range(100):
        if sat.turn and sat.turn.phase == "follow_up":
            break
        await asyncio.sleep(0.01)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)        # noise the model has nothing to say to
    await asyncio.sleep(0.05)
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert link.types().count("reply_end") == 1
    assert link.text[-1]["reason"] == "done"
    assert not await _turn0_audio(link, 0.4)          # a follow-up nobody answered gets no missed cue (#70)


async def _turn0_audio(link, wait=3.0):
    """The speaker audio sent outside any turn (turn 0), once none has come for 0.5 s (it is paced), or after
    `wait` s."""
    n, still = -1, 0
    for _ in range(int(wait / 0.05)):
        await asyncio.sleep(0.05)
        got = len([f for f in link.audio if f.turn == 0])
        still = still + 1 if got == n else 0
        if got and still >= 10:
            break
        n = got
    return b"".join(f.pcm for f in link.audio if f.turn == 0)


async def _empty_reply_turn(hub, tap=False):
    sat, link = await connect(hub)
    hub.night_now = lambda: False
    if tap:
        await hub.start_turn(sat, tap=True)
    else:
        await hub.satellite_message(sat, {"t": "wake", "word": "hey_jarvis", "score": 0.9})
        await asyncio.sleep(0.06)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    return sat, link


async def test_missed_cue_after_a_wake_turn_with_no_reply(hub_factory):
    """#70: woken, words heard ("Flair Russian Noyes."), the model said nothing: a soft cue as turn-0 audio."""
    from homespeak.voice.sounds.cue import missed_pcm
    hub = hub_factory([[DONE]], stt_text="Flair Russian Noyes.")
    sat, link = await _empty_reply_turn(hub)
    assert "turn_end" in link.types()
    assert "reply_end" not in link.types()                       # no follow-up window, as before
    pcm = await _turn0_audio(link)
    assert pcm == missed_pcm(5)                                   # the day volume (5)
    assert hub.turnlog.recent(1)[0].wake.get("missed_cue") is True
    # a tap too
    hub2 = hub_factory([[DONE]], stt_text="Flair Russian Noyes.")
    _, link2 = await _empty_reply_turn(hub2, tap=True)
    assert await _turn0_audio(link2)


async def test_no_missed_cue_when_nothing_was_heard_or_answered(hub_factory):
    hub = hub_factory([[DONE]], stt_text="")                      # heard no words: silent as before
    _, link = await _empty_reply_turn(hub)
    assert not await _turn0_audio(link, 0.4)
    hub = hub_factory([[text("Ten thirty."), DONE]], stt_text="what time is it")
    _, link = await _empty_reply_turn(hub)
    assert not await _turn0_audio(link, 0.4)


async def test_missed_cue_follows_the_night_volume(hub_factory, cfg, services):
    import dataclasses
    from homespeak.voice.sounds.cue import missed_pcm
    from homespeak.voice.sounds.wake import WakeSound
    hub = hub_factory([[DONE]], stt_text="Flair Russian Noyes.")
    sat, link = await connect(hub)
    hub.night_now = lambda: True
    dev = dataclasses.replace(hub._dev(sat.name), wake_sound=WakeSound("soft", 5, 2))
    hub._dev = lambda name: dev
    await hub._missed_cue(sat)
    assert await _turn0_audio(link) == missed_pcm(2)              # night: night_volume
    link.audio.clear()
    dev = dataclasses.replace(dev, wake_sound=WakeSound("soft", 5, 0))
    await hub._missed_cue(sat)
    assert not await _turn0_audio(link, 0.3)                      # wake sound off at night: no cue
    dev = dataclasses.replace(dev, wake_sound=WakeSound("off", 5, 2))
    hub.night_now = lambda: False
    await hub._missed_cue(sat)
    assert not await _turn0_audio(link, 0.3)


async def test_brain_error_uses_fallback(cfg, services, toolset):
    cfg.fallback_brain = "other"

    class Boom(ChainBrain):
        async def run_turn(self, turn):
            await turn.emit(TurnEvent("heard_final", {"text": "turn off my lamp"}))
            raise RuntimeError("vendor down")

    good = ChainBrain("other", "S", ScriptedLLM([[text("Done."), DONE]]), None, FakeTTS())
    brains = {"test": Boom("test", "S", ScriptedLLM([]), None, None), "other": good}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    recs = hub.turnlog.recent(5)
    assert {r.brain for r in recs} == {"test", "other"}
    assert any(r.reply == "Done." for r in recs)
    assert link.audio


async def test_fallback_still_runs_after_a_working_cue_alone(cfg, services, toolset):
    """#31 (Codex review): the primary brain played only the "working on it" filler, then failed: the fallback
    still answers, and gives no second cue."""
    cfg.fallback_brain = "other"

    class SlowThenBoom(ChainBrain):
        async def run_turn(self, turn):
            await turn.emit(TurnEvent("heard_final", {"text": "turn off my lamp"}))
            await turn.emit(TurnEvent("reply_audio", {"filler": True, "filler_start": True}, audio=b"\0\0" * 320))
            raise RuntimeError("vendor timed out")

    seen = {}

    class Other(ChainBrain):
        async def run_turn(self, turn):
            seen["waited"] = turn.waited
            return await super().run_turn(turn)

    good = Other("other", "S", ScriptedLLM([[text("Done."), DONE]]), None, FakeTTS())
    brains = {"test": SlowThenBoom("test", "S", ScriptedLLM([]), None, None), "other": good}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    hub.night_now = lambda: False
    sat, link = await connect(hub)
    states = []
    real_screen = hub.to_screen

    async def to_screen(device, t, **kw):
        if t == "state":
            states.append(kw.get("phase"))
        return await real_screen(device, t, **kw)

    hub.to_screen = to_screen
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    recs = hub.turnlog.recent(5)
    assert {r.brain for r in recs} == {"test", "other"}
    assert any(r.reply == "Done." for r in recs)
    assert seen["waited"] is True
    assert "speaking" in states                       # the fallback's answer moves the screen on (not only the cue)


async def test_speaker_pacing_restarts_after_a_gap(hub_factory):
    """#31 (Codex review): audio after a gap (a "working on it" cue, then the answer seconds later) is paced from
    now, never sent at once to make up the gap, so the device is never more than its lead ahead."""
    import time as _time
    from types import SimpleNamespace
    hub = hub_factory([[DONE]])
    sat, link = await connect(hub)
    at = SimpleNamespace(sat=sat, cancelled=asyncio.Event(), exchange_cancel=asyncio.Event(), number=1, spk_seq=0)
    clock = {"start": _time.monotonic() - 5, "samples": 16000}                # 1 s played, 4 s ago
    t0 = _time.monotonic()
    await hub._send_speaker(at, b"\0\0" * 16000, clock)                        # 1 s more
    assert _time.monotonic() - t0 > 1.0 - sat.lead_s - 0.15
    assert clock["start"] >= t0


async def test_display_device_gets_the_screen_messages(hub_factory, services):
    # a device that shows its own UI (the Mac app: hello caps.display) gets heard/reply/state/level/refused on its
    # own link, with no screen paired, but not the screen's copies of what it already has (timers, mute)
    hub = hub_factory([[tool("ha_control", {"target": "garage", "action": "open"}), DONE],
                       [text("I can't open the garage from here."), DONE]])
    link = FakeLink()
    sat = await hub.satellite_connected("voice-left", link)
    await hub.satellite_message(sat, {"t": "hello", "fw": "mac-0.1", "mute": False,
                                      "caps": {"sounds": [], "display": True}})
    assert "sounds" in link.types()
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12 + [SILENCE] * 3)
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    t = link.types()
    for want in ("state", "level", "heard", "reply", "refused"):
        assert want in t, (want, t)
    assert "mute" not in t and "satellite" not in t
    assert [m for m in link.text if m["t"] == "state"][-1]["phase"] == "idle"
    plain, plain_link = await connect(hub, "voice-left")         # without caps.display: device messages only
    assert not {"heard", "reply", "state", "sounds"} & set(plain_link.types())


async def test_a_click_does_not_open_a_follow_up(hub_factory):
    from homespeak.voice.devices.hub import SPEECH_START_FRAMES
    hub = hub_factory([[text("Which lamp?"), DONE], [text("Okay."), DONE]])
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    await feed(hub, sat, [speech_frame()] * 12)
    sat.turn.queue.put_nowait(None)
    for _ in range(100):
        if sat.turn and sat.turn.phase == "follow_up":
            break
        await asyncio.sleep(0.01)
    at = sat.turn
    # a click: one loud frame (the VAD's hangover makes it five), then quiet
    await feed(hub, sat, [speech_frame()] + [SILENCE] * 20)
    assert at.phase == "follow_up" and not at.speech.is_set()
    assert SPEECH_START_FRAMES > 5
    # words: sustained speech opens it, and the pre-roll keeps their start
    await feed(hub, sat, [speech_frame()] * SPEECH_START_FRAMES)
    await asyncio.sleep(0.02)
    assert at.phase in ("listening", "thinking", "speaking")
    hub.turn_done.clear()
    at.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(hub.llm.requests) == 2


async def test_preroll_holds_the_start_of_words(hub_factory):
    from homespeak.voice.devices.hub import PREROLL_FRAMES, SPEECH_START_FRAMES
    assert PREROLL_FRAMES - SPEECH_START_FRAMES >= 15            # 300 ms from before the speech was confirmed


async def test_noise_the_stt_never_ends_stops_listening(hub_factory, monkeypatch):
    """Scribe never commits on noise: the hub stops sending audio after QUIET_END_S without speech."""
    import homespeak.voice.devices.hub as hub_mod
    monkeypatch.setattr(hub_mod, "QUIET_END_S", 0.2)
    hub = hub_factory([], stt_text="")
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)                 # a burst of noise, then the room

    async def room():
        while sat.turn:
            hub.satellite_audio(sat, sat.turn.number, SILENCE)
            await asyncio.sleep(0.02)
    feeder = asyncio.create_task(room())
    t0 = asyncio.get_running_loop().time()
    await asyncio.wait_for(hub.turn_done.wait(), 3)              # max_turn_seconds is 20
    feeder.cancel()
    assert asyncio.get_running_loop().time() - t0 < 1.5
    assert hub.llm.requests == [] and link.types().count("reply_end") == 0


async def test_quiet_cap_waits_while_speech_goes_on(hub_factory, monkeypatch):
    import homespeak.voice.devices.hub as hub_mod
    monkeypatch.setattr(hub_mod, "QUIET_END_S", 0.2)
    hub = hub_factory([[text("Done."), DONE]])
    sat, link = await connect(hub)
    at = await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    for _ in range(30):                                          # 0.6 s of continuous speech: longer than the cap
        hub.satellite_audio(sat, at.number, speech_frame())
        await asyncio.sleep(0.02)
    assert at.phase == "listening" and sat.turn is at
    await asyncio.wait_for(hub.turn_done.wait(), 3)              # then quiet: the audio ends, the reply plays
    assert len(hub.llm.requests) == 1


async def test_wake_below_min_wake_score_starts_no_turn(hub_factory, caplog):
    # Dec 15: a client run with --wake-threshold 0.25 woke on a video at 0.258; the server's floor holds anyway
    hub = hub_factory([])
    assert hub.cfg.turns.min_wake_score == 0.5
    sat, link = await connect(hub)
    with caplog.at_level("INFO", logger="homespeak.voice.devices.hub"):
        for score in (0.258, 0.47, 0.499, None, "junk"):
            await hub.satellite_message(sat, {"t": "wake", "word": "hey_jarvis", "score": score})
    await asyncio.sleep(0.06)
    assert sat.turn is None and "turn_start" not in link.types()
    assert "below min_wake_score 0.50; ignored" in caplog.text
    await hub.satellite_message(sat, {"t": "wake", "word": "hey_jarvis", "score": 0.5})    # at the floor: wakes
    await asyncio.sleep(0.06)
    assert "turn_start" in link.types()
    await hub.cancel_turn(sat)


async def test_push_to_talk_and_screen_tap_pass_any_min_wake_score(hub_factory):
    # voice_dev and the other screens start turns with tap_listen, never a wake: the floor must not touch them
    hub = hub_factory([])
    hub.cfg.turns.min_wake_score = 1.0
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "wake", "word": "push_to_talk", "score": 1})
    await asyncio.sleep(0.06)
    assert sat.turn is not None
    await hub.cancel_turn(sat)
    s = await hub.screen_connected("nightstand-left", FakeLink())
    await hub.screen_message(s, {"t": "tap_listen"})
    assert sat.turn is not None and sat.turn.tap
    await hub.cancel_turn(sat)


def test_min_wake_score_config(tmp_path):
    from pathlib import Path

    import yaml

    from homespeak.voice.config import ConfigError, load_config
    src = Path(__file__).parent / "data" / "voice.yaml"
    raw = yaml.safe_load(src.read_text())
    for value, ok in ((0.6, True), ("0.7", True), (1.5, False), ("high", False)):
        raw["turns"]["min_wake_score"] = value
        p = tmp_path / "voice.yaml"
        p.write_text(yaml.safe_dump(raw))
        if ok:
            assert load_config(p, env={}).turns.min_wake_score == float(value)
        else:
            with pytest.raises(ConfigError):
                load_config(p, env={})


async def test_openai_chat_llm_sends_tool_choice(aiohttp_server, toolset):
    """#56: the last round's tool_choice reaches the request body (and is left out otherwise)."""
    from aiohttp import web

    from homespeak.voice.brains.llm import OpenAIChatLLM
    bodies = []

    async def chat(req):
        bodies.append(await req.json())
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        await resp.write(b'data: {"choices": [{"delta": {"content": "Hi."}}]}\n\ndata: [DONE]\n\n')
        return resp

    app = web.Application()
    app.router.add_post("/api/v1/chat/completions", chat)
    srv = await aiohttp_server(app)
    llm = OpenAIChatLLM("m", api_key="k", base_url=str(srv.make_url("/api/v1")))
    tools = list(toolset.tools.values())[:1]
    for tc in (None, "none"):
        async for _ in llm.stream("S", [{"role": "user", "text": "hi"}], tools, **({"tool_choice": tc} if tc else {})):
            pass
    assert "tool_choice" not in bodies[0] and bodies[1]["tool_choice"] == "none"


def test_call_batches_group_only_runs_of_reads():
    from homespeak.voice.brains.base import call_batches
    names = ["get_weather", "get_calendar_events", "ha_control", "ha_state", "ha_list", "set_timer", "get_time"]
    calls = [{"id": str(i), "name": n, "args": {}} for i, n in enumerate(names)]
    assert [[c["name"] for c in b] for b in call_batches(calls)] == [
        ["get_weather", "get_calendar_events"], ["ha_control"], ["ha_state", "ha_list"], ["set_timer"], ["get_time"]]
    # nothing that changes the house, asks for a yes or goes through safe mode is ever batched
    from homespeak.voice.tools.base import READ_ONLY_TOOLS
    assert not READ_ONLY_TOOLS & {"ha_control", "good_night", "set_timer", "set_reminder", "play_music",
                                  "send_to_phone", "send_to_car", "play_sound", "add_to_shopping_list"}


async def test_chain_runs_read_only_tools_at_once(ctx):
    """#57: reads asked in one round run together; an action waits for them and runs alone; results keep the
    order asked."""
    from homespeak.voice.tools.base import Tool, ToolSet
    log = []

    def slow(name, delay):
        async def h(args, c):
            log.append(("start", name))
            await asyncio.sleep(delay)
            log.append(("end", name))
            return {"name": name}
        return Tool(name, name, {"type": "object", "properties": {}}, h)

    ts = ToolSet()
    for t in (slow("get_weather", 0.2), slow("get_travel_time", 0.2), slow("ha_control", 0.01),
              slow("get_time", 0)):
        ts.add(t)
    llm = ScriptedLLM([[tool("get_weather", {}, "a"), tool("get_travel_time", {}, "b"), tool("ha_control", {}, "c"),
                        tool("get_time", {}, "d"), DONE], [text("OK."), DONE]])
    brain = ChainBrain("test", "S", llm, None, FakeTTS())
    t0 = asyncio.get_running_loop().time()
    events, added = await run_text_turn(brain, ts, ctx, "weather, drive, lamp, time")
    assert log[:2] == [("start", "get_weather"), ("start", "get_travel_time")]       # both started at once
    assert log.index(("start", "ha_control")) > log.index(("end", "get_weather"))   # the action waits for both
    assert log.index(("start", "get_time")) > log.index(("end", "ha_control"))
    assert asyncio.get_running_loop().time() - t0 < 0.35       # not 0.2 + 0.2 one after the other
    assert [m["id"] for m in added if m["role"] == "tool"] == ["a", "b", "c", "d"]
    assert [m["id"] for m in llm.requests[1]["messages"] if m["role"] == "tool"] == ["a", "b", "c", "d"]
    results = [e.data["id"] for e in events if e.kind == "tool_result"]
    assert results == ["a", "b", "c", "d"]


async def test_parallel_web_search_still_blocks_the_action_after_it(toolset, ctx, services):
    """The taint rule keeps working: a web search and an action asked in one round, the action is refused."""
    llm = ScriptedLLM([[tool("web_search", {"query": "weather"}, "a"), tool("get_time", {}, "b"),
                        tool("ha_control", {"target": "my lamp", "action": "turn_off"}, "c"), DONE],
                       [text("Done."), DONE]])
    brain = ChainBrain("test", "S", llm, None, FakeTTS())
    _, added = await run_text_turn(brain, toolset, ctx, "search and turn off my lamp")
    assert services.ha.calls == []
    assert "web search" in next(m for m in added if m.get("id") == "c")["result"]["error"]


def slow_toolset(delay=0.2, names=("get_weather",)):
    from homespeak.voice.tools.base import Tool, ToolSet

    def mk(name):
        async def h(args, c):
            await asyncio.sleep(delay)
            return {"ok": name}
        return Tool(name, name, {"type": "object", "properties": {}}, h)
    ts = ToolSet()
    for n in names:
        ts.add(mk(n))
    return ts


async def test_slow_tool_gets_a_spoken_filler_once(ctx, monkeypatch):
    """#59: a slow tool round with nothing said first gets "One moment." in the agent's voice, once per exchange,
    queued before the answer (never over it) and kept out of the reply and the history."""
    from homespeak.voice.brains import base as brain_base
    from homespeak.voice.brains.chain import FILLER
    monkeypatch.setattr(brain_base, "SLOW_TOOL_S", 0.05)
    llm = ScriptedLLM([[tool("get_weather", {}, "a"), DONE], [tool("get_weather", {}, "b"), DONE],
                       [text("Rain tonight."), DONE]])
    tts = FakeTTS()
    brain = ChainBrain("test", "S", llm, None, tts)
    events, added = await run_text_turn(brain, slow_toolset(), ctx, "will it rain?")
    assert tts.spoken == [FILLER, "Rain tonight."]
    assert [e.kind for e in events].count("tool_wait") == 1
    audio = [e for e in events if e.kind == "reply_audio"]
    assert audio[0].data == {"filler": True, "filler_start": True} and audio[-1].data == {}
    assert events[-1].data["text"] == "Rain tonight."
    assert FILLER not in " ".join(m.get("text") or "" for m in added)


async def test_no_filler_when_the_model_spoke_or_the_tool_is_quick(ctx, monkeypatch):
    from homespeak.voice.brains import base as brain_base
    monkeypatch.setattr(brain_base, "SLOW_TOOL_S", 0.05)
    llm = ScriptedLLM([[text("Let me check."), tool("get_weather", {}, "a"), DONE], [text("Rain."), DONE]])
    tts = FakeTTS()
    events, _ = await run_text_turn(ChainBrain("test", "S", llm, None, tts), slow_toolset(), ctx, "rain?")
    assert tts.spoken == ["Let me check.", "Rain."]
    assert "tool_wait" in [e.kind for e in events]            # still logged
    llm = ScriptedLLM([[tool("get_weather", {}, "a"), DONE], [text("Rain."), DONE]])
    tts = FakeTTS()
    ctx.conversation.turn_index += 1
    events, _ = await run_text_turn(ChainBrain("test", "S", llm, None, tts), slow_toolset(0.0), ctx, "rain?")
    assert tts.spoken == ["Rain."] and "tool_wait" not in [e.kind for e in events]


async def test_filler_audio_is_not_first_audio_in_the_turn_log():
    from homespeak.voice.turnlog.store import Recorder, TurnRecord
    r = Recorder(TurnRecord(id="x", started_at=0, device="d", room="r", brain="b"))
    r.event(TurnEvent("tool_wait", {"names": ["get_weather"]}, t=1.0))
    r.event(TurnEvent("reply_audio", {"filler": True}, audio=b"\0\0", t=1.1))
    r.event(TurnEvent("reply_audio", {}, audio=b"\0\0", t=2.0))
    assert r.marks["filler_audio"] == 1.1 and r.marks["first_audio"] == 2.0 and r.marks["tool_wait"] == 1.0


class PausedLLM(ScriptedLLM):
    """A ScriptedLLM that waits before chosen events: {(response, event index): seconds}, like a model writing a
    long recipe into show_recipe's arguments before the call comes."""

    def __init__(self, responses, pauses):
        super().__init__(responses)
        self.pauses = pauses
        self.n = 0

    async def stream(self, system, messages, tools, tool_choice=None):
        r = self.n
        self.n += 1
        i = 0
        async for ev in super().stream(system, messages, tools, tool_choice):
            await asyncio.sleep(self.pauses.get((r, i), 0))
            i += 1
            yield ev


async def test_a_slow_reply_gets_the_working_cue_once(ctx, monkeypatch):
    """#31: nothing said WORKING_CUE_S after the end of speech (the model still writing the recipe): "One moment."
    once, before the answer; the slow tool round after it gives no second cue."""
    from homespeak.voice.brains import base as brain_base
    from homespeak.voice.brains.chain import FILLER
    monkeypatch.setattr(brain_base, "WORKING_CUE_S", 0.05)
    monkeypatch.setattr(brain_base, "SLOW_TOOL_S", 0.02)
    llm = PausedLLM([[tool("get_weather", {}, "a"), DONE], [text("Here's banana bread."), DONE]], {(0, 0): 0.15})
    tts = FakeTTS()
    events, added = await run_text_turn(ChainBrain("test", "S", llm, None, tts), slow_toolset(0.1), ctx, "bread?")
    assert tts.spoken == [FILLER, "Here's banana bread."]
    waits = [e for e in events if e.kind == "tool_wait"]
    assert len(waits) == 1 and waits[0].data == {"names": [], "working": True}
    kinds = [e.kind for e in events]
    assert kinds.index("tool_wait") < kinds.index("tool_call")       # it came while the model was still writing
    assert FILLER not in " ".join(m.get("text") or "" for m in added)


async def test_night_cue_plays_at_once_without_fetching_speech(ctx, monkeypatch):
    """#31 (Codex review): at night the hub hands the turn its soft cue (Turn.cue_pcm); the filler plays that,
    so it never waits on (or pays for) a TTS request whose audio would be thrown away. b"": nothing plays."""
    from homespeak.voice.brains import base as brain_base
    monkeypatch.setattr(brain_base, "WORKING_CUE_S", 0.05)
    for cue in (b"\5\0" * 640, b""):
        llm = PausedLLM([[text("Here's banana bread."), DONE]], {(0, 0): 0.15})
        tts = FakeTTS()
        events = []

        async def emit(ev):
            events.append(ev)

        ctx.conversation.turn_index += 1
        turn = Turn(id="t", device=ctx.device, tools=slow_toolset(), tool_ctx=ctx, emit=emit, text="bread?",
                    cue_pcm=cue)
        await ChainBrain("test", "S", llm, None, tts).run_turn(turn)
        assert tts.spoken == ["Here's banana bread."]                   # no "One moment." fetched
        audio = [e for e in events if e.kind == "reply_audio"]
        fillers = [e for e in audio if e.data.get("filler")]
        assert [e.audio for e in fillers] == ([cue] if cue else [])
        assert not audio[-1].data and [e.kind for e in events].count("tool_wait") == 1


async def test_no_working_cue_on_a_fast_reply_but_one_before_a_stalled_sentence(ctx, monkeypatch):
    from homespeak.voice.brains import base as brain_base
    monkeypatch.setattr(brain_base, "WORKING_CUE_S", 0.05)
    tts = FakeTTS()
    events, _ = await run_text_turn(ChainBrain("test", "S", ScriptedLLM([[text("Ten thirty."), DONE]]), None, tts),
                                    slow_toolset(), ctx, "time?")
    await asyncio.sleep(0.1)                                         # the watchdog is gone with the exchange
    assert tts.spoken == ["Ten thirty."] and "tool_wait" not in [e.kind for e in events]
    # a few words in time, then a stall (the model writing show_recipe's arguments) before the sentence ends:
    # nothing was speakable, so the cue still comes (Codex review), once, before the sentence
    from homespeak.voice.brains.chain import FILLER
    llm = PausedLLM([[text("Here's"), text(" banana bread."), DONE]], {(0, 1): 0.15})
    tts = FakeTTS()
    ctx.conversation.turn_index += 1
    events, _ = await run_text_turn(ChainBrain("test", "S", llm, None, tts), slow_toolset(), ctx, "bread?")
    assert tts.spoken == [FILLER, "Here's banana bread."] and [e.kind for e in events].count("tool_wait") == 1
    # a whole sentence in time: queued for speech, so no cue however long the rest takes
    llm = PausedLLM([[text("Sure. Here"), text("'s banana bread."), DONE]], {(0, 1): 0.15})
    tts = FakeTTS()
    ctx.conversation.turn_index += 1
    events, _ = await run_text_turn(ChainBrain("test", "S", llm, None, tts), slow_toolset(), ctx, "bread?")
    assert FILLER not in tts.spoken and "tool_wait" not in [e.kind for e in events]


async def test_working_cue_counts_from_the_end_of_speech(ctx, monkeypatch):
    """The deadline is end of speech + WORKING_CUE_S, so STT time already spent counts against it."""
    import time as _time
    from homespeak.voice.brains import base as brain_base
    from homespeak.voice.brains.base import WorkingCue
    monkeypatch.setattr(brain_base, "WORKING_CUE_S", 0.2)
    fired = []

    async def on_cue():
        fired.append(_time.monotonic())

    events = []

    async def emit(ev):
        events.append(ev)

    turn = Turn(id="t", device=ctx.device, tools=None, tool_ctx=ctx, emit=emit, text="x")
    cue = WorkingCue(turn, on_cue)
    t0 = _time.monotonic() - 0.15                                    # speech ended 150 ms ago
    cue.start(t0)
    await asyncio.sleep(0.12)
    assert fired and fired[0] - t0 < 0.3 and turn.waited
    await cue.stop()
    turn2 = Turn(id="t2", device=ctx.device, tools=None, tool_ctx=ctx, emit=emit, text="x", waited=True)
    cue2 = WorkingCue(turn2, on_cue)                                 # the slow-tool cue came first: no second one
    cue2.start(_time.monotonic() - 1)
    await asyncio.sleep(0.02)
    await cue2.stop()
    assert len(fired) == 1


async def test_filler_at_night_is_the_soft_cue_at_night_volume(hub_factory):
    """#31 (D115): at night a filler becomes the soft "working on it" cue at the wake sound's night volume, once
    (the rest of a spoken filler is dropped), and nothing when that is 0; by day it plays as it came."""
    import dataclasses
    from homespeak.voice.sounds.cue import working_pcm
    from homespeak.voice.sounds.wake import WakeSound
    hub = hub_factory([[DONE]])
    sat, _ = await connect(hub)
    dev = dataclasses.replace(hub._dev(sat.name), wake_sound=WakeSound("soft", 5, 2))
    hub._dev = lambda name: dev
    first = TurnEvent("reply_audio", {"filler": True, "filler_start": True}, audio=b"\1\0" * 320)
    rest = TurnEvent("reply_audio", {"filler": True}, audio=b"\1\0" * 320)
    answer = TurnEvent("reply_audio", {}, audio=b"\2\0" * 320)
    hub.night_now = lambda: False
    assert hub._reply_audio(sat.name, first) == first.audio and hub._reply_audio(sat.name, rest) == rest.audio
    hub.night_now = lambda: True
    assert hub._reply_audio(sat.name, first) == working_pcm(2) != b""
    assert hub._reply_audio(sat.name, rest) == b""
    assert hub._reply_audio(sat.name, answer) == answer.audio             # the answer itself is untouched
    dev = dataclasses.replace(dev, wake_sound=WakeSound("soft", 5, 0))
    assert hub._reply_audio(sat.name, first) == b""
    assert 0.3 < len(working_pcm(8)) / 2 / 16000 < 0.6 and working_pcm(0) == b""
    # what the turn log keeps is what played: the cue at night, nothing when it plays as nothing
    hub._dev = lambda name: dataclasses.replace(dev, wake_sound=WakeSound("soft", 5, 2))
    assert hub._played(sat.name, first).audio == working_pcm(2)
    assert hub._played(sat.name, rest) is None and hub._played(sat.name, answer) is answer
    hub._dev = lambda name: dev
    assert hub._played(sat.name, first) is None
    hub.night_now = lambda: False
    assert hub._played(sat.name, first) is first


async def test_slow_tool_cue_yields_to_a_working_cue_given_meanwhile(ctx, monkeypatch):
    """#31 (Codex review): both timers can run out together; the tool round checks turn.waited again, so one cue."""
    from homespeak.voice.brains import base as brain_base
    from homespeak.voice.brains.base import run_tool_calls
    monkeypatch.setattr(brain_base, "SLOW_TOOL_S", 0.05)
    events, cued = [], []

    async def emit(ev):
        events.append(ev)

    async def on_slow():
        cued.append(1)

    turn = Turn(id="t", device=ctx.device, tools=slow_toolset(0.1), tool_ctx=ctx, emit=emit, text="x")

    async def watchdog():                                            # gives the cue while the tool round waits
        await asyncio.sleep(0.02)
        turn.waited = True

    w = asyncio.create_task(watchdog())
    await run_tool_calls(turn, [{"id": "a", "name": "get_weather", "args": {}}], None, on_slow=on_slow)
    await w
    assert not cued and "tool_wait" not in [e.kind for e in events]


async def test_a_working_cue_that_fails_is_collected_not_lost(ctx, monkeypatch, caplog):
    from homespeak.voice.brains import base as brain_base
    from homespeak.voice.brains.base import WorkingCue
    monkeypatch.setattr(brain_base, "WORKING_CUE_S", 0.0)

    async def boom():
        raise ConnectionResetError("link closed")

    async def emit(ev):
        pass

    cue = WorkingCue(Turn(id="t", device=ctx.device, tools=None, tool_ctx=ctx, emit=emit, text="x"), boom)
    cue.start()
    await asyncio.sleep(0.02)
    await cue.stop()                                                   # collected: no raise, no lost exception
    assert "working cue failed" in caplog.text


async def test_a_cue_alone_is_not_an_answer(cfg, services, toolset, monkeypatch):
    """#31 (Codex review): the model was slow and then said nothing: the cue played, and the missed cue follows,
    with no follow-up window, as for any request that got no answer."""
    from homespeak.voice.brains import base as brain_base
    from homespeak.voice.sounds.cue import missed_pcm
    monkeypatch.setattr(brain_base, "WORKING_CUE_S", 0.05)
    llm = PausedLLM([[DONE]], {(0, 0): 0.15})
    brains = {"test": ChainBrain("test", "S", llm, FakeSTT("Flair Russian Noyes."), FakeTTS())}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    sat, link = await _empty_reply_turn(hub)
    assert brains["test"].tts.spoken == ["One moment."]
    assert "reply_end" not in link.types()
    assert (await _turn0_audio(link)) == missed_pcm(5)


async def test_screen_stays_thinking_through_a_filler(cfg, services, toolset, monkeypatch):
    """#31 (Codex review): the cue plays, but the paired screen shows "speaking" only with the answer's own audio."""
    from homespeak.voice.brains import base as brain_base
    monkeypatch.setattr(brain_base, "WORKING_CUE_S", 0.05)
    llm = PausedLLM([[text("Here's banana bread."), DONE]], {(0, 0): 0.2})
    brains = {"test": ChainBrain("test", "S", llm, FakeSTT("how do I make banana bread"), FakeTTS())}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    sat, link = await connect(hub)
    hub.night_now = lambda: False
    seen = []
    real_screen, real_speaker = hub.to_screen, hub._send_speaker

    async def to_screen(device, t, **kw):
        if t == "state":
            seen.append(kw.get("phase"))
        return await real_screen(device, t, **kw)

    async def send_speaker(at, pcm, clock):
        seen.append("audio")
        return await real_speaker(at, pcm, clock)

    hub.to_screen, hub._send_speaker = to_screen, send_speaker
    await hub.satellite_message(sat, {"t": "wake", "word": "hey_jarvis", "score": 0.9})
    await asyncio.sleep(0.06)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert brains["test"].tts.spoken[0] == "One moment."
    first_audio = seen.index("audio")
    assert seen[:first_audio][-1] == "thinking"            # the filler plays with the screen on "thinking"
    assert "speaking" in seen and seen.index("speaking") > first_audio + 1   # after the filler's audio


# ---------------------------------------------------------------- the wake pre-roll (#82, protocol 1.4)
def numbered_frame(i):
    """A frame whose first sample says which one it is, so a test can tell what the STT got."""
    f = bytearray(speech_frame())
    f[0:2] = int(i).to_bytes(2, "little", signed=True)
    return bytes(f)


class RecordingSTT:
    """Reads frames until None-end or `n` frames per call, and answers with the next text."""

    partials = False

    def __init__(self, texts, n=None):
        self.name = "rec-stt"
        self.texts = list(texts)
        self.n = n
        self.got: list[list[bytes]] = []

    async def transcribe(self, audio, on_partial):
        from homespeak.voice.speech.base import Transcript
        got = []
        async for f in audio:
            got.append(f)
            if self.n and len(got) >= self.n:
                break
        self.got.append(got)
        return Transcript(self.texts.pop(0) if self.texts else "")


def preroll_hub(cfg, services, toolset, stt, responses):
    llm = ScriptedLLM(responses)
    brains = {"test": ChainBrain("test", "S", llm, stt, FakeTTS())}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    hub.llm = llm
    return hub


async def test_preroll_reaches_the_stt_without_the_wake_word(cfg, services, toolset):
    from homespeak.voice.devices.hub import PREROLL_MARGIN_FRAMES
    stt = RecordingSTT(["What time is it?"])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Ten."), DONE]])
    sat, link = await connect(hub)
    # the wake with 1 s of pre-roll (50 frames), its frames as turn 0, then live turn-0 frames before turn_start
    await hub.satellite_message(sat, {"t": "wake", "score": 0.9, "pre_ms": 1000})
    for i in range(50):
        hub.satellite_audio(sat, 0, numbered_frame(i))
    for i in range(50, 55):
        hub.satellite_audio(sat, 0, numbered_frame(i))
    assert sat.turn is None and len(sat.pending) == 55
    await asyncio.sleep(0.06)                       # the window closes: the turn opens with the pending audio
    at = sat.turn
    assert at is not None and at.preroll and sat.pending is None
    assert len(at.wake_pcm) == (50 - PREROLL_MARGIN_FRAMES) * 640
    hub.satellite_audio(sat, 0, numbered_frame(55))           # still before the device saw turn_start
    hub.satellite_audio(sat, at.number, numbered_frame(56))   # now numbered
    hub.satellite_audio(sat, 0, numbered_frame(99))           # a stray turn-0 frame after that is dropped
    at.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    firsts = [int.from_bytes(f[0:2], "little", signed=True) for f in stt.got[0]]
    assert firsts == list(range(50 - PREROLL_MARGIN_FRAMES, 57))
    assert hub.llm.requests[0]["messages"][-1]["text"].endswith("What time is it?")


async def test_preroll_of_a_device_that_lost_is_dropped(hub_factory):
    hub = hub_factory([])
    left, ll = await connect(hub, "voice-left")
    right, rl = await connect(hub, "voice-right")
    await hub.satellite_message(left, {"t": "wake", "score": 0.6, "pre_ms": 500})
    await hub.satellite_message(right, {"t": "wake", "score": 0.9, "pre_ms": 500})
    for i in range(10):
        hub.satellite_audio(left, 0, numbered_frame(i))
    await asyncio.sleep(0.06)
    assert left.turn is None and left.pending is None and "turn_reject" in ll.types()
    hub.satellite_audio(left, 0, numbered_frame(1))           # it keeps sending until it hears: dropped
    assert left.pending is None
    await hub.cancel_turn(right)


async def test_low_score_wake_with_preroll_is_rejected_so_the_audio_stops(hub_factory):
    hub = hub_factory([])
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "wake", "score": 0.2, "pre_ms": 1500})
    assert link.text[-1] == {"t": "turn_reject", "reason": "low_score"} and sat.pending is None
    await hub.satellite_message(sat, {"t": "wake", "score": 0.2})           # a device without pre-roll: as before
    assert [m.get("reason") for m in link.text].count("low_score") == 1


async def test_wake_word_only_listens_again(cfg, services, toolset):
    """ "Hey Jarvis." and a pause: the STT commits the wake word alone; the brain listens on for the request."""
    stt = RecordingSTT(["Hey, Jarvis.", "What time is it?"], n=5)
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Ten."), DONE]])
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "hello", "fw": "t", "caps": {"wake_words": ["hey_jarvis"]}, "mute": False})
    await hub.start_turn(sat, tap=True)
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(stt.got) == 2 and len(stt.got[1]) == 5        # the second listen read on from the same audio
    assert hub.llm.requests[0]["messages"][-1]["text"].endswith("What time is it?")


async def test_wake_word_only_with_the_audio_over_does_not_listen_again(cfg, services, toolset, monkeypatch):
    """agy on #206: when the STT read the turn's audio to its end (a cut-off "Hey Jarvis-" waits for more words
    that never come), there is nothing left to hear: no second STT session on no audio."""
    import homespeak.voice.devices.hub as hub_mod
    monkeypatch.setattr(hub_mod, "QUIET_END_S", 0.2)
    stt = RecordingSTT(["Hey, Jarvis-", "never asked"])     # n=None: reads until the audio ends
    hub = preroll_hub(cfg, services, toolset, stt, [])
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "hello", "fw": "t", "caps": {"wake_words": ["hey_jarvis"]}, "mute": False})
    await hub.start_turn(sat, tap=True)
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.wait_for(hub.turn_done.wait(), 5)
    assert len(stt.got) == 1 and hub.llm.requests == []


class TimedSTT(RecordingSTT):
    """RecordingSTT reading `reads[i]` frames for answer i (0: to the end) and timing the speech's end at the last
    frame it read, as an STT's VAD does. The test's frames are all queued before it reads, so it reads them in one
    burst, as Scribe does with the frames queued while it connects."""

    word_timings = True

    def __init__(self, texts, reads, words_end=(), scores=()):
        super().__init__(texts)
        self.reads = list(reads)
        self.words_end = list(words_end)     # the STT's word timings per answer (None: it gives none)
        self.scores = list(scores)           # each answer's words and their logprobs: [(text, logprob)]
        self.asked: list[bool] = []          # whether each listen asked for word timings

    async def transcribe(self, audio, on_partial, timings=False):
        from homespeak.voice.speech.base import Transcript, Word
        self.asked.append(timings)
        self.n = self.reads.pop(0) if self.reads else None
        tr = await super().transcribe(audio, on_partial)
        return Transcript(tr.text, end_of_speech=time.monotonic(),
                          words_end_s=self.words_end.pop(0) if self.words_end else None,
                          words=[Word(t, lp) for t, lp in (self.scores.pop(0) if self.scores else [])])


async def wake_turn(hub, sat, frames=100, **wake):
    """A wake with 1 s of pre-roll and then live turn-0 frames: the turn opens on them, then the audio ends."""
    await hub.satellite_message(sat, {"t": "hello", "fw": "t", "caps": {"wake_words": ["hey_jarvis"]}, "mute": False})
    await hub.satellite_message(sat, {"t": "wake", "score": 0.9, "pre_ms": 1000, **wake})
    for i in range(frames):
        hub.satellite_audio(sat, 0, numbered_frame(i))
    await asyncio.sleep(0.06)
    at = sat.turn
    assert at is not None and at.preroll
    at.queue.put_nowait(None)
    return at


async def test_wake_tail_heard_as_a_word_listens_again(cfg, services, toolset):
    """Dec 26 2026, Piper's "Hey Jarvis" then a pause: Scribe committed its end as "Yes." 137 ms in and "pause" was
    never heard. A first commit inside the wake word's own time is the wake word: the brain listens on."""
    stt = TimedSTT(["Yes.", "Pause."], [20, 0])                 # "Yes." ended 400 ms into the audio
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Paused."), DONE]])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(stt.got) == 2 and len(stt.got[1]) > 0
    assert hub.llm.requests[0]["messages"][-1]["text"].endswith("Pause.")


async def test_wake_tail_with_nothing_after_it_keeps_what_was_heard(cfg, services, toolset):
    """A short request said straight after the wake word ("Hey Jarvis, yes") is inside that time too: when the
    second listen hears nothing, the first words are the request."""
    stt = TimedSTT(["Yes.", ""], [20, 0])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Okay."), DONE]])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(stt.got) == 2
    assert hub.llm.requests[0]["messages"][-1]["text"].endswith("Yes.")


async def test_wake_tail_then_only_the_wake_word_is_not_the_request(cfg, services, toolset):
    """agy on #209: the second listen heard the wake word again ("Hey, Jarvis."): that was speech, so the misheard
    tail is not sent as the request."""
    stt = TimedSTT(["Yes.", "Hey, Jarvis."], [20, 0])
    hub = preroll_hub(cfg, services, toolset, stt, [])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(stt.got) == 2 and hub.llm.requests == []


async def test_listening_again_gets_its_own_no_words_time(cfg, services, toolset, monkeypatch):
    """agy on #209: the second listen's caps count from when it starts. Before, the wake word's partial was cleared
    but the no-words cap still counted from the first listen, so a late commit left the request no audio."""
    import homespeak.voice.devices.hub as hub_mod
    monkeypatch.setattr(hub_mod, "NO_WORDS_S", 0.3)

    class SlowTail(TimedSTT):
        partials = True

        async def transcribe(self, audio, on_partial, timings=False):
            if not self.got:
                await on_partial("Yes")
                tr = await super().transcribe(audio, on_partial, timings)
                await asyncio.sleep(0.4)                    # the commit comes after the first no-words time
                return tr
            from homespeak.voice.speech.base import Transcript
            got = []
            async for f in audio:                           # the words come with the request's audio
                got.append(f)
                if len(got) == 3:
                    await on_partial("Pause")
            self.got.append(got)
            return Transcript(self.texts.pop(0))

    stt = SlowTail(["Yes.", "Pause."], [3, 0])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Paused."), DONE]])
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "hello", "fw": "t", "caps": {"wake_words": ["hey_jarvis"]}, "mute": False})
    await hub.satellite_message(sat, {"t": "wake", "score": 0.9, "pre_ms": 400})
    for i in range(20):
        hub.satellite_audio(sat, 0, numbered_frame(i))
    await asyncio.sleep(0.6)                                # the first listen committed "Yes." late
    await feed(hub, sat, [speech_frame()] * 5, gap=0.01)    # the request
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(stt.got) == 2 and len(stt.got[1]) >= 5
    assert hub.llm.requests[0]["messages"][-1]["text"].endswith("Pause.")


async def test_the_word_timings_decide_over_a_noisy_vad(cfg, services, toolset):
    """Dec 26 2026 on sha-105bad3: the energy VAD called the room speech until Scribe committed "This.", so the end
    of speech fell past WAKE_TAIL_S and the second listen never ran. Scribe's word timings put "This." inside the
    wake word's time: it listens again."""
    stt = TimedSTT(["This.", "Play some jazz."], [40, 0], [0.22, 1.9])     # read 0.8 s, words ended at 0.22 s
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Playing."), DONE]])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(stt.got) == 2 and stt.asked == [True, False]          # the first listen needs where its words ended
    assert hub.llm.requests[0]["messages"][-1]["text"].endswith("Play some jazz.")


async def test_word_timings_past_the_wake_time_are_the_request(cfg, services, toolset):
    """A request said straight after the wake word, read before the VAD's end of speech moved on: its words end
    after WAKE_TAIL_S, so it is the request."""
    stt = TimedSTT(["Pause.", "never asked"], [5], [0.7])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Paused."), DONE]])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(stt.got) == 1
    assert hub.llm.requests[0]["messages"][-1]["text"].endswith("Pause.")


async def test_a_request_read_in_a_burst_is_not_the_wake_tail(cfg, services, toolset):
    """agy on #209: the frames queued while the STT connected are read at once, so the wall clock would put a
    request said with no pause inside the wake's time. Where the speech ended in the audio decides."""
    from homespeak.voice.brains.chain import WAKE_TAIL_S
    n = int(WAKE_TAIL_S / 0.02) + 10                            # read in one burst, ending past WAKE_TAIL_S
    stt = TimedSTT(["Pause.", "never asked"], [n])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Paused."), DONE]])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(stt.got) == 1
    assert hub.llm.requests[0]["messages"][-1]["text"].endswith("Pause.")


async def test_dec_27_20_42_a_misheard_request_tells_the_model_it_may_be_misheard(cfg, services, toolset):
    """Item 264, Satellite1 Dec 27 2026 20:42:24 UTC, the ocean sound playing: partials "Brown", "Top"; the first
    listen committed "Top." (the start of "stop", its "s" lost) ending 0.22 s in, inside the wake word's time, and
    the second heard "Tap for sound." The model got just that, said nothing, and the missed cue played. Now it is
    told the words were unsure, which ones, and what was heard before them. And the second listen starts 0.25 s
    after the first words' end, not where the first STT stopped reading: that STT had read 0.8 s (its burst) and
    the "s" of "stop" was in what it read past its commit."""
    stt = TimedSTT(["Top.", "Tap for sound."], [40, 0], [0.22, 1.4],
                   [[("Top.", -1.6)], [("Tap", -2.3), ("for", -0.9), ("sound.", -0.4)]])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Stop the sound?"), DONE]])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(stt.got) == 2
    msg = hub.llm.requests[0]["messages"][-1]["text"]
    assert msg.endswith('[Speech recognition was unsure of this message, so it may be misheard; least sure of: '
                        '"Tap"; just before it, it heard "Top.", taken as the end of the wake word.]\nTap for sound.')
    rec = hub.turnlog.recent(1)[0]
    assert rec.heard == "Tap for sound." and rec.reply == "Stop the sound?"
    assert rec.hearing == [{"words": [["Tap", -2.3], ["for", -0.9], ["sound.", -0.4]], "mean": -1.2,
                            "unsure": ["Tap"], "weak": True, "dropped": "Top."}]
    assert not rec.wake.get("missed_cue")                       # a short question, not the missed cue
    assert_second_listen_from(stt, 0.22)


def first_sample(f):
    return int.from_bytes(f[0:2], "little", signed=True)


def assert_second_listen_from(stt, words_end_s, after=None):
    """The second listen began at the frame holding words_end_s + REWIND_S (or `after`) of the STT's audio (which
    starts at wake_turn's frame 35: its 1 s pre-roll less the margin), heard again what the first read past it, and
    went on with the rest of the audio."""
    from homespeak.voice.brains.chain import REWIND_S
    from homespeak.voice.devices.hub import PREROLL_MARGIN_FRAMES
    start = 50 - PREROLL_MARGIN_FRAMES
    first = [first_sample(f) for f in stt.got[0]]
    again = [first_sample(f) for f in stt.got[1]]
    assert first == list(range(start, start + len(first)))
    at = start + int((words_end_s + (REWIND_S if after is None else after)) / 0.02 + 1e-9)
    assert at < first[-1] and again == list(range(at, 100))   # 0.22 s + 0.25 s: frame 23 of the STT's audio


async def test_dec_27_20_46_a_sure_request_after_the_wake_tail_is_sent_as_it_was(cfg, services, toolset):
    """Item 264, 20:46:17 UTC: the same "Top." inside the wake word's time, then "Stop the sound." heard surely:
    the model gets the request alone, as before (the first words dropped, no note)."""
    stt = TimedSTT(["Top.", "Stop the sound."], [40, 0], [0.22, 1.5],
                   [[("Top.", -1.6)], [("Stop", -0.05), ("the", -0.02), ("sound.", -0.1)]])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Stopped."), DONE]])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    msg = hub.llm.requests[0]["messages"][-1]["text"]
    assert msg.endswith("Stop the sound.") and "Speech recognition" not in msg and "Top" not in msg
    assert hub.turnlog.recent(1)[0].hearing[0]["weak"] is False
    assert_second_listen_from(stt, 0.22)


async def test_without_word_timings_the_second_listen_goes_on_where_the_first_stopped(cfg, services, toolset):
    """No timings for the first words (none came within STAMPS_WAIT_S): nothing says where they ended, so nothing
    is heard again."""
    stt = TimedSTT(["Hey, Jarvis.", "Stop the sound."], [40, 0])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Stopped."), DONE]])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert [first_sample(f) for f in stt.got[1]] == list(range(75, 100))


async def test_a_kept_command_word_is_not_heard_twice(cfg, services, toolset):
    """#213's "Stop." straight after the wake word, then "the sound": the second listen starts after "Stop."
    ended, so the joined request has it once."""
    stt = TimedSTT(["Stop.", "The sound."], [40, 0], [0.3, 1.2],
                   [[("Stop.", -0.1)], [("The", -0.1), ("sound.", -0.2)]])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Stopped."), DONE]])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert hub.llm.requests[0]["messages"][-1]["text"].endswith("Stop. The sound.")
    assert_second_listen_from(stt, 0.3)


async def test_a_second_listen_runs_on_the_kept_audio_when_the_audio_has_ended(cfg, services, toolset):
    """agy on #216: the first STT read the turn's audio to its end (a slow commit) and then gave the wake word's
    tail: what it read past it is kept, so the second listen still hears the request."""
    stt = TimedSTT(["Top.", "Stop the sound."], [0, 0], [0.22, 1.4])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Stopped."), DONE]])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(stt.got[0]) == 65                                 # all of the STT's audio, to its end
    assert_second_listen_from(stt, 0.22)
    assert hub.llm.requests[0]["messages"][-1]["text"].endswith("Stop the sound.")


async def test_the_second_listen_stays_inside_a_shorter_commit_silence(cfg, services, toolset):
    """An STT that commits after less silence than 0.5 s: the second listen starts half that after the words."""
    stt = TimedSTT(["Top.", "Stop the sound."], [40, 0], [0.22, 1.4])
    stt.silence_s = 0.2
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Stopped."), DONE]])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert_second_listen_from(stt, 0.22, after=0.1)


async def test_resumable_loses_no_frame_when_a_reader_is_cancelled_waiting_for_one():
    """The first STT's sender is cancelled while it waits for the next frame: that frame comes to the next reader,
    after the kept ones it asked for again, once, in order."""
    from homespeak.voice.brains.chain import _Resumable
    more = asyncio.Event()

    async def source():
        for i in range(3):
            yield numbered_frame(i)
        await more.wait()
        for i in range(3, 5):
            yield numbered_frame(i)

    audio = _Resumable(source())
    got = []

    async def read():
        async for f in audio.frames():
            got.append(first_sample(f))

    task = asyncio.create_task(read())
    await asyncio.sleep(0.02)
    assert got == [0, 1, 2]
    task.cancel()                                               # waiting for frame 3
    await asyncio.gather(task, return_exceptions=True)
    more.set()
    again = [first_sample(f) async for f in audio.frames(from_s=0.02)]
    assert again == [1, 2, 3, 4] and audio.ended


async def test_resumable_starts_again_from_a_point_already_read():
    from homespeak.voice.brains.chain import _Resumable

    async def source():
        for i in range(10):
            yield numbered_frame(i)

    audio = _Resumable(source())
    got = []
    async for f in audio.frames():
        got.append(first_sample(f))
        if len(got) == 6:
            break
    assert got == list(range(6)) and audio.read_s == 6 * 0.02
    # from 0.05 s: the frame holding it (frame 2) and on, then the source's frames after the kept ones
    again = []
    async for f in audio.frames(from_s=0.05):
        again.append(first_sample(f))
        if len(again) == 3:
            break
    assert again == [2, 3, 4]
    # a plain frames() goes on from there, the kept frame 5 first
    nxt = []
    async for f in audio.frames():
        nxt.append(first_sample(f))
        break
    assert nxt == [5]
    # a point past what was read never skips ahead
    rest = [first_sample(f) async for f in audio.frames(from_s=5.0)]
    assert rest == [6, 7, 8, 9] and audio.ended
    assert audio.heard_by(time.monotonic()) == 10 * 0.02      # frames given again don't count twice
    # once the audio has ended, a frames() from a point gives the kept frames from there, then ends
    assert [first_sample(f) async for f in audio.frames(from_s=0.16)] == [8, 9]
    assert [first_sample(f) async for f in audio.frames()] == []


async def test_a_command_said_straight_after_the_wake_word_is_kept(cfg, services, toolset):
    """Item 264: "Stop." heard surely inside the wake word's time is the request's start, not the wake word's end
    (which came back as "Yes.", "This.", "Brown.", "Top."): the second listen's words are joined on."""
    stt = TimedSTT(["Stop.", "The sound."], [40, 0], [0.22, 1.2],
                   [[("Stop.", -0.1)], [("The", -0.1), ("sound.", -0.2)]])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Stopped."), DONE]])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(stt.got) == 2
    assert hub.llm.requests[0]["messages"][-1]["text"].endswith("\n\nStop. The sound.")
    rec = hub.turnlog.recent(1)[0]
    assert rec.heard == "Stop. The sound." and rec.hearing[0]["words"] == [["Stop.", -0.1], ["The", -0.1],
                                                                             ["sound.", -0.2]]


async def test_a_kept_command_word_and_only_noise_after_it_is_a_bare_stop(cfg, services, toolset):
    """agy on #213: "Stop." kept, then the second listen hears only "(noise)": the request is "Stop.", which the
    hub ends itself (stopping the sound), not "Stop. (noise)" sent to the model."""
    stt = TimedSTT(["Stop.", "(noise)"], [40, 0], [0.22, None], [[("Stop.", -0.1)], []])
    hub = preroll_hub(cfg, services, toolset, stt, [])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert hub.turnlog.recent(1)[0].heard == "Stop." and hub.llm.requests == []


async def test_a_command_word_without_scores_stays_the_wake_tail(cfg, services, toolset):
    """agy on #213: with no logprobs (the timings never came) nothing says "Stop." was heard surely."""
    stt = TimedSTT(["Stop.", "Play some jazz."], [40, 0], [0.22, 1.9])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Playing."), DONE]])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    msg = hub.llm.requests[0]["messages"][-1]["text"]
    assert msg.endswith("\n\nPlay some jazz.") and "Stop" not in msg


async def test_a_command_after_the_wake_word_in_one_commit_is_scored_on_its_own(cfg, services, toolset):
    """"Hey Jarvis, stop." in one commit inside the wake's time: the wake word's words, unsure, are not the
    command's; "stop." heard surely is kept."""
    stt = TimedSTT(["Hey Jarvis, stop.", "The sound."], [40, 0], [0.22, 1.2],
                   [[("Hey", -2.5), ("Jarvis,", -2.0), ("stop.", -0.1)], [("The", -0.1), ("sound.", -0.2)]])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Stopped."), DONE]])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    msg = hub.llm.requests[0]["messages"][-1]["text"]
    assert msg.endswith("\n\nStop. The sound.") and "Speech recognition" not in msg


async def test_an_open_mic_gets_no_hearing_note(cfg, services, toolset):
    """agy on #213: in a follow-up window (or an alert's open mic) room noise heard as a word, unsure, is not
    answered with "Sorry, what was that?", which would open another window: the scores are kept, no note."""
    from homespeak.voice.brains.base import Turn
    from homespeak.voice.speech.base import Transcript, Word

    class OneSTT:
        name = "one"

        async def transcribe(self, audio, on_partial, timings=False):
            async for _ in audio:
                pass
            return Transcript("Tap.", words=[Word("Tap.", -2.2)])

    async def frames():
        yield speech_frame()

    llm = ScriptedLLM([[DONE], [DONE]])
    brain = ChainBrain("t", "S", llm, OneSTT(), None)
    events = []

    async def emit(ev):
        events.append(ev)
    for woken in (False, True):
        turn = Turn(id="t", device=SimpleNamespace(name="d"), tools=toolset, tool_ctx=SimpleNamespace(
            conversation=SimpleNamespace(user_text="")), emit=emit, audio_in=frames(), speak=False, woken=woken)
        await brain.run_turn(turn)
    texts = [r["messages"][-1]["text"] for r in llm.requests]
    assert texts[0] == "Tap." and texts[1].startswith("[Speech recognition was unsure")
    assert [e.data["weak"] for e in events if e.kind == "heard_scores"] == [True, True]


async def test_an_unsure_command_word_in_the_wake_time_is_still_the_wake_tail(cfg, services, toolset):
    """A "Stop." Scribe was unsure of may be the wake word's end misheard: dropped, as before."""
    stt = TimedSTT(["Stop.", "Play some jazz."], [40, 0], [0.22, 1.9],
                   [[("Stop.", -1.8)], [("Play", -0.1), ("some", -0.1), ("jazz.", -0.2)]])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Playing."), DONE]])
    sat, link = await connect(hub)
    await wake_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    msg = hub.llm.requests[0]["messages"][-1]["text"]
    assert msg.endswith("\n\nPlay some jazz.") and "Stop" not in msg
    assert hub.turnlog.recent(1)[0].hearing[0]["dropped"] == "Stop."


async def test_push_to_talk_has_no_wake_tail(cfg, services, toolset):
    """agy on #209: a push-to-talk (pre_ms 0, no wake word in the audio) saying "Yes." quickly means yes."""
    stt = TimedSTT(["Yes.", "never asked"], [5])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Okay."), DONE]])
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "hello", "fw": "t", "caps": {"wake_words": ["hey_jarvis"]}, "mute": False})
    await hub.satellite_message(sat, {"t": "wake", "word": "push_to_talk", "score": 1.0, "pre_ms": 0})
    for i in range(20):
        hub.satellite_audio(sat, 0, numbered_frame(i))
    await asyncio.sleep(0.06)
    assert sat.turn is not None
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(stt.got) == 1
    assert hub.llm.requests[0]["messages"][-1]["text"].endswith("Yes.")


async def test_a_quick_commit_without_a_preroll_is_the_request(cfg, services, toolset):
    """A tap has no wake word in its audio (and a follow-up starts after the reply): a quick "Yes." is an answer."""
    stt = TimedSTT(["Yes.", "never asked"], [5])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Okay."), DONE]])
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "hello", "fw": "t", "caps": {"wake_words": ["hey_jarvis"]}, "mute": False})
    await hub.start_turn(sat, tap=True)
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(stt.got) == 1 and stt.asked == [False]
    assert hub.llm.requests[0]["messages"][-1]["text"].endswith("Yes.")


async def test_held_wake_audio_never_reaches_a_later_turn(hub_factory):
    """A wake's held audio is dropped when the device mutes, and a new wake never starts with an old wake's audio
    (security review of #82)."""
    hub = hub_factory([])
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "wake", "score": 0.9, "pre_ms": 200})
    hub.satellite_audio(sat, 0, numbered_frame(1))
    await hub.satellite_message(sat, {"t": "mute", "state": True})
    assert sat.pending is None
    await hub.satellite_message(sat, {"t": "mute", "state": False})
    await asyncio.sleep(0.06)                        # the old window closes: no turn (the wake went with the mute)
    assert sat.turn is None
    sat.pending = [numbered_frame(7)]                # whatever was left over
    await hub.satellite_message(sat, {"t": "wake", "score": 0.9, "pre_ms": 200})
    assert sat.pending == []                         # a fresh wake starts fresh
    await asyncio.sleep(0.06)
    assert sat.turn is not None and sat.pending is None
    await hub.cancel_turn(sat)
    sat.pending = [numbered_frame(8)]
    at = await hub.start_turn(sat, tap=True)         # a tap's turn never takes held wake audio
    assert at.wake_pcm == b"" and sat.pending is None
    await hub.cancel_turn(sat)


async def test_preroll_still_uploading_when_the_turn_opens_is_split_the_same_way(cfg, services, toolset):
    """Review on #102: on a slow link only part of the pre-roll is in when arbitration ends. The rest, as it comes,
    still goes to the wake word's audio, not the STT."""
    from homespeak.voice.devices.hub import PREROLL_MARGIN_FRAMES
    stt = RecordingSTT(["What time is it?"])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Ten."), DONE]])
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "wake", "score": 0.9, "pre_ms": 1000})
    for i in range(20):
        hub.satellite_audio(sat, 0, numbered_frame(i))
    await asyncio.sleep(0.06)
    at = sat.turn
    assert at is not None and len(at.wake_pcm) == 20 * 640
    for i in range(20, 55):
        hub.satellite_audio(sat, 0, numbered_frame(i))
    assert len(at.wake_pcm) == (50 - PREROLL_MARGIN_FRAMES) * 640
    at.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert [int.from_bytes(f[0:2], "little", signed=True) for f in stt.got[0]] == \
        list(range(50 - PREROLL_MARGIN_FRAMES, 55))


async def test_second_wake_in_the_window_keeps_the_first_wakes_audio(cfg, services, toolset):
    """Review on #100: a device sends no second pre-roll for a second wake; the first wake's audio still opens
    the turn."""
    from homespeak.voice.devices.hub import PREROLL_MARGIN_FRAMES
    stt = RecordingSTT(["What time is it?"])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Ten."), DONE]])
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "wake", "score": 0.9, "pre_ms": 1000})
    for i in range(50):
        hub.satellite_audio(sat, 0, numbered_frame(i))
    await hub.satellite_message(sat, {"t": "wake", "score": 0.9})       # the second one: no pre_ms
    hub.satellite_audio(sat, 0, numbered_frame(50))
    await asyncio.sleep(0.06)
    at = sat.turn
    assert at.preroll and len(at.wake_pcm) == (50 - PREROLL_MARGIN_FRAMES) * 640
    at.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert [int.from_bytes(f[0:2], "little", signed=True) for f in stt.got[0]] == \
        list(range(50 - PREROLL_MARGIN_FRAMES, 51))


async def test_held_audio_stays_first_while_turn_start_waits_on_the_link(cfg, services, toolset):
    """Review on #100: the held audio goes into the turn before turn_start is sent, so frames that arrive while
    that send waits on a slow link come after it."""
    from homespeak.voice.devices.hub import PREROLL_MARGIN_FRAMES
    stt = RecordingSTT(["What time is it?"])
    hub = preroll_hub(cfg, services, toolset, stt, [[text("Ten."), DONE]])
    sat, link = await connect(hub)
    gate = asyncio.Event()
    real = link.send_str

    async def slow(s):
        if '"turn_start"' in s:
            await gate.wait()
        await real(s)
    link.send_str = slow
    await hub.satellite_message(sat, {"t": "wake", "score": 0.9, "pre_ms": 400})
    for i in range(20):
        hub.satellite_audio(sat, 0, numbered_frame(i))
    await asyncio.sleep(0.06)                     # the window closed; turn_start is stuck on the link
    hub.satellite_audio(sat, 0, numbered_frame(20))
    gate.set()
    await asyncio.sleep(0.01)
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert [int.from_bytes(f[0:2], "little", signed=True) for f in stt.got[0]] == \
        list(range(max(0, 20 - PREROLL_MARGIN_FRAMES), 21))


# ---------------------------------------------------------------- the wake check (#81)
class FakeWakeCheck:
    def __init__(self, passed, score=None):
        self.passed = passed
        self.score = score
        self.calls = []
        self.pcm = []

    def check(self, pcm, word):
        self.calls.append((len(pcm), word))
        self.pcm.append(pcm)
        v = {"engine": "fake", "passed": self.passed, "ms": 1.0}
        return v if self.score is None else {**v, "score": self.score, "threshold": 0.05}


# what the check hears: the 50-frame pre-roll of a 1000 ms wake and the half second after it (#186)
CHECKED = (50 + VERIFY_AFTER_FRAMES) * 640


def first_samples(pcm):
    return [int.from_bytes(pcm[i:i + 2], "little", signed=True) for i in range(0, len(pcm), 640)]


async def _preroll_turn(hub, sat, stt_frames=VERIFY_AFTER_FRAMES, pre_ms=1000):
    await hub.satellite_message(sat, {"t": "wake", "word": "hey_jarvis", "score": 0.9, "pre_ms": pre_ms})
    for i in range(pre_ms // 20):
        hub.satellite_audio(sat, 0, numbered_frame(i))
    await asyncio.sleep(0.06)
    await feed(hub, sat, [speech_frame()] * stt_frames)
    await asyncio.sleep(0.02)
    if sat.turn is None:
        return          # an enforced wake check already turned it down
    sat.turn.queue.put_nowait(None)


@pytest.mark.parametrize("mode", ["log", "enforce"])
async def test_wake_check_passes(cfg, services, toolset, tmp_path, mode):
    cfg.turns.wake_verify = mode
    services.wake_check = FakeWakeCheck(True)
    llm = ScriptedLLM([[text("Ten."), DONE]])
    brains = {"test": ChainBrain("test", "S", llm, FakeSTT("what time is it"), FakeTTS())}
    log_ = TurnLog(tmp_path / "t.sqlite", tmp_path / "audio")
    hub = Hub(cfg, services, toolset, lambda n: brains[n], log_)
    sat, link = await connect(hub)
    await _preroll_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert services.wake_check.calls == [(CHECKED, "hey_jarvis")]    # the pre-roll, wake word included, and after
    assert len(llm.requests) == 1
    rec = log_.recent(5)[0]
    assert rec.wake["verify"] == {"engine": "fake", "passed": True, "ms": 1.0, "mode": mode}


async def test_wake_check_rejects_in_log_mode_only_logs(cfg, services, toolset, tmp_path):
    cfg.turns.wake_verify = "log"
    services.wake_check = FakeWakeCheck(False)
    llm = ScriptedLLM([[text("Ten."), DONE]])
    brains = {"test": ChainBrain("test", "S", llm, FakeSTT("what time is it"), FakeTTS())}
    log_ = TurnLog(tmp_path / "t.sqlite", tmp_path / "audio")
    hub = Hub(cfg, services, toolset, lambda n: brains[n], log_)
    sat, link = await connect(hub)
    await _preroll_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(llm.requests) == 1                                    # answered as before
    assert log_.recent(5)[0].wake["verify"]["passed"] is False


async def test_wake_check_enforce_ends_a_false_wake_quietly_with_scores_only(cfg, services, toolset, tmp_path):
    """The owner, Dec 20: a rejected wake keeps no audio, only scores. LED back to idle (turn_end false_wake), no
    reply, nothing heard shown or kept."""
    cfg.turns.wake_verify = "enforce"
    services.wake_check = FakeWakeCheck(False)
    llm = ScriptedLLM([[text("Ten."), DONE]])
    brains = {"test": ChainBrain("test", "S", llm, FakeSTT("give everyone another minute"), FakeTTS())}
    log_ = TurnLog(tmp_path / "t.sqlite", tmp_path / "audio")
    hub = Hub(cfg, services, toolset, lambda n: brains[n], log_)
    scr = FakeLink()
    await hub.screen_connected("nightstand-left", scr)
    sat, link = await connect(hub)
    await _preroll_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert llm.requests == []
    assert {"t": "turn_end", "turn": 1, "reason": "false_wake"} in link.text
    assert not any(m["t"] == "heard" for m in scr.text)             # not even a partial transcript
    rec = log_.recent(5)[0]
    assert rec.heard == "" and rec.partials == [] and rec.reply == ""
    assert rec.audio_in == "" and rec.audio_out == ""
    assert rec.wake["verify"] == {"engine": "fake", "passed": False, "ms": 1.0, "mode": "enforce"}
    assert not list((tmp_path / "audio").glob("*.wav"))


async def test_wake_check_enforce_never_blocks_a_wake_on_a_short_preroll(cfg, services, toolset, tmp_path):
    """D152: a device that sent only 400 ms before its wake can't have sent the whole word, so a miss there is no
    verdict (short_preroll) and the request is answered, enforce or not. The score stays in the turn log."""
    cfg.turns.wake_verify = "enforce"
    services.wake_check = FakeWakeCheck(False, score=0.01)
    llm = ScriptedLLM([[text("Ten."), DONE]])
    brains = {"test": ChainBrain("test", "S", llm, FakeSTT("what time is it"), FakeTTS())}
    log_ = TurnLog(tmp_path / "t.sqlite", tmp_path / "audio")
    hub = Hub(cfg, services, toolset, lambda n: brains[n], log_)
    sat, link = await connect(hub)
    await _preroll_turn(hub, sat, pre_ms=400)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert services.wake_check.calls == [((20 + VERIFY_AFTER_FRAMES) * 640, "hey_jarvis")]
    assert len(llm.requests) == 1
    assert not any(m.get("reason") == "false_wake" for m in link.text)
    rec = log_.recent(5)[0]
    assert rec.status != "false_wake"
    assert rec.wake["verify"] == {"engine": "fake", "passed": None, "ms": 1.0, "score": 0.01, "threshold": 0.05,
                                  "reason": "short_preroll", "pre_ms": 400, "mode": "enforce"}


async def test_wake_check_enforce_rejects_before_the_brain_hears_anything(cfg, services, toolset, tmp_path):
    """A realtime brain answers from the audio itself, before any heard_final: the verdict has to come first."""
    cfg.turns.wake_verify = "enforce"
    services.wake_check = FakeWakeCheck(False)
    started = []

    class Realtime:
        models: dict = {}

        async def run_turn(self, turn):
            started.append(turn.id)
            await turn.emit(TurnEvent("reply_audio", {}, audio=b"\0" * 640))
            return []

    hub = Hub(cfg, services, toolset, lambda n: Realtime(), TurnLog(tmp_path / "t.sqlite", tmp_path / "audio"))
    sat, link = await connect(hub)
    await _preroll_turn(hub, sat)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert started == [] and link.audio == [] and "speaking" not in link.types()
    assert {"t": "turn_end", "turn": 1, "reason": "false_wake"} in link.text


@pytest.mark.parametrize("mode,reason", [("log", "timeout"), ("enforce", "false_wake")])
async def test_wake_check_recorded_when_nobody_speaks(cfg, services, toolset, tmp_path, mode, reason, monkeypatch):
    """A false wake on noise usually has no speech after it: its verdict still gets a turn log row (scores only).
    The check runs on a worker thread: a loaded CI runner can take longer than the real 1 s wait to start one, and the
    verdict then comes back late (passed None), so the wait here is long and the check starts at once (the whole
    window is sent). The mic-stopped fallback has its own test below."""
    from homespeak.voice.devices import hub as hub_mod
    monkeypatch.setattr(hub_mod, "VERIFY_WAIT_S", 30.0)
    cfg.turns.wake_verify = mode
    services.wake_check = FakeWakeCheck(False)
    llm = ScriptedLLM([])
    brains = {"test": ChainBrain("test", "S", llm, FakeSTT("x"), FakeTTS())}
    log_ = TurnLog(tmp_path / "t.sqlite", tmp_path / "audio")
    hub = Hub(cfg, services, toolset, lambda n: brains[n], log_)
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "wake", "word": "hey_jarvis", "score": 0.9, "pre_ms": 1000})
    for _ in range(50 + VERIFY_AFTER_FRAMES):
        hub.satellite_audio(sat, 0, SILENCE)                # a noise that sounded like the wake word, then quiet
    await asyncio.wait_for(hub.turn_done.wait(), 60)
    assert {"t": "turn_end", "turn": 1, "reason": reason} in link.text
    rec = log_.recent(5)[0]
    assert rec.wake["verify"]["passed"] is False and rec.wake["verify"]["mode"] == mode
    assert rec.heard == "" and rec.audio_in == "" and llm.requests == []
    assert not list((tmp_path / "audio").glob("*.wav"))


async def test_wake_check_waits_for_the_whole_preroll(cfg, services, toolset, tmp_path):
    """Review on #102: on a slow link the pre-roll is still uploading when the turn opens. The check runs on all
    of it once it is in, not on the part that came before arbitration ended."""
    cfg.turns.wake_verify = "enforce"
    services.wake_check = FakeWakeCheck(True)
    llm = ScriptedLLM([[text("Ten."), DONE]])
    brains = {"test": ChainBrain("test", "S", llm, FakeSTT("what time is it"), FakeTTS())}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(tmp_path / "t.sqlite", tmp_path / "audio"))
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "wake", "word": "hey_jarvis", "score": 0.9, "pre_ms": 1000})
    for i in range(20):
        hub.satellite_audio(sat, 0, numbered_frame(i))
    await asyncio.sleep(0.06)
    assert sat.turn is not None and services.wake_check.calls == []
    for i in range(20, 50):
        hub.satellite_audio(sat, 0, numbered_frame(i))
    await asyncio.sleep(0.02)
    assert services.wake_check.calls == []                  # the half second after it isn't in yet
    await feed(hub, sat, [speech_frame()] * VERIFY_AFTER_FRAMES)
    await asyncio.sleep(0.02)
    assert services.wake_check.calls == [(CHECKED, "hey_jarvis")]
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(llm.requests) == 1


async def test_wake_check_resolves_when_the_preroll_ends_after_the_exchange_starts(cfg, services, toolset, tmp_path):
    """#137: the device paces its pre-roll out, so the words after the wake word open the exchange before the
    last pre-roll frames come. The check still runs once they are in, and its verdict is logged, not "late"."""
    cfg.turns.wake_verify = "log"
    services.wake_check = FakeWakeCheck(True)
    llm = ScriptedLLM([[text("Ten."), DONE]])
    brains = {"test": ChainBrain("test", "S", llm, FakeSTT("what time is it"), FakeTTS())}
    log_ = TurnLog(tmp_path / "t.sqlite", tmp_path / "audio")
    hub = Hub(cfg, services, toolset, lambda n: brains[n], log_)
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "wake", "word": "hey_jarvis", "score": 0.9, "pre_ms": 1000})
    for i in range(46):                            # the wake word, then 11 frames of speech past the cut
        hub.satellite_audio(sat, 0, numbered_frame(i))
    await asyncio.sleep(0.08)
    assert sat.turn is not None and sat.turn.verify is None    # the exchange started and took the verdict's wait
    assert services.wake_check.calls == []
    for i in range(46, 50 + VERIFY_AFTER_FRAMES):  # the rest of the pre-roll and the live mic, still as turn 0
        hub.satellite_audio(sat, 0, numbered_frame(i))
    await asyncio.sleep(0.02)
    assert services.wake_check.calls == [(CHECKED, "hey_jarvis")]
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert log_.recent(5)[0].wake["verify"] == {"engine": "fake", "passed": True, "ms": 1.0, "mode": "log"}


@pytest.mark.parametrize("renumbered", [False, True])
async def test_wake_check_hears_the_half_second_after_the_preroll(cfg, services, toolset, tmp_path, renumbered):
    """#186: the device can detect "hey jarvis" before the word ends, so the pre-roll alone may cut its end off and
    the check turned real wakes down. It hears the half second after too: the device's turn-0 frames, or the turn's
    own once it has renumbered, in order, and nothing more."""
    cfg.turns.wake_verify = "log"
    services.wake_check = FakeWakeCheck(True)
    llm = ScriptedLLM([[text("Ten."), DONE]])
    brains = {"test": ChainBrain("test", "S", llm, FakeSTT("what time is it"), FakeTTS())}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "wake", "word": "hey_jarvis", "score": 0.9, "pre_ms": 1000})
    for i in range(50):
        hub.satellite_audio(sat, 0, numbered_frame(i))
    await asyncio.sleep(0.06)
    assert sat.turn is not None and services.wake_check.calls == []
    for i in range(50, 50 + VERIFY_AFTER_FRAMES + 10):
        hub.satellite_audio(sat, sat.turn.number if renumbered else 0, numbered_frame(i))
    await asyncio.sleep(0.02)
    assert services.wake_check.calls == [(CHECKED, "hey_jarvis")]
    assert first_samples(services.wake_check.pcm[0]) == list(range(50 + VERIFY_AFTER_FRAMES))
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)


async def test_wake_check_runs_on_the_preroll_when_the_audio_after_it_stops(cfg, services, toolset, tmp_path,
                                                                           monkeypatch):
    """No more audio after the pre-roll (the mic stopped, a stalled link): once the wait runs out the check runs on
    what there is, and an enforced rejection still ends the turn quietly."""
    from homespeak.voice.devices import hub as hub_mod
    monkeypatch.setattr(hub_mod, "VERIFY_WAIT_S", 0.05)
    cfg.turns.wake_verify = "enforce"
    services.wake_check = FakeWakeCheck(False)
    llm = ScriptedLLM([[text("Ten."), DONE]])
    brains = {"test": ChainBrain("test", "S", llm, FakeSTT("what time is it"), FakeTTS())}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "wake", "word": "hey_jarvis", "score": 0.9, "pre_ms": 1000})
    for i in range(55):
        hub.satellite_audio(sat, 0, speech_frame())
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert services.wake_check.calls == [(55 * 640, "hey_jarvis")]
    assert {"t": "turn_end", "turn": 1, "reason": "false_wake"} in link.text and llm.requests == []


async def test_wake_check_not_run_for_push_to_talk_or_without_preroll(cfg, services, toolset):
    cfg.turns.wake_verify = "enforce"
    services.wake_check = FakeWakeCheck(False)
    llm = ScriptedLLM([[text("Ten."), DONE], [text("Ten."), DONE]])
    brains = {"test": ChainBrain("test", "S", llm, FakeSTT("what time is it"), FakeTTS())}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    sat, link = await connect(hub)
    await hub.satellite_message(sat, {"t": "wake", "word": "push_to_talk", "score": 1, "pre_ms": 0})
    await asyncio.sleep(0.06)
    await feed(hub, sat, [speech_frame()] * 12)
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    hub.turn_done.clear()
    hub._last_win = None
    await hub.satellite_message(sat, {"t": "wake", "word": "hey_jarvis", "score": 0.9})      # an old device
    await asyncio.sleep(0.06)
    await feed(hub, sat, [speech_frame()] * 12)
    sat.turn.queue.put_nowait(None)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert services.wake_check.calls == [] and len(llm.requests) == 2


# ---------------------------------------------------------------- speech over noise (#83 step 2)
def tone_frame(amp):
    t = np.arange(320) / 16000
    return (np.sin(2 * np.pi * 300 * t) * amp).astype("<i2").tobytes()


def preroll(room_amp, wake_amp):
    """A 1.5 s pre-roll: the room (35 frames) then the wake word (40 frames)."""
    return [tone_frame(room_amp)] * 35 + [tone_frame(wake_amp)] * 40


def test_wake_snr_db():
    from homespeak.voice.audio import wake_snr_db
    assert wake_snr_db(preroll(100, 10000)) == pytest.approx(40.0, abs=0.5)
    assert wake_snr_db(preroll(1000, 10000)) == pytest.approx(20.0, abs=0.5)
    assert wake_snr_db([tone_frame(100)] * 20) is None             # too short to say


async def _wake_with(hub, sat, frames, score):
    await hub.satellite_message(sat, {"t": "wake", "word": "hey_jarvis", "score": score, "pre_ms": len(frames) * 20})
    for f in frames:
        hub.satellite_audio(sat, 0, f)


async def _arbitrated(hub):
    """Until the arbitration window that is open now has decided (and opened the winner's turn): no fixed sleep,
    which a busy CI runner can outlast (the flaky SNR tie test on 14d196a)."""
    assert hub._arbiter is not None
    await asyncio.wait_for(asyncio.shield(hub._arbiter), 3)


async def test_nearest_device_wins_by_speech_over_noise(hub_factory):
    hub = hub_factory([])
    left, ll = await connect(hub, "voice-left")
    right, rl = await connect(hub, "voice-right")
    await _wake_with(hub, right, preroll(1000, 3000), 0.99)       # far away: 10 dB over the room, a high score
    await _wake_with(hub, left, preroll(200, 8000), 0.9)          # near: 32 dB over the room
    await asyncio.sleep(0.06)
    assert left.turn is not None and right.turn is None and "turn_reject" in rl.types()
    arb = left.turn.wake["arbitration"]
    assert [a["device"] for a in arb] == ["voice-left", "voice-right"] and arb[0]["snr_db"] > arb[1]["snr_db"] + 20
    await hub.cancel_turn(left)


async def test_snr_tie_goes_to_the_room_used_last_and_bias_counts(hub_factory):
    hub = hub_factory([])
    hub.cfg.turns.late_wake_ms = 0
    hub.cfg.turns.arbitration_ms = 200        # both wakes are well inside one window, however slow the runner
    left, ll = await connect(hub, "voice-left")
    right, rl = await connect(hub, "voice-right")
    hub.cfg.device("voice-right").room = "office"
    hub.last_room = "office"
    await _wake_with(hub, left, preroll(200, 8000), 0.99)         # 32 dB
    await _wake_with(hub, right, preroll(200, 6500), 0.5)         # 30.2 dB: within 3 dB, and the room used last
    await _arbitrated(hub)
    assert right.turn is not None and left.turn is None
    await hub.cancel_turn(right)
    hub.last_room = None
    hub.cfg.device("voice-right").wake_bias_db = -10.0            # a hot mic: allowed for
    await _wake_with(hub, left, preroll(200, 4000), 0.5)          # 26 dB
    await _wake_with(hub, right, preroll(200, 8000), 0.99)        # 32 - 10 = 22 dB
    await _arbitrated(hub)
    assert left.turn is not None and right.turn is None
    await hub.cancel_turn(left)


async def test_priority_still_beats_snr(hub_factory):
    hub = hub_factory([])
    left, ll = await connect(hub, "voice-left")
    right, rl = await connect(hub, "voice-right")
    hub.cfg.device("voice-right").wake_priority = 1
    await _wake_with(hub, left, preroll(200, 8000), 0.99)
    await _wake_with(hub, right, preroll(1000, 3000), 0.9)
    await asyncio.sleep(0.06)
    assert right.turn is not None
    await hub.cancel_turn(right)


async def test_a_wake_that_stopped_a_ring_counts_for_the_room(hub_factory):
    """The wake word stops a ringing timer on the device itself (timer.stop, no wake): another device in the same
    room that heard the same words opens no turn."""
    hub = hub_factory([])
    left, ll = await connect(hub, "voice-left")
    right, rl = await connect(hub, "voice-right")
    await hub.satellite_message(left, {"t": "timer.stop"})
    await hub.satellite_message(right, {"t": "wake", "word": "hey_jarvis", "score": 0.99})
    await asyncio.sleep(0.06)
    assert right.turn is None and rl.text[-1] == {"t": "turn_reject", "reason": "other_device"}


async def test_a_ring_stop_after_a_queued_wake_still_wins(hub_factory):
    """The other device's wake arrived first and waits in the window; then the ring stops: that wake loses too."""
    hub = hub_factory([])
    left, ll = await connect(hub, "voice-left")
    right, rl = await connect(hub, "voice-right")
    await hub.satellite_message(right, {"t": "wake", "word": "hey_jarvis", "score": 0.99})
    await hub.satellite_message(left, {"t": "timer.stop"})
    assert "voice-right" not in hub._wakes and rl.text[-1] == {"t": "turn_reject", "reason": "other_device"}
    await asyncio.sleep(0.06)
    assert right.turn is None


async def test_a_ring_stop_takes_every_queued_wake_before_it_sends(hub_factory, monkeypatch):
    """Review on #103: with two queued wakes in the room, a send that yields must not let the arbiter open a turn
    for the second one (nor raise KeyError and skip the timer dismissal)."""
    hub = hub_factory([])
    hub.cfg.turns.arbitration_ms = 0
    import dataclasses
    hub.cfg.devices["voice-mid"] = dataclasses.replace(hub.cfg.device("voice-right"), name="voice-mid")
    left, ll = await connect(hub, "voice-left")
    mid, ml = await connect(hub, "voice-mid")
    right, rl = await connect(hub, "voice-right")
    hub._wakes = {"voice-mid": {"word": "hey_jarvis", "score": 0.9, "rx": 0.0},
                  "voice-right": {"word": "hey_jarvis", "score": 0.9, "rx": 0.0}}
    slow = mid.send

    async def send(m):
        await asyncio.sleep(0.01)                  # yields: the arbiter could run here
        await slow(m)
    monkeypatch.setattr(mid, "send", send)
    hub._arbiter = asyncio.ensure_future(hub._arbitrate())
    await hub.satellite_message(left, {"t": "timer.stop"})
    await asyncio.sleep(0.03)
    assert hub._wakes == {} and mid.turn is None and right.turn is None


async def test_room_used_last_is_the_room_not_the_earshot_group(hub_factory):
    hub = hub_factory([])
    hub.cfg.turns.late_wake_ms = 0
    left, ll = await connect(hub, "voice-left")
    right, rl = await connect(hub, "voice-right")
    hub.cfg.device("voice-left").earshot = "upstairs"
    hub.cfg.device("voice-right").room = "office"
    hub.cfg.device("voice-right").earshot = "upstairs"
    hub.last_room = "office"                                      # stored as the room (start_turn)
    await hub.satellite_message(left, {"t": "wake", "word": "hey_jarvis", "score": 0.9})
    await hub.satellite_message(right, {"t": "wake", "word": "hey_jarvis", "score": 0.9})
    await asyncio.sleep(0.06)
    assert right.turn is not None and left.turn is None
    await hub.cancel_turn(right)


async def test_earshot_group_joins_rooms(hub_factory):
    hub = hub_factory([])
    hub.cfg.turns.late_wake_ms = 0
    left, ll = await connect(hub, "voice-left")
    right, rl = await connect(hub, "voice-right")
    hub.cfg.device("voice-right").room = "office"
    await hub.start_turn(left)
    await hub.satellite_message(right, {"t": "wake", "score": 0.99})
    await asyncio.sleep(0.06)
    assert right.turn is not None                                 # another room: free
    await hub.cancel_turn(right)
    hub.cfg.device("voice-right").earshot = "bedroom"             # but it hears the bedroom
    await hub.satellite_message(right, {"t": "wake", "score": 0.99})
    await asyncio.sleep(0.06)
    assert right.turn is None
    await hub.cancel_turn(left)


class _QuotaTTS(FakeTTS):
    """A voice whose vendor refuses every request (the Jan 1 2027 quota_exceeded outage)."""

    async def synthesize(self, text, **kw):
        raise RuntimeError("tts 401: quota_exceeded")
        yield b""  # noqa: unreachable - makes this an async generator


def _tts_fails_after_a_timer(cfg, services, toolset, fallback_script):
    cfg.fallback_brain = "other"
    asked = {"fallback": 0}

    class Counting(ScriptedLLM):
        def stream(self, *a, **kw):
            asked["fallback"] += 1
            return super().stream(*a, **kw)

    class Heard(ChainBrain):
        async def run_turn(self, turn):
            turn.text = "set a five minute kettle timer"          # as if the STT had heard it
            return await super().run_turn(turn)

    first = Heard("test", "S", ScriptedLLM([[tool("set_timer", {"minutes": 5, "label": "kettle"}), DONE],
                                                  [text("Kettle timer set for 5 minutes."), DONE]]),
                       None, _QuotaTTS())
    other = ChainBrain("other", "S", Counting(fallback_script), None, FakeTTS())
    brains = {"test": first, "other": other}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    return hub, asked


async def test_a_failed_reply_never_runs_the_turns_tools_again(cfg, services, toolset):
    """The reply's TTS failed after set_timer had run: the fallback brain must not run the turn again (it set a
    second kettle timer on the bench, Jan 1 2027); the answer already written is said in the fallback's voice."""
    hub, asked = _tts_fails_after_a_timer(cfg, services, toolset, [
        [tool("set_timer", {"minutes": 5, "label": "kettle"}), DONE], [text("Done."), DONE]])
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(services.timers.list()) == 1                  # one request, one timer
    assert asked["fallback"] == 0                             # the fallback model was never asked
    assert link.audio                                         # the written answer, in the fallback's voice
    recs = hub.turnlog.recent(5)
    assert any(r.reply == "Kettle timer set for 5 minutes." for r in recs)


async def test_a_failed_reply_after_an_action_is_not_rerun_even_with_no_words(cfg, services, toolset):
    """The model ran a tool, then failed before writing a word: nothing runs again; the turn ends in an error."""
    cfg.fallback_brain = "other"
    asked = {"fallback": 0}

    class Counting(ScriptedLLM):
        def stream(self, *a, **kw):
            asked["fallback"] += 1
            return super().stream(*a, **kw)

    class ActsThenBoom(ChainBrain):
        async def run_turn(self, turn):
            await turn.emit(TurnEvent("heard_final", {"text": "set a kettle timer"}))
            await turn.emit(TurnEvent("tool_call", {"id": "c1", "name": "set_timer", "args": {"minutes": 5}}))
            await turn.emit(TurnEvent("tool_result", {"id": "c1", "name": "set_timer", "result": {"ok": True}}))
            raise RuntimeError("vendor down")

    brains = {"test": ActsThenBoom("test", "S", ScriptedLLM([]), None, None),
              "other": ChainBrain("other", "S", Counting([[tool("set_timer", {"minutes": 5}), DONE]]), None,
                                  FakeTTS())}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert asked["fallback"] == 0
    assert services.timers.list() == []                       # the fake tool_result set nothing; nor did a rerun
    types = link.types()
    assert "turn_error" in types
    assert "reply_end" not in types[types.index("turn_error"):]   # an error ends the turn: no follow-up window


async def test_both_voices_failing_still_sets_one_timer(cfg, services, toolset):
    """The live case (Jan 1 2027): both brains speak with the same vendor, out of quota. One timer, no rerun, the
    turn ends in an error, and the written answer is still what the turn log (and a typed turn) says."""
    hub, asked = _tts_fails_after_a_timer(cfg, services, toolset, [
        [tool("set_timer", {"minutes": 5, "label": "kettle"}), DONE], [text("Done."), DONE]])
    hub.brain_factory("other").tts = _QuotaTTS()
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(services.timers.list()) == 1
    assert asked["fallback"] == 0
    types = link.types()
    assert "turn_error" in types
    assert "speaking" not in types                            # no voice came, so the device never heard "speaking"
    assert "reply_end" not in types[types.index("turn_error"):]
    assert any(r.reply == "Kettle timer set for 5 minutes." for r in hub.turnlog.recent(5))


async def test_a_failed_read_only_answer_is_still_answered_by_the_fallback(cfg, services, toolset):
    """D153 keeps the fallback for a turn that only read (the weather, the time): it is asked again, as before."""
    cfg.fallback_brain = "other"

    class Heard(ChainBrain):
        async def run_turn(self, turn):
            turn.text = "what time is it"
            return await super().run_turn(turn)

    first = Heard("test", "S", ScriptedLLM([[tool("get_time", {}), DONE], [text("It's ten."), DONE]]), None,
                  _QuotaTTS())
    other = ChainBrain("other", "S", ScriptedLLM([[text("Ten o'clock."), DONE]]), None, FakeTTS())
    brains = {"test": first, "other": other}
    hub = Hub(cfg, services, toolset, lambda n: brains[n], TurnLog(None))
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert any(r.brain == "other" and r.reply == "Ten o'clock." for r in hub.turnlog.recent(5))
    assert link.audio


async def test_a_preamble_next_to_an_action_is_not_said_as_the_answer(cfg, services, toolset):
    """Re-review of #238: round 1 writes "Setting it now." with set_timer, round 2 (the answer) fails: that preamble
    is not the answer, so nothing is re-said and the turn ends in an error, with one timer."""
    hub, asked = _tts_fails_after_a_timer(cfg, services, toolset, [[text("Done."), DONE]])
    first = hub.brain_factory("test")
    first.llm = ScriptedLLM([[text("Setting it now."), tool("set_timer", {"minutes": 5, "label": "kettle"}), DONE]])
    first.tts = None                                   # text only: the second round runs out of script and fails
    sat, link = await connect(hub)
    await hub.start_turn(sat, tap=True)
    hub.turn_done.clear()
    await feed(hub, sat, [speech_frame()] * 12)
    await asyncio.wait_for(hub.turn_done.wait(), 3)
    assert len(services.timers.list()) == 1
    assert asked["fallback"] == 0
    assert "turn_error" in link.types()
    assert not any(r.wake.get("respoken") for r in hub.turnlog.recent(5))
