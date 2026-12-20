# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The chain's speech path (D93): fewer, longer TTS requests with the text around them, whole 20 ms frames, and
the ElevenLabs request each model accepts."""
import asyncio
from urllib.parse import parse_qs, urlparse

from homespeak.voice.brains import chain
from homespeak.voice.brains.base import Turn
from homespeak.voice.brains.chain import ChainBrain, Filler, _whole_words
from homespeak.voice.brains.llm import LLMEvent
from homespeak.voice.protocol import FRAME_BYTES
from homespeak.voice.speech.elevenlabs import PREVIOUS_TEXT_CHARS, ElevenLabsTTS, takes_latency_param
from homespeak.voice.tools.base import ToolSet


class SlowLLM:
    """Streams one reply, a few characters at a time, with a pause between pieces."""
    model = "slow"

    def __init__(self, pieces, delay=0.02):
        self.pieces, self.delay = pieces, delay

    async def stream(self, system, messages, tools, tool_choice=None):
        for p in self.pieces:
            yield LLMEvent("text", text=p)
            await asyncio.sleep(self.delay)
        yield LLMEvent("done")


class ContextTTS:
    """Takes previous_text/next_text, records each request, and sends `seconds` of audio per request at once, in
    chunks that aren't whole frames."""
    name = "ctx-tts"
    takes_context = True

    def __init__(self, seconds=0.3, chunk=1000):
        self.calls = []
        self.seconds, self.chunk = seconds, chunk

    async def synthesize(self, text, previous_text="", next_text=""):
        self.calls.append({"text": text, "previous_text": previous_text, "next_text": next_text})
        pcm = b"\x01\x00" * int(16000 * self.seconds)
        for i in range(0, len(pcm), self.chunk):
            yield pcm[i:i + self.chunk]


async def speak(brain, ctx, text="hi"):
    events = []

    async def emit(ev):
        events.append(ev)

    turn = Turn(id="t", device=ctx.device, tools=ToolSet(), tool_ctx=ctx, emit=emit, text=text)
    await brain.run_turn(turn)
    return events


async def test_first_sentence_alone_then_the_rest_together_with_context(ctx, monkeypatch):
    """The first sentence starts speaking at once; the sentences written while it plays go in one request, with
    what was said before them."""
    monkeypatch.setattr(chain, "KEEP_AHEAD_S", 0.1)
    reply = ["The kitchen ", "lights are off. ", "The living ", "room is on. ", "Want that ", "off too?"]
    tts = ContextTTS(seconds=0.4)
    await speak(ChainBrain("t", "S", SlowLLM(reply), None, tts), ctx)
    assert [c["text"] for c in tts.calls] == ["The kitchen lights are off.", "The living room is on. Want that off too?"]
    assert tts.calls[0]["previous_text"] == ""
    assert tts.calls[1]["previous_text"] == "The kitchen lights are off."
    assert tts.calls[1]["next_text"] == ""                   # nothing after the end of the reply


async def test_next_text_is_what_the_model_has_written_so_far(ctx, monkeypatch):
    monkeypatch.setattr(chain, "KEEP_AHEAD_S", 10.0)          # never wait: each sentence goes as it's ready
    tts = ContextTTS()
    await speak(ChainBrain("t", "S", SlowLLM(["Sure. I set a ti", "mer for ten minutes."], 0.05), None, tts), ctx)
    assert tts.calls[0] == {"text": "Sure.", "previous_text": "", "next_text": "I set a"}
    assert tts.calls[1] == {"text": "I set a timer for ten minutes.", "previous_text": "Sure.", "next_text": ""}


async def test_audio_goes_out_in_whole_frames(ctx):
    """A chunk's odd end waits for the next chunk, so only a request's last frame can be short (and padded)."""
    tts = ContextTTS(seconds=0.33, chunk=999)
    events = await speak(ChainBrain("t", "S", SlowLLM(["One. ", "Two."]), None, tts), ctx)
    audio = [e.audio for e in events if e.kind == "reply_audio"]
    assert sum(len(a) for a in audio) == len(tts.calls) * int(16000 * 0.33) * 2     # nothing lost
    short = [a for a in audio if len(a) % FRAME_BYTES]
    assert len(short) <= len(tts.calls)


async def test_a_filler_is_its_own_request_without_context(ctx):
    tts = ContextTTS()
    brain = ChainBrain("t", "S", SlowLLM([]), None, tts)
    q: asyncio.Queue = asyncio.Queue()
    for item in ["Let me look.", Filler("One moment."), "Rain tonight.", None]:
        q.put_nowait(item)
    events = []

    async def emit(ev):
        events.append(ev)

    turn = Turn(id="t", device=ctx.device, tools=ToolSet(), tool_ctx=ctx, emit=emit, text="x")
    await brain._speak(turn, q, lambda: "")
    assert [c["text"] for c in tts.calls] == ["Let me look.", "One moment.", "Rain tonight."]
    assert tts.calls[1]["previous_text"] == "" and tts.calls[2]["previous_text"] == "Let me look."
    marks = [e.data.get("filler", False) for e in events if e.kind == "reply_audio"]
    assert True in marks and marks[0] is False and marks[-1] is False


async def test_a_tts_without_context_gets_only_the_text(ctx):
    class Plain:
        name = "plain"

        def __init__(self):
            self.spoken = []

        async def synthesize(self, text):
            self.spoken.append(text)
            yield b"\x00" * 640

    tts = Plain()
    await speak(ChainBrain("t", "S", SlowLLM(["Done. ", "Bye."]), None, tts), ctx)
    assert " ".join(tts.spoken) == "Done. Bye."


def test_whole_words():
    assert _whole_words("Want me to tu") == "Want me to"
    assert _whole_words("  ") == "" and _whole_words("Hmm") == ""
    assert _whole_words("Rain, then sun,") == "Rain, then sun,"


def test_elevenlabs_request_per_model():
    """v4 Turbo refuses optimize_streaming_latency (400 unsupported_model, Dec 19), so no v4 or v3 model gets it;
    older models keep it.
    The context goes in the body, previous_text cut to its end."""
    url, body = ElevenLabsTTS("v", model="eleven_v4_turbo").request("Hi.", "x" * 2000, "Next")
    q = parse_qs(urlparse(url).query)
    assert "optimize_streaming_latency" not in q and q["output_format"] == ["pcm_16000"]
    assert body["model_id"] == "eleven_v4_turbo" and body["next_text"] == "Next"
    assert len(body["previous_text"]) == PREVIOUS_TEXT_CHARS
    url, body = ElevenLabsTTS("v").request("Hi.")
    assert parse_qs(urlparse(url).query)["optimize_streaming_latency"] == ["3"]
    assert "previous_text" not in body and "next_text" not in body
    assert not takes_latency_param("eleven_v4") and not takes_latency_param("eleven_v3")
    assert takes_latency_param("eleven_flash_v2_5") and takes_latency_param("eleven_multilingual_v2")


def test_the_picker_offers_eleven_v4():
    from homespeak.core.voices import TTS_MODELS
    ids = [m["id"] for m in TTS_MODELS["elevenlabs"]]
    assert "eleven_v4_turbo" in ids and "eleven_v4" in ids
    assert ids.index("eleven_v4_turbo") < ids.index("eleven_turbo_v2_5")      # the deprecated one goes last
