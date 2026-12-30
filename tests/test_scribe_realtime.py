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
from homespeak.voice.speech.base import Word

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

    def __await__(self):                     # ws_connect(...) is awaited (its CONNECT_S timeout)
        async def opened():
            return self
        return opened().__await__()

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
    """committed_transcript_with_timestamps: (text, start, end[, logprob]) words, with the spacing Scribe puts
    between them."""
    out = []
    for i, (t, a, b, *lp) in enumerate(words):
        if i:
            out.append({"text": " ", "start": a, "end": a, "type": "spacing"})
        out.append({"text": t, "start": a, "end": b, "type": "word", **({"logprob": lp[0]} if lp else {})})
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


async def test_every_session_waits_for_its_words_scores(monkeypatch):
    """Item 264: every session's words carry their logprobs (the second listen's too, where "Tap for sound" was
    heard), so each waits for its final commit's timings, as a wake's first listen did."""
    monkeypatch.setattr(elevenlabs, "STAMPS_WAIT_S", 3.0)          # it ends on the timings, not the wait
    tr, _, _ = await asyncio.wait_for(run(monkeypatch, [(2, commit("Pause.")),
                                                        (2, stamps(("Pause.", 0.1, 0.4, -0.05)))]), 1.5)
    assert tr.text == "Pause." and tr.words_end_s == pytest.approx(0.4)
    assert tr.words == [Word("Pause.", -0.05)]
    monkeypatch.setattr(elevenlabs, "STAMPS_WAIT_S", 0.1)          # none come: it ends soon without them
    tr, _, _ = await asyncio.wait_for(run(monkeypatch, [(2, commit("Pause."))]), 1.5)
    assert tr.text == "Pause." and tr.words_end_s is None and tr.words == []


async def test_the_words_of_every_commit_keep_their_scores(monkeypatch, caplog):
    """The log has each commit's logprobs and their mean, never the words. A cut-off commit's own timings score
    its words (agy on #213: a garbled "Turn on the-" counts), though they never say where the words ended."""
    caplog.set_level("INFO", logger="homespeak.voice.speech.elevenlabs")
    tr, _, _ = await run(monkeypatch, [(1, commit("Tap for sound.")),
                                       (1, stamps(("Tap", 0.1, 0.3, -2.4), ("for", 0.4, 0.6, -0.9),
                                                  ("sound.", 0.6, 1.0, -0.3)))])
    assert [(w.text, w.logprob) for w in tr.words] == [("Tap", -2.4), ("for", -0.9), ("sound.", -0.3)]
    lines = [r.getMessage() for r in caplog.records if r.name.endswith("elevenlabs")]
    assert lines == ["scribe: a commit of 3 words, logprobs -2.40 -0.90 -0.30, mean -1.20"]
    tr, _, _ = await run(monkeypatch, [(1, commit("S-")), (1, stamps(("S-", 0.1, 0.2, -3.0))),
                                       (4, commit("stop the sound.")),
                                       (4, stamps(("stop", 0.9, 1.1, -0.2), ("the", 1.1, 1.2, -0.1),
                                                  ("sound.", 1.2, 1.6)))])
    assert tr.text == "S- stop the sound." and tr.words_end_s == pytest.approx(1.6)
    assert tr.words == [Word("S-", -3.0), Word("stop", -0.2), Word("the", -0.1), Word("sound.", None)]
    assert [r.getMessage() for r in caplog.records][-2:] == [
        "scribe: a commit of 1 words, logprobs -3.00, mean -3.00",
        "scribe: a commit of 3 words, logprobs -0.20 -0.10, mean -0.15"]
    assert not any("sound" in r.getMessage() or "Tap" in r.getMessage() for r in caplog.records)


async def test_a_cut_off_commit_never_takes_the_next_commits_timings(monkeypatch):
    """agy on #213: "Stop-" is still waiting for timings when "Stop."'s come, before its commit. They are
    "Stop."'s: the words' end is found at once, with no wait."""
    monkeypatch.setattr(elevenlabs, "STAMPS_WAIT_S", 3.0)
    tr, _, _ = await asyncio.wait_for(run(monkeypatch, [(1, commit("Stop-")), (3, stamps(("Stop.", 0.4, 1.2, -0.1))),
                                                        (3, commit("Stop."))]), 1.5)
    assert tr.text == "Stop- Stop." and tr.words_end_s == pytest.approx(1.2) and tr.words == [Word("Stop.", -0.1)]


async def test_timings_that_come_before_their_commit_still_count(monkeypatch):
    monkeypatch.setattr(elevenlabs, "STAMPS_WAIT_S", 3.0)
    tr, _, _ = await asyncio.wait_for(run(monkeypatch, [(2, stamps(("Stop.", 0.1, 0.4, -0.2))),
                                                        (2, commit("Stop."))]), 1.5)
    assert tr.text == "Stop." and tr.words_end_s == pytest.approx(0.4) and tr.words == [Word("Stop.", -0.2)]


@pytest.mark.parametrize("stamped,same", [
    ({"text": "Turn on the-"}, True), ({"text": "Turn on the- (noise)", "words": [
        {"text": "Turn", "type": "word"}, {"text": "on", "type": "word"}, {"text": "the-", "type": "word"}]}, True),
    ({"text": "Turn on the lamp."}, False), ({"text": "Turn on-"}, False)])
def test_a_cut_off_commit_matches_only_its_own_cut_off_timings(stamped, same):
    """agy on #213: by its text or its words' own tokens, as for a whole commit."""
    assert elevenlabs._same_cut(stamped, "Turn on the-") is same


def test_scored_words_skip_spacing_and_bad_scores():
    d = {"words": [{"text": "Stop", "type": "word", "logprob": -0.1}, {"text": " ", "type": "spacing"},
                   {"text": "the", "type": "word", "logprob": True}, {"text": "(noise)", "type": "audio_event"},
                   {"text": "sound", "type": "word", "logprob": float("nan")}, {"text": ".", "type": "word"},
                   {"text": "now", "type": "word", "logprob": float("-inf")},
                   "junk"]}
    assert elevenlabs._scored(d) == [Word("Stop", -0.1), Word("the", None), Word("sound", None), Word("now", None)]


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
    assert "include_timestamps=true" in seen["url"]                 # every session, for the words' scores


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


def test_the_scored_words_of_a_message_with_the_wake_word_taken_off():
    from homespeak.voice.speech.base import words_of
    words = [Word("Hey", -0.1), Word("Jarvis,", -0.3), Word("tap", -2.3), Word("for", -0.9), Word("sound.", -0.4)]
    assert words_of(words, "tap for sound.") == words[2:]
    assert words_of(words, "") == []
    assert words_of(words[:2], "Stop the sound and the music") == words[:2]     # fewer words than the text: all
    # agy on #213: Scribe may split a word ("Don" "'t") or write another apostrophe than the text: nothing is lost
    split = [Word("Don", -2.4), Word("'t", -0.1), Word("stop", -0.1), Word("the", -0.1), Word("sound.", -0.1)]
    assert words_of(split, "Don't stop the sound.") == split
    assert words_of(split, "Don\u2019t stop the sound.") == split


@pytest.mark.parametrize("scores,weak,low", [
    ([-0.1, -0.2, -0.3], False, []),
    ([-0.1, -1.4, -0.1], True, ["w1"]),               # one word under -1.0
    ([-0.8, -0.8, -0.8], True, []),                   # none under -1.0, the mean under -0.7
    ([None, None], False, []),                        # no scores: nothing is known
    ([], False, [])])
def test_unsure_by_the_word_and_the_mean(scores, weak, low):
    from homespeak.voice.speech.base import unsure
    u = unsure([Word(f"w{i}", lp) for i, lp in enumerate(scores)])
    assert u.weak is weak and u.words == low


def test_the_floors_come_from_the_stt_block():
    from homespeak.voice.brains.factory import make_stt
    stt = make_stt({"vendor": "elevenlabs", "unsure_word_logprob": -2.0, "unsure_mean_logprob": -1.5})
    assert (stt.unsure_word_logprob, stt.unsure_mean_logprob) == (-2.0, -1.5)
    stt = make_stt({"vendor": "elevenlabs"})
    assert (stt.unsure_word_logprob, stt.unsure_mean_logprob) == (-1.0, -0.7)


def test_the_hearing_note():
    from homespeak.voice.brains.chain import hearing_note
    from homespeak.voice.speech.base import Unsure
    assert hearing_note(Unsure(-0.2, [], False), "Top.") == ""
    assert hearing_note(Unsure(-0.8, [], True)) == "[Speech recognition was unsure of this message, so it may be misheard.]"
    assert hearing_note(Unsure(-1.2, ["Tap", "for"], True)) == (
        '[Speech recognition was unsure of this message, so it may be misheard; least sure of: "Tap", "for".]')


async def test_a_sessions_own_keyterms_go_first(monkeypatch):
    """#224: an alert turn's timer words ride on the session, before the configured keyterms, each once."""
    ws = FakeWS([(1, commit("Add a minute."))])
    urls = []

    class Session(FakeSession):
        def ws_connect(self, url, **kw):
            urls.append(url)
            return self.ws
    monkeypatch.setattr(elevenlabs, "_key", lambda: "k")
    monkeypatch.setattr(elevenlabs.aiohttp, "ClientSession", lambda: Session(ws))

    async def on_partial(t):
        pass
    stt = elevenlabs.ScribeRealtimeSTT(keyterms=["ocean noise", "Minute"])
    tr = await asyncio.wait_for(stt.transcribe(audio(3), on_partial, keyterms=["add a minute", "minute"]), 5)
    assert tr.text == "Add a minute."
    from urllib.parse import parse_qs, urlparse
    assert parse_qs(urlparse(urls[0]).query)["keyterms"] == ["add a minute", "minute", "ocean noise"]


@pytest.mark.parametrize("mt,transient", [("quota_exceeded", False), ("rate_limited", False), ("auth_error", False),
                                          ("insufficient_audio_activity", True)])
async def test_scribes_error_messages_raise(monkeypatch, mt, transient):
    """#34: each of Scribe's error messages comes before it closes the socket, and only some end in "error"; a
    fallback hears the turn instead, and only a session's own error keeps the next turn on Scribe."""
    with pytest.raises(elevenlabs.ScribeFailed) as e:
        await run(monkeypatch, [(1, {"message_type": mt, "error": "nope"})], chunks=3)
    assert mt in str(e.value) and e.value.transient is transient


async def test_a_socket_closed_before_any_words_raises(monkeypatch):
    class Closes(FakeWS):
        async def _gen(self):
            yield SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps({"message_type": "session_started"}))
            yield SimpleNamespace(type=aiohttp.WSMsgType.CLOSE, data=None)
    monkeypatch.setattr(elevenlabs, "_key", lambda: "k")
    monkeypatch.setattr(elevenlabs.aiohttp, "ClientSession", lambda: FakeSession(Closes([])))
    with pytest.raises(elevenlabs.ScribeFailed, match="closed before the words"):
        await elevenlabs.ScribeRealtimeSTT().transcribe(audio(3), lambda t: asyncio.sleep(0))


async def test_no_message_at_all_raises(monkeypatch):
    monkeypatch.setattr(elevenlabs, "FINAL_COMMIT_S", 0.1)
    with pytest.raises(elevenlabs.ScribeFailed, match="no answer"):
        await run(monkeypatch, [], chunks=3)


async def test_a_failed_send_raises(monkeypatch):
    """agy on #231: the audio pump failing on a dropped socket is Scribe failing, not an empty transcript."""
    class Drops(FakeWS):
        async def send_json(self, m):
            if self.sent:
                raise ConnectionResetError("gone")
            await super().send_json(m)
    monkeypatch.setattr(elevenlabs, "_key", lambda: "k")
    monkeypatch.setattr(elevenlabs, "FINAL_COMMIT_S", 0.1)
    monkeypatch.setattr(elevenlabs.aiohttp, "ClientSession",
                        lambda: FakeSession(Drops([(0, {"message_type": "session_started"})])))
    with pytest.raises(elevenlabs.ScribeFailed, match="sending the audio failed"):
        await asyncio.wait_for(elevenlabs.ScribeRealtimeSTT().transcribe(audio(5), lambda t: asyncio.sleep(0)), 5)
