# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Quick translations (#36, option 1): say_translation, the chain brain speaking the line in its own language, the
ElevenLabs request with the language set, and the eval cases with a scripted model."""
import asyncio

from homespeak.voice.brains.base import Turn
from homespeak.voice.brains.chain import ChainBrain, Foreign, foreign, language_tts, take_speak_in
from homespeak.voice.brains.llm import LLMEvent, ScriptedLLM
from homespeak.voice.speech.elevenlabs import ElevenLabsTTS, V4_LANGUAGES, language_model, takes_language_code
from homespeak.voice.tools.translate import LANGUAGES
from homespeak.voice.speech.fake import FakeTTS
from homespeak.voice.tools.base import Conversation, ToolSet
from homespeak.voice.tools.phone import remember_reply
from homespeak.voice.tools.translate import (EMPTY, SPOKEN, TOO_LONG, display_line, language_code, normalize,
                                             say_translation, tools)

DONE = LLMEvent("done")


class _Ctx:
    def __init__(self):
        self.conversation = Conversation()
STATION = {"text": "Where is the train station?", "language": "Spanish",
           "translation": "¿Dónde está la estación de tren?"}


def test_language_codes():
    assert language_code("Spanish") == "es"
    assert language_code("spanish (Mexico)") == "es"
    assert language_code("Mexican Spanish") == "es"
    assert language_code("pt-BR") == "pt"
    assert language_code("Mandarin") == "zh"
    assert language_code("Cantonese") == "yue"
    assert language_code("ja") == "ja"
    assert language_code("Klingon") == ""
    assert language_code("") == ""


def test_normalize_and_the_line_shown():
    t = normalize({**STATION, "translation": "  **«¿Dónde está la estación de tren?»** "})
    assert t["translation"] == "¿Dónde está la estación de tren?" and t["code"] == "es" and t["label"] == "Spanish"
    assert display_line(t["label"], t["text"], t["translation"]) == \
        "Spanish: ¿Dónde está la estación de tren? — “Where is the train station?”"
    j = normalize({"text": "thank you", "language": "japanese", "translation": "ありがとう",
                   "romanization": "Arigatou"})
    assert j["label"] == "Japanese"
    assert display_line(j["label"], j["text"], j["translation"], j["romanization"]) == \
        "Japanese: ありがとう (Arigatou) — “thank you”"
    # a code as the language is named; the same word in both is shown once
    e = normalize({"text": "taxi", "language": "es", "translation": "taxi"})
    assert e["label"] == "Spanish" and display_line(e["label"], e["text"], e["translation"]) == "Spanish: taxi"


def test_errors():
    assert normalize(None) == EMPTY
    assert normalize({"text": "hi", "language": "French"}) == EMPTY
    assert normalize({"text": "hi", "translation": "salut"}) == EMPTY
    assert normalize({**STATION, "translation": "x" * 400}) == TOO_LONG
    assert normalize({**STATION, "text": "x" * 400}) == TOO_LONG
    assert asyncio.run(say_translation({}, _Ctx())) == {"error": EMPTY}


def test_the_tool_hands_back_the_line_to_speak():
    r = asyncio.run(say_translation(dict(STATION), _Ctx()))
    assert r["ok"] and r["speak_in"] == {
        "text": "¿Dónde está la estación de tren?", "language": "es", "label": "Spanish",
        "show": "Spanish: ¿Dónde está la estación de tren? — “Where is the train station?”"}
    assert "Say the translation" in r["say"]       # a brain that speaks for itself (realtime) says it
    assert tools()[0].name == "say_translation"


def test_take_speak_in():
    r = asyncio.run(say_translation(dict(STATION), _Ctx()))
    told, line = take_speak_in(r)
    assert line == {"text": "¿Dónde está la estación de tren?", "language": "es",
                    "show": "Spanish: ¿Dónde está la estación de tren? — “Where is the train station?”"}
    assert "speak_in" not in told and told["spoken"] and told["say"] == SPOKEN.format(language="Spanish")
    assert take_speak_in({"ok": True}) == ({"ok": True}, None)
    assert take_speak_in("text") == ("text", None)


class LangTTS:
    """Records each request and whether it had a language."""
    name = "lang-tts"
    takes_context = True
    takes_language = True

    def __init__(self):
        self.calls = []

    async def synthesize(self, text, previous_text="", next_text="", language=None):
        self.calls.append({"text": text, "language": language, "previous_text": previous_text})
        yield b"\x00" * 640


def _run(tts, ctx, rounds, speak=True):
    events = []

    async def emit(ev):
        events.append(ev)

    ts = ToolSet()
    for t in tools():
        ts.add(t)
    brain = ChainBrain("b", "sys", ScriptedLLM(rounds), None, tts)
    turn = Turn(id="t", device=ctx.device, tools=ts, tool_ctx=ctx, emit=emit, text="how do you say it",
                speak=speak)
    added = asyncio.run(brain.run_turn(turn))
    return events, added


def _call(args):
    return LLMEvent("tool_call", tool_call={"id": "c1", "name": "say_translation", "args": args})


def test_chain_speaks_the_translation_in_its_language_and_shows_both(ctx):
    tts = LangTTS()
    events, added = _run(tts, ctx, [[LLMEvent("text", text="Here you go."), _call(STATION), DONE],
                                    [LLMEvent("text", text="That's the polite form."), DONE]])
    assert [(c["text"], c["language"]) for c in tts.calls] == [
        ("Here you go.", None), ("¿Dónde está la estación de tren?", "es"), ("That's the polite form.", None)]
    # the English after it doesn't carry the Spanish as previous_text
    assert tts.calls[2]["previous_text"] == "Here you go."
    reply = "".join(e.data["delta"] for e in events if e.kind == "reply_text")
    assert reply == ("Here you go. Spanish: ¿Dónde está la estación de tren? — “Where is the train station?” "
                     "That's the polite form.")
    done = [e for e in events if e.kind == "reply_done"][-1]
    assert done.data["text"] == reply
    # the model is told it was said and shown, without the line to speak
    tool_msg = [m for m in added if m["role"] == "tool"][0]
    assert "speak_in" not in tool_msg["result"] and tool_msg["result"]["spoken"]


def test_chain_with_a_tool_call_first_and_nothing_after(ctx):
    tts = LangTTS()
    events, _ = _run(tts, ctx, [[_call(STATION), DONE], [DONE]])
    assert [(c["text"], c["language"]) for c in tts.calls] == [("¿Dónde está la estación de tren?", "es")]
    reply = "".join(e.data["delta"] for e in events if e.kind == "reply_text")
    assert reply == "Spanish: ¿Dónde está la estación de tren? — “Where is the train station?”"


def test_a_text_only_turn_shows_it_and_speaks_nothing(ctx):
    tts = LangTTS()
    events, _ = _run(tts, ctx, [[_call(STATION), DONE], [DONE]], speak=False)
    assert tts.calls == []
    assert "Spanish: ¿Dónde" in "".join(e.data["delta"] for e in events if e.kind == "reply_text")


def test_a_voice_without_languages_says_it_as_it_is(ctx):
    tts = FakeTTS()
    _run(tts, ctx, [[_call(STATION), DONE], [DONE]])
    assert tts.spoken == ["¿Dónde está la estación de tren?"]


def test_language_tts_prefers_the_fallback_that_takes_a_language():
    eleven = ElevenLabsTTS(voice="v")

    class Fish:
        takes_language = False
        fallback = eleven

    assert language_tts(eleven) is eleven
    assert language_tts(Fish()) is eleven
    plain = FakeTTS()
    assert language_tts(plain) is plain
    f = foreign("hola", "es")
    assert isinstance(f, Foreign) and f == "hola" and f.language == "es"


def test_elevenlabs_request_for_a_line_in_another_language():
    flash = ElevenLabsTTS(voice="v", model="eleven_flash_v2_5")
    _, body = flash.request("hola")
    assert "language_code" not in body and body["model_id"] == "eleven_flash_v2_5"
    _, body = flash.request("hola", language="es")
    assert body["language_code"] == "es" and body["model_id"] == "eleven_flash_v2_5"
    _, body = flash.request("hola", language="")          # a language with no known code: detected
    assert "language_code" not in body
    # an English-only model hands the line to a multilingual one; multilingual v2 speaks it without the code
    url, body = ElevenLabsTTS(voice="v", model="eleven_monolingual_v1").request("hola", language="es")
    assert body["model_id"] == "eleven_flash_v2_5" and body["language_code"] == "es"
    _, body = ElevenLabsTTS(voice="v", model="eleven_multilingual_v2").request("hola", language="es")
    assert body["model_id"] == "eleven_multilingual_v2" and "language_code" not in body
    url, body = ElevenLabsTTS(voice="v", model="eleven_v4_turbo").request("hola", language="es")
    assert body["language_code"] == "es" and "optimize_streaming_latency" not in url
    assert language_model("eleven_turbo_v2") == "eleven_flash_v2_5"
    # a language the agent's model doesn't speak goes to one that does (Codex review on #130)
    _, body = flash.request("שלום", language="he")
    assert body["model_id"] == "eleven_v4_turbo" and body["language_code"] == "he"
    _, body = ElevenLabsTTS(voice="v", model="eleven_multilingual_v2").request("xin chào", language="vi")
    assert body["model_id"] == "eleven_flash_v2_5" and body["language_code"] == "vi"
    _, body = ElevenLabsTTS(voice="v", model="eleven_v3").request("sawubona", language="zu")
    assert body["model_id"] == "eleven_v4_turbo"
    _, body = ElevenLabsTTS(voice="v", model="eleven_v3").request("habari", language="sw")
    assert body["model_id"] == "eleven_v3"
    assert takes_language_code("eleven_v3") and not takes_language_code("eleven_multilingual_v2")


def test_translate_eval_cases_with_a_scripted_model(monkeypatch, tmp_path):
    from scripted_cases import run_cases, turn
    answers = {
        "how do you say where is the train station in Spanish": turn("", ("say_translation", dict(STATION))),
        "translate good morning, did you sleep well to French": turn("", ("say_translation", {
            "text": "Good morning, did you sleep well?", "language": "French",
            "translation": "Bonjour, tu as bien dormi ?"})),
        "what's thank you very much in Japanese": turn("", ("say_translation", {
            "text": "Thank you very much", "language": "Japanese", "translation": "どうもありがとうございます",
            "romanization": "Doumo arigatou gozaimasu"})),
        "what does gracias mean": turn("", ("say_translation", {
            "text": "gracias", "language": "English", "translation": "thank you"})),
        "translate this to German": turn("Sure, what would you like in German?"),
        "how do you say dog in Italian": turn("", ("say_translation", {
            "text": "dog", "language": "Italian", "translation": "cane"})),
    }
    ids = ["translate-how-do-you-say-spanish", "translate-this-to-french", "translate-japanese-has-romanization",
           "translate-what-does-it-mean-is-english", "translate-this-with-nothing-asks-what",
           "translate-a-word-is-not-a-web-search"]
    for rid, r in run_cases(monkeypatch, tmp_path, answers, ids).items():
        assert r.passed, (rid, r.fails)


def test_every_language_the_tool_knows_has_a_model():
    assert set(LANGUAGES.values()) <= V4_LANGUAGES


def test_send_that_sends_the_translation(ctx):
    """"send that to my phone" after a translation sends the line with both languages, even with a note said after it
    (Codex review on #130)."""
    _, added = _run(LangTTS(), ctx, [[_call(STATION), DONE], [LLMEvent("text", text="That's the polite form."), DONE]])
    remember_reply(ctx.conversation, added)
    share = ctx.conversation.recent["answer"]
    assert share.text == "Spanish: ¿Dónde está la estación de tren? — “Where is the train station?”"
    assert share.title == "Spanish for “Where is the train station?”" and share.what == "the translation"
    # the next exchange's answer replaces it as usual
    ctx.conversation.turn_index += 1
    remember_reply(ctx.conversation, [{"role": "assistant", "text": "It's 3:10."}])
    assert ctx.conversation.recent["answer"].text == "It's 3:10."


def test_no_working_cue_after_the_translation_was_spoken(ctx, monkeypatch):
    """#31 (Codex review): say_translation's line is the answer; a slow round after it gets no "One moment."."""
    from homespeak.voice.brains import base as brain_base
    from homespeak.voice.brains.chain import FILLER
    from test_chain_and_hub import PausedLLM
    monkeypatch.setattr(brain_base, "WORKING_CUE_S", 0.05)
    tts = LangTTS()
    events = []

    async def emit(ev):
        events.append(ev)

    ts = ToolSet()
    for t in tools():
        ts.add(t)
    llm = PausedLLM([[_call(STATION), DONE], [DONE]], {(1, 0): 0.15})
    turn = Turn(id="t", device=ctx.device, tools=ts, tool_ctx=ctx, emit=emit, text="how do you say it")
    asyncio.run(ChainBrain("b", "sys", llm, None, tts).run_turn(turn))
    assert FILLER not in [c["text"] for c in tts.calls]
    assert "tool_wait" not in [e.kind for e in events]
