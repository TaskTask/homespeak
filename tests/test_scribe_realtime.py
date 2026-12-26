# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""ScribeRealtimeSTT's reading of Scribe's messages: what ends the utterance (no network: a scripted socket)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import aiohttp
import pytest

from homespeak.voice.speech import elevenlabs

SILENT = b"\x00" * 640


class FakeWS:
    """Scribe's side: each message waits for its cue (a number of audio chunks in, or the closing commit)."""

    def __init__(self, script):
        self.script = script
        self.sent = []
        self.changed = asyncio.Event()

    async def send_json(self, m):
        self.sent.append(m)
        self.changed.set()

    def _ready(self, cue) -> bool:
        if cue == "end":
            return any(m.get("commit") for m in self.sent)
        return len(self.sent) >= cue

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for cue, d in self.script:
            while not self._ready(cue):
                self.changed.clear()
                await asyncio.wait_for(self.changed.wait(), 5)
            yield SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(d))
        await asyncio.Event().wait()         # a real socket stays open (heartbeats) after its last message

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class FakeSession:
    def __init__(self, ws):
        self.ws = ws

    def ws_connect(self, url, **kw):
        return self.ws

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


async def audio(chunks: int):
    for _ in range(chunks * 5):              # 5 frames of 20 ms: one 100 ms chunk
        await asyncio.sleep(0)
        yield SILENT


async def run(monkeypatch, script, chunks=20, timings=False):
    ws = FakeWS(script)
    monkeypatch.setattr(elevenlabs, "_key", lambda: "k")
    monkeypatch.setattr(elevenlabs.aiohttp, "ClientSession", lambda: FakeSession(ws))
    partials = []

    async def on_partial(t):
        partials.append(t)
    tr = await asyncio.wait_for(elevenlabs.ScribeRealtimeSTT().transcribe(audio(chunks), on_partial,
                                                                         timings=timings), 5)
    return tr, partials, ws


def partial(t):
    return {"message_type": "partial_transcript", "text": t}


def commit(t):
    return {"message_type": "committed_transcript", "text": t}


async def test_the_first_whole_commit_ends_the_utterance(monkeypatch):
    tr, partials, ws = await run(monkeypatch, [(1, partial("Turn on")), (2, commit("Turn on the lights.")),
                                               (3, commit("never read"))])
    assert tr.text == "Turn on the lights." and partials == ["Turn on"]
    assert not any(m.get("commit") for m in ws.sent)       # it stopped reading the audio there


async def test_a_cut_off_commit_carries_on_into_the_next(monkeypatch):
    """Dec 26 2026: "stop the sound" over the ocean sound was committed as "S-" after 0.63 s and the turn ended."""
    tr, partials, _ = await run(monkeypatch, [(1, partial("S")), (2, commit("S-")), (3, commit("")),
                                              (4, partial("stop the")), (5, commit("stop the sound."))])
    assert tr.text == "S- stop the sound."
    # the screen shows the words so far; the cut-off commit counts as words heard (the hub keeps listening)
    assert partials == ["S", "S-", "S- stop the"]


async def test_a_cut_off_word_and_nothing_more_ends_with_the_audio(monkeypatch):
    tr, _, ws = await run(monkeypatch, [(1, commit("S-")), ("end", commit(""))], chunks=3)
    assert tr.text == "S-" and ws.sent[-1]["commit"] is True


async def test_no_answer_to_the_closing_commit_still_ends_it(monkeypatch):
    """agy on #206: after a cut-off commit, a Scribe that never answers the closing commit (or answers it before the
    sender has finished) must not hold the turn open: once the audio is over, FINAL_COMMIT_S is the most it waits."""
    monkeypatch.setattr(elevenlabs, "FINAL_COMMIT_S", 0.3)
    tr, _, ws = await run(monkeypatch, [(1, commit("S-"))], chunks=3)
    assert tr.text == "S-" and ws.sent[-1]["commit"] is True
    tr, _, _ = await run(monkeypatch, [(1, partial("what"))], chunks=3)      # no commit at all
    assert tr.text == ""


@pytest.mark.parametrize("text,cut", [("S-", True), ("turn on the-", True), ("Stop.", False), ("x-ray", False),
                                      ("", False)])
def test_cut_off(text, cut):
    assert elevenlabs._cut_off(text) is cut


def stamps(*words):
    """committed_transcript_with_timestamps: (text, start, end) words, with the spacing Scribe puts between them."""
    out = []
    for i, (t, a, b) in enumerate(words):
        if i:
            out.append({"text": " ", "start": a, "end": a, "type": "spacing"})
        out.append({"text": t, "start": a, "end": b, "type": "word"})
    return {"message_type": "committed_transcript_with_timestamps", "text": " ".join(w[0] for w in words),
            "words": out}


async def test_the_word_timings_say_where_the_words_ended(monkeypatch):
    """Dec 26 2026: the energy VAD called a noisy room speech throughout, so the end of speech said nothing about
    where "Yes." (the wake word's end) was. Scribe's word timings do: include_timestamps is asked for, and the
    commit that ends the words waits for its timings."""
    monkeypatch.setattr(elevenlabs, "STAMPS_WAIT_S", 3.0)          # it ends on the timings, not the wait
    tr, _, ws = await asyncio.wait_for(run(monkeypatch, [(2, commit("Yes.")), (2, stamps(("Yes.", 0.05, 0.21)))],
                                           timings=True), 1.5)
    assert tr.text == "Yes." and tr.words_end_s == pytest.approx(0.21)
    assert not any(m.get("commit") for m in ws.sent)


async def test_without_timings_asked_the_commit_ends_it_at_once(monkeypatch):
    """Only a wake's first listen asks for word timings: every other turn ends on its commit, with no wait."""
    monkeypatch.setattr(elevenlabs, "STAMPS_WAIT_S", 3.0)
    tr, _, _ = await asyncio.wait_for(run(monkeypatch, [(2, commit("Pause."))]), 1.5)
    assert tr.text == "Pause." and tr.words_end_s is None


async def test_a_carried_commit_takes_the_last_words_timings(monkeypatch):
    tr, _, _ = await run(monkeypatch, [(1, commit("S-")), (1, stamps(("S-", 0.1, 0.2))),
                                       (4, commit("stop the sound.")),
                                       (4, stamps(("stop", 0.9, 1.1), ("the", 1.1, 1.2), ("sound.", 1.2, 1.6)))],
                         timings=True)
    assert tr.text == "S- stop the sound." and tr.words_end_s == pytest.approx(1.6)


async def test_only_the_final_commits_timings_count(monkeypatch):
    """agy on #212: the cut-off commit's timings, or a later commit's from audio already sent, are other words."""
    monkeypatch.setattr(elevenlabs, "STAMPS_WAIT_S", 0.2)
    tr, _, _ = await run(monkeypatch, [(1, commit("S-")), (1, stamps(("S-", 0.1, 0.2))),
                                       (4, commit("stop the sound."))], timings=True)
    assert tr.words_end_s is None                                   # its own never came: not the "S-" ones
    tr, _, _ = await run(monkeypatch, [(1, commit("")), (2, commit("Yes.")), (2, commit("Pause.")),
                                       (2, stamps(("Pause.", 0.9, 1.2))), (2, stamps(("Yes.", 0.05, 0.21)))],
                         timings=True)
    assert tr.text == "Yes." and tr.words_end_s == pytest.approx(0.21)
    tr, _, _ = await run(monkeypatch, [(2, commit("Yes.")), (2, {**stamps(("Yes.", 0.05, 0.21)), "words": [
        {"text": "(noise)", "start": 0.0, "end": 0.9, "type": "audio_event"},
        {"text": "Yes.", "start": 0.05, "end": True, "type": "word"}]})], timings=True)
    assert tr.words_end_s is None                                   # no word with a usable end


async def test_no_word_timings_ends_soon_without_them(monkeypatch):
    monkeypatch.setattr(elevenlabs, "STAMPS_WAIT_S", 0.1)
    tr, _, _ = await run(monkeypatch, [(2, commit("Yes."))], timings=True)
    assert tr.text == "Yes." and tr.words_end_s is None


def test_word_timings_are_asked_for(monkeypatch):
    seen = {}

    class S(FakeSession):
        def ws_connect(self, url, **kw):
            seen["url"] = url
            return self.ws

    monkeypatch.setattr(elevenlabs, "_key", lambda: "k")
    monkeypatch.setattr(elevenlabs.aiohttp, "ClientSession", lambda: S(FakeWS([(1, commit("Hi."))])))
    monkeypatch.setattr(elevenlabs, "STAMPS_WAIT_S", 0.05)
    asyncio.run(elevenlabs.ScribeRealtimeSTT().transcribe(audio(3), lambda t: asyncio.sleep(0), timings=True))
    assert "include_timestamps=true" in seen["url"]
    monkeypatch.setattr(elevenlabs.aiohttp, "ClientSession", lambda: S(FakeWS([(1, commit("Hi."))])))
    asyncio.run(elevenlabs.ScribeRealtimeSTT().transcribe(audio(3), lambda t: asyncio.sleep(0)))
    assert "include_timestamps" not in seen["url"]


@pytest.mark.parametrize("committed,stamped,same", [
    ("Yes.", {"text": "Yes"}, True), ("Yes.", {"text": "(noise) yes ."}, True),
    ("Stop the  sound.", {"text": "", "words": [{"text": "Stop", "type": "word"}, {"text": " ", "type": "spacing"},
                                               {"text": "the", "type": "word"}, {"text": "sound.", "type": "word"}]},
     True),
    ("Yes.", {"text": "Pause."}, False), ("stop the sound.", {"text": "S-"}, False), ("", {"text": ""}, False),
    ("はい", {"text": "はい"}, True), ("Café", {"text": "Caf"}, False), ("Stop.", {"text": "Stop-"}, False),
    ("Stop.", {"text": "", "words": [{"text": "Stop-", "type": "word"}]}, False),
    ("(noise)", {"text": "(noise)"}, False)])
def test_the_timings_match_their_commit_by_its_words(committed, stamped, same):
    assert elevenlabs._same_words(stamped, committed) is same


async def test_a_commit_with_no_words_does_not_wait_for_timings(monkeypatch):
    """agy on #212: "(noise)" has no words, so no timings could match it: it ends at once."""
    monkeypatch.setattr(elevenlabs, "STAMPS_WAIT_S", 3.0)
    tr, _, _ = await asyncio.wait_for(run(monkeypatch, [(2, commit("(noise)"))], timings=True), 1.5)
    assert tr.text == "(noise)" and tr.words_end_s is None
