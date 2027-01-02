# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Chain brain: speech-to-text, then an LLM with tools, then text-to-speech as the sentences come.

Speech (D93): the first sentence goes to the TTS on its own, so the reply starts as soon as it can; each later
request takes every sentence that is ready by then, so a reply is a few longer requests rather than one per
sentence (it waits while more than KEEP_AHEAD_S of audio is left to play). Each request carries what was already said (previous_text) and the text the model has written past it
so far (next_text), for a TTS that takes them (ElevenLabs), so the intonation runs on across requests. Audio is
fetched as fast as the TTS sends it, not as fast as the device plays it, so the next request starts while the
last one is still playing; and it goes out in whole 20 ms frames, so the framing pads only the reply's last one."""
from __future__ import annotations

import asyncio
import bisect
import logging
import math
import time
from typing import Any, Callable

from ..protocol import FRAME_BYTES
from ..speech.base import (STT, TTS, UNSURE_MEAN_LOGPROB, UNSURE_WORD_LOGPROB, Transcript, Unsure, Word, tokens,
                           tts_usage, unsure, words_of)
from .base import (LeadStrip, TagStrip, Turn, TurnEvent, WorkingCue, quiet_round, run_tool_calls, split_sentences,
                   strip_tags)
from .llm import LLM

log = logging.getLogger(__name__)

MAX_ROUNDS = 5
# The last round runs with tools off and this note on the system prompt, so a request that needs more steps than
# MAX_ROUNDS still ends with something spoken (#56): what was found, and what wasn't done.
LAST_ROUND_NOTE = ("[This is your last step for this request: no more tools can run now. Answer the user from what "
                   "the tools returned so far, and say briefly what you could not finish.]")
# The next TTS request waits, gathering the sentences the model writes meanwhile into one, until less than this
# much fetched audio is left to play (or the reply is all written). Well above a TTS's time to first audio
# (~200 ms, spikes to ~800 ms), so the device doesn't run dry waiting for it.
KEEP_AHEAD_S = 1.0
# A first commit whose words ended this soon into the audio is the wake word's end coming through the pre-roll
# margin, however Scribe spells it: Piper's "Hey Jarvis" came back as "Yes.", "This." and "Brown." when the speaker
# paused before the request (Dec 26 2026). The STT's audio starts PREROLL_MARGIN_FRAMES (300 ms) before the
# detection, which comes after the wake word ends, so its end lies inside the first 300 ms; this allows Scribe's
# word timings some slack. A short request said with no pause that ends inside it waits for the second listen,
# then is the request. Only on a wake's first exchange with a pre-roll (Turn.wake_lead).
WAKE_TAIL_S = 0.45
# The second listen starts this long after the first words' end (Scribe's word timings), with the audio from there
# heard again: the first STT reads on past its commit point (a burst of the audio queued while it connected, then
# live) until its commit comes back, so where it stopped can be inside the request (item 264: "stop the sound" after
# a 1 s pause lost its "s" and came back as "Tap for sound"). Scribe commits only after its silence_s (0.5 s) of
# silence, so this point is in that silence: the wake word's end is not heard twice, the request's first sound is
# (half the STT's silence_s when that is set below 0.5 s).
# Without word timings the second listen goes on from where the first stopped, as before.
REWIND_S = 0.25
# A first commit inside the wake's time that is only these words, heard surely, is a request said straight after
# the wake word, not the wake word's end ("Stop.", item 264): the second listen still runs, for the rest of it
# ("... the sound"), and what it hears is joined on. The wake word's end came back as "Yes.", "This.", "Brown.",
# "Top." (Dec 26-27 2026), never one of these.
COMMAND_WORDS = frozenset({"stop", "pause", "cancel", "quiet", "silence", "enough", "snooze", "dismiss", "resume",
                           "unpause", "skip", "next", "previous", "louder", "softer", "quieter", "mute", "unmute"})


def hearing_note(u: Unsure, dropped: str = "") -> str:
    """For the model, before a message the STT was unsure of (item 264): that it may be misheard, the words it was
    least sure of, and the first words taken as the wake word's end, which may have been part of the request."""
    if not u.weak:
        return ""
    note = "[Speech recognition was unsure of this message, so it may be misheard"
    if u.words:
        note += "; least sure of: " + ", ".join(f'"{w}"' for w in u.words)
    if dropped:
        note += f'; just before it, it heard "{dropped}", taken as the end of the wake word'
    return note + ".]"
# Spoken if the last round still gives no words (the model asked for tools anyway, or said nothing).
OUT_OF_STEPS = "Sorry, that took more steps than I can do at once, so I couldn't finish it."
# Said in the agent's voice when a tool round is slow and the model said nothing before it (#59), or when nothing
# is said by WORKING_CUE_S after the end of speech (#31). Spoken only: it is not part of the reply's text or the
# history. At night the hub plays the soft "working on it" cue in its place (sounds/cue.py, D115).
FILLER = "One moment."


class Filler(str):
    """A speech queue item that is the slow-tool filler: its audio is marked so the turn log keeps first_audio
    for the answer."""


class Foreign(str):
    """A speech queue item in another language (#36, say_translation's `speak_in`): spoken in a request of its own
    with the language set, by a voice that takes it (language_tts), and kept out of the English requests'
    previous_text."""

    language: str = ""


def foreign(text: str, language: str) -> Foreign:
    f = Foreign(text)
    f.language = language
    return f


def language_tts(tts: Any) -> Any:
    """The voice a line in another language is spoken with: the agent's if it takes a language (ElevenLabs), else
    its fallback if that does (a Fish persona voice falls back to the brain's ElevenLabs one), else the agent's as
    it is."""
    if getattr(tts, "takes_language", False):
        return tts
    fb = getattr(tts, "fallback", None)
    return fb if getattr(fb, "takes_language", False) else tts


def take_speak_in(result: Any) -> tuple[dict[str, Any], dict[str, str] | None]:
    """A tool result with `speak_in` (say_translation): what the model is told instead (the line was spoken and
    shown, so it says nothing more), and the line {text, language, show}. Any other result as it is, and None."""
    if not isinstance(result, dict) or not isinstance(result.get("speak_in"), dict):
        return result, None
    line = result["speak_in"]
    text = str(line.get("text") or "").strip()
    if not text:
        return result, None
    from ..tools.translate import SPOKEN
    told = {k: v for k, v in result.items() if k != "speak_in"}
    told["say"] = SPOKEN.format(language=line.get("label") or "the other language")
    told["spoken"] = True
    return told, {"text": text, "language": str(line.get("language") or ""), "show": str(line.get("show") or text)}


class _Resumable:
    """The turn's audio, readable again after an STT stopped reading it: an STT cancels its sender when it commits,
    which would close the turn's audio generator. Each frames() continues where the last one stopped, or, given
    `from_s`, from that point of the audio already read: the frames read are kept for that (32 kB/s)."""

    def __init__(self, source):
        self._it = source.__aiter__()
        self._next: asyncio.Future | None = None
        self.ended = False           # the turn's audio has run out: a frames() hears only what is kept
        self._read_at: list[float] = []      # monotonic time each frame was read
        self._read_bytes: list[int] = []     # the audio read by then, in bytes
        self._kept: list[bytes] = []         # every frame read, in order
        self._pos = 0                        # the next frame to give out: kept ones first, then the source's

    async def frames(self, from_s: float | None = None):
        """The audio from where the last reader stopped. `from_s` (s into the audio) starts earlier, at the frame
        holding that point, giving again what was read since; never later than where the last reader stopped."""
        if from_s is not None:
            self._pos = min(self._pos, bisect.bisect_right(self._read_bytes, max(0, int(from_s * BYTES_PER_S))))
        while True:
            if self._pos < len(self._kept):
                self._pos += 1
                yield self._kept[self._pos - 1]
                continue
            if self._next is None:
                self._next = asyncio.ensure_future(self._it.__anext__())
            try:
                f = await asyncio.shield(self._next)
            except StopAsyncIteration:
                self.ended = True
                return
            self._next = None
            self._read_at.append(time.monotonic())
            self._read_bytes.append((self._read_bytes[-1] if self._read_bytes else 0) + len(f))
            self._kept.append(f)
            self._pos += 1
            yield f

    @property
    def read_s(self) -> float:
        """How far into the audio (s) the frames given out so far reach."""
        return (self._read_bytes[self._pos - 1] if self._pos else 0) / BYTES_PER_S

    def heard_by(self, t: float) -> float:
        """How far into the audio (s) the frames read by monotonic time `t` reach: where speech an STT timed at `t`
        ended in the audio itself. Frames queued while the STT connected are read in a burst, so the wall clock
        alone would put a request said straight after the wake word inside the wake's time (agy on #209)."""
        i = bisect.bisect_right(self._read_at, t)
        return (self._read_bytes[i - 1] if i else 0) / BYTES_PER_S

    def close(self) -> None:
        self._kept.clear()                   # nothing reads it again
        self._pos = 0
        if self._next is not None:
            nxt, self._next = self._next, None
            nxt.add_done_callback(lambda t: t.cancelled() or t.exception())   # retrieved: no warning
            nxt.cancel()


BYTES_PER_S = 16000 * 2           # the turn's audio: 16 kHz mono PCM16


class ChainBrain:
    kind = "chain"

    def __init__(self, name: str, system_prompt: str, llm: LLM, stt: STT | None, tts: TTS | None):
        self.name = name
        self.system_prompt = system_prompt
        self.llm = llm
        self.stt = stt
        self.tts = tts

    @property
    def models(self) -> dict[str, str]:
        return {"llm": self.llm.model, "stt": getattr(self.stt, "name", ""), "tts": getattr(self.tts, "name", "")}

    @property
    def partials(self) -> bool:
        """Its STT streams partial transcripts while words are heard."""
        return bool(getattr(self.stt, "partials", False))

    async def run_turn(self, turn: Turn) -> list[dict[str, Any]]:
        # ---- hear
        t_heard = time.monotonic()           # a text turn's "end of speech": when it came
        note = ""                            # how sure the STT was, for the model (hearing_note)
        if turn.text is not None:
            text = turn.text.strip()
            await turn.emit(TurnEvent("heard_final", {"text": text}))
        else:
            if self.stt is None or turn.audio_in is None:
                raise RuntimeError("chain brain needs an STT and audio, or text")

            async def partial(t: str) -> None:
                await turn.emit(TurnEvent("heard_partial", {"text": t}))

            meters: list[dict[str, Any]] = []      # each STT session's meter, logged after heard_final
            audio = _Resumable(turn.audio_in) if turn.clean_text is not None else None
            try:
                tr = await self._transcribe(meters, audio.frames() if audio else turn.audio_in, partial,
                                            timings=audio is not None and turn.wake_lead, keyterms=turn.keyterms)
                text = tr.text
                dropped = ""                     # the first words, taken as the wake word's end
                if audio is not None:
                    text = turn.clean_text(text)
                    # where the words ended in the audio: the STT's word timings, else the frames read by its end
                    # of speech (an energy VAD, which a noisy room keeps calling speech: Dec 26 2026, #209 never
                    # listened again on the Satellite1)
                    at_s = tr.words_end_s if tr.words_end_s is not None else (
                        audio.heard_by(tr.end_of_speech) if tr.end_of_speech is not None else None)
                    tail = bool(text) and turn.wake_lead and at_s is not None and at_s < WAKE_TAIL_S
                    if text and turn.wake_lead:
                        log.info("%s: the first words (%d characters) end %s s into the audio%s", turn.device.name,
                                 len(text), "?" if at_s is None else f"{at_s:.2f}",
                                 ", inside the wake word's time" if tail else "")
                    # a second listen starts just after the first words, not where the first STT stopped reading:
                    # it read on past its commit point until the commit came back, and that audio would be lost
                    # (item 264, "stop the sound" after a 1 s pause came back as "Tap for sound", its "s" read by
                    # the first STT). The audio read is kept, so it can run on that even when the audio has ended.
                    rewind = self._rewind(tr)
                    heard_again = rewind is not None and rewind < audio.read_s
                    if (tail or not text) and tr.text.strip() and not turn.cancelled.is_set() and \
                            (not audio.ended or heard_again):
                        # only the wake word ("Hey Jarvis." and a pause, or its end heard as a word inside the
                        # wake's own time): what comes next is the request
                        first = text
                        await turn.emit(TurnEvent("listen_again", {}))     # the hub's no-words cap starts over
                        first_tr = tr
                        if heard_again:
                            log.info("%s: listening again from %.2f s into the audio (%.2f s heard again)",
                                     turn.device.name, rewind, audio.read_s - rewind)
                        tr = await self._transcribe(meters, audio.frames(from_s=rewind), partial,
                                                    keyterms=turn.keyterms)
                        text = turn.clean_text(tr.text)
                        if tail and not tr.text.strip():
                            # nothing more was said: it was a short request after all ("Hey Jarvis, yes"); its
                            # end of speech is now, not before the wait (the working cue counts from it)
                            tr, text = Transcript(first, words=words_of(first_tr.words, first)), first
                        elif tail and self._command(first, first_tr):
                            # "Stop." said straight after the wake word, then "the sound": one request (item 264)
                            log.info("%s: the first words are a command, not the wake word's end: kept",
                                     turn.device.name)
                            words = words_of(first_tr.words, first)
                            if tokens(text):             # not "(noise)", which would hide a bare "stop"
                                words += words_of(tr.words, text)
                                text = f"{first} {text}"
                            else:
                                text = first
                            tr = Transcript(text, end_of_speech=tr.end_of_speech, words_end_s=tr.words_end_s,
                                            words=words)
                        elif tail:
                            dropped = first
                t_heard = tr.end_of_speech or time.monotonic()
                await turn.emit(TurnEvent("end_of_speech", {}, t=t_heard))
                await turn.emit(TurnEvent("heard_final", {"text": text}))
                note = await self._scores(turn, tr, text, dropped)
            finally:
                if audio is not None:
                    audio.close()                # also on an STT error or a cancelled turn
                for m in meters:
                    try:
                        await turn.emit(TurnEvent("stt_usage", m))
                    except Exception:  # noqa: BLE001 - the meter never fails the turn
                        pass
        if not text or turn.cancelled.is_set():
            await turn.emit(TurnEvent("reply_done", {"empty": True}))
            return []
        turn.conversation.user_text = text

        # ---- think and speak
        heard = f"{note}\n{text}" if note else text
        user_text = f"{turn.context}\n\n{heard}" if turn.context else heard
        added: list[dict[str, Any]] = [{"role": "user", "text": text}]
        messages = list(turn.history) + [{"role": "user", "text": user_text}]
        tools = turn.tools.for_brain(self.name)
        speech_q: asyncio.Queue[str | None] = asyncio.Queue()
        # Audio tags (D96) go to a voice that performs them and nowhere else: what is shown, kept in the history and
        # logged (round_text) never has them, and a voice that would say them aloud gets the text without them.
        tags = bool(getattr(self.tts, "tags", False))
        spoken = (lambda t: t) if tags else strip_tags
        pending = {"text": ""}               # what the model has written past the last whole sentence (next_text)
        speaker = (asyncio.create_task(self._speak(turn, speech_q, lambda: spoken(pending["text"])))
                   if (turn.speak and self.tts) else None)
        reply_parts: list[str] = []
        quiet = False

        async def working() -> None:
            if speaker is not None:
                await speech_q.put(Filler(FILLER))

        cue = WorkingCue(turn, working)
        cue.start(t_heard)
        try:
            for rnd in range(MAX_ROUNDS):
                if turn.cancelled.is_set():
                    break
                last = rnd == MAX_ROUNDS - 1 and bool(tools)
                await turn.emit(TurnEvent("llm_request", {"model": self.llm.model, "messages": len(messages),
                                                          **({"last_round": True} if last else {})}))
                buf, round_text, calls, usage = "", "", [], {}
                lead, shown = LeadStrip(), TagStrip()
                # the reply text so far ends a part (an earlier round's text, a translation's line): the screen
                # joins the deltas as they come, so this round's first one starts with a space
                sep = {"pending": bool(reply_parts)}

                def delta(t: str) -> str:
                    if sep["pending"] and t:
                        sep["pending"] = False
                        return " " + t
                    return t
                prompt = turn.system_prompt if turn.system_prompt is not None else self.system_prompt
                # the tools stay in the request (a history holding tool calls needs them) but none may be called
                extra: dict[str, Any] = {"tool_choice": "none"} if last else {}
                if last:
                    prompt = f"{prompt}\n\n{LAST_ROUND_NOTE}"
                async for ev in self.llm.stream(prompt, messages, tools, **extra):
                    if turn.cancelled.is_set():
                        break
                    if ev.kind == "text":
                        text = lead.feed(ev.text)
                        if not text:
                            continue
                        buf += text
                        if speaker is None and spoken(text).strip():
                            cue.said()           # nothing is spoken: the words shown are the answer
                        text = shown.feed(text)
                        if text:
                            round_text += text
                            await turn.emit(TurnEvent("reply_text", {"delta": delta(text)}))
                        sentences, buf = split_sentences(buf)
                        pending["text"] = buf
                        for s in sentences:
                            if spoken(s):
                                cue.said()       # speech is on its way: no "one moment" in front of it
                                await speech_q.put(spoken(s))
                    elif ev.kind == "tool_call":
                        calls.append(ev.tool_call)
                    elif ev.kind == "done":
                        usage = ev.usage
                rest = lead.flush()
                buf += rest
                rest = shown.feed(rest) + shown.flush()
                if rest:
                    round_text += rest
                    await turn.emit(TurnEvent("reply_text", {"delta": delta(rest)}))
                pending["text"] = ""
                if spoken(buf.strip()):
                    cue.said()
                    await speech_q.put(spoken(buf.strip()))
                if last and calls:
                    calls = []      # a vendor that ignored tool_choice: nothing runs past the last round
                if last and not round_text.strip() and not turn.cancelled.is_set():
                    round_text = OUT_OF_STEPS
                    await turn.emit(TurnEvent("reply_text", {"delta": delta(round_text)}))
                    cue.said()
                    await speech_q.put(round_text)
                await turn.emit(TurnEvent("llm_response", {"text": round_text, "tool_calls": calls,
                                                           "usage": usage}))
                if round_text:
                    reply_parts.append(round_text.strip())
                assistant = {"role": "assistant", "text": round_text, "tool_calls": calls}
                messages.append(assistant)
                added.append(assistant)
                if not calls:
                    break
                async def filler(said=bool(round_text.strip())) -> None:
                    if speaker is not None and not said:      # nothing said before the tools: say we're on it
                        await speech_q.put(Filler(FILLER))

                results = []
                for c, rec in await run_tool_calls(turn, calls, {t.name for t in tools}, on_slow=filler):
                    results.append(rec.result)
                    result, line = take_speak_in(rec.result)
                    if line is not None and not turn.cancelled.is_set():
                        # a translation (#36): both languages in the reply (the screen shows it), the translated
                        # line spoken in its own language
                        shown = (" " if reply_parts else "") + line["show"]
                        await turn.emit(TurnEvent("reply_text", {"delta": shown}))
                        reply_parts.append(line["show"])
                        cue.said()                   # answered already: no "one moment" after it (#31)
                        if speaker is not None:
                            await speech_q.put(foreign(line["text"], line["language"]))
                    tm = {"role": "tool", "id": c["id"], "name": c["name"], "result": result}
                    messages.append(tm)
                    added.append(tm)
                if quiet_round(results) and len(results) == len(calls):
                    quiet = True
                    break
        finally:
            await cue.stop()
            await speech_q.put(None)
            if speaker:
                if turn.cancelled.is_set():
                    speaker.cancel()
                try:
                    await speaker
                except asyncio.CancelledError:
                    pass
        await turn.emit(TurnEvent("reply_done", {"text": " ".join(reply_parts), **({"quiet": True} if quiet else {})}))
        return added

    def _floors(self) -> tuple[float, float]:
        return (float(getattr(self.stt, "unsure_word_logprob", UNSURE_WORD_LOGPROB)),
                float(getattr(self.stt, "unsure_mean_logprob", UNSURE_MEAN_LOGPROB)))

    def _command(self, first: str, tr: Transcript) -> bool:
        """The first words are only command words ("Stop.", "Pause, pause"), heard surely: with no scores (the
        timings never came) nothing says it wasn't the wake word's end misheard, so it stays the tail."""
        t = tokens(first)
        if not t or len(t) > 3 or not all(w in COMMAND_WORDS for w in t):
            return False
        words = words_of(tr.words, first)
        return bool(words) and all(w.logprob is not None for w in words) and not unsure(words, *self._floors()).weak

    async def _scores(self, turn: Turn, tr: Transcript, text: str, dropped: str) -> str:
        """How sure the STT was of the words the model gets: into the turn log (the words and their logprobs, with
        the transcript's other text), and the note the model reads before them when they are weak, only in an
        exchange someone started (Turn.woken): in a follow-up window or an alert's open mic, noise heard as a word
        would be answered, and that answer would open another window (agy on #213)."""
        words: list[Word] = words_of(tr.words, text) if text else []
        u = unsure(words, *self._floors())
        if words or dropped:
            await turn.emit(TurnEvent("heard_scores", {
                "words": [[w.text, None if w.logprob is None else round(w.logprob, 3)] for w in words],
                "mean": None if u.mean is None else round(u.mean, 3), "unsure": u.words, "weak": u.weak,
                **({"dropped": dropped} if dropped else {})}))
        if not u.weak:
            return ""
        log.info("%s: the words heard are unsure (mean %s, %d under the floor)%s", turn.device.name,
                 "?" if u.mean is None else f"{u.mean:.2f}", len(u.words),
                 ": the model is told" if turn.woken else "")
        return hearing_note(u, dropped) if turn.woken else ""

    def _rewind(self, tr: Transcript) -> float | None:
        """Where a second listen starts (s into the audio): REWIND_S after the first words' end by the STT's word
        timings (at most half the silence its VAD commits after), or None without timings."""
        end = tr.words_end_s
        if not isinstance(end, (int, float)) or isinstance(end, bool) or not math.isfinite(end):
            return None
        quiet = getattr(self.stt, "silence_s", None)
        after = REWIND_S
        if isinstance(quiet, (int, float)) and not isinstance(quiet, bool) and math.isfinite(quiet) and quiet > 0:
            after = min(REWIND_S, quiet / 2)
        return max(0.0, end) + after

    async def _transcribe(self, meters: list[dict[str, Any]], frames, partial, timings: bool = False,
                          keyterms: list[str] | None = None):
        """One speech to text session, metered into `meters`: the seconds of audio it read (what it sent) and
        whether a keyterm list was set (the premium is on all of it), for the turn's cost (turnlog/cost.py).
        `keyterms`: the turn's own (Turn.keyterms), for an STT that takes them."""
        own = bool(keyterms) and getattr(self.stt, "takes_keyterms", False)
        m = {"model": getattr(self.stt, "name", ""), "seconds": 0.0,
             "keyterms": own or bool(getattr(self.stt, "keyterms", None))}
        meters.append(m)

        async def counted():
            try:
                async for f in frames:
                    m["seconds"] = round(m["seconds"] + len(f) / BYTES_PER_S, 3)
                    yield f
            finally:                     # the STT stopped reading: the source closes now, as it did without this
                aclose = getattr(frames, "aclose", None)
                if aclose is not None:
                    await aclose()
        kw: dict[str, Any] = {"keyterms": keyterms} if own else {}
        if timings and getattr(self.stt, "word_timings", False):
            tr = await self.stt.transcribe(counted(), partial, timings=True, **kw)
        else:
            tr = await self.stt.transcribe(counted(), partial, **kw)
        # the engine that heard it, where a fallback could have (speech/fallback.py, #34): the turn log's meter
        # names it and why Scribe didn't, and the cost prices that engine (the local one is free)
        engine = getattr(tr, "engine", "")
        if isinstance(engine, str) and engine:
            m["model"] = engine
            if getattr(tr, "fallback", ""):
                m["fallback"] = tr.fallback
                m["keyterms"] = False        # the local engine takes none, so no premium
        return tr

    async def _speak(self, turn: Turn, q: asyncio.Queue, upcoming: Callable[[], str]) -> None:
        """Play what _fetch gets as it comes (the hub paces it to the device)."""
        audio: asyncio.Queue[tuple[bytes, dict] | None] = asyncio.Queue()
        fetcher = asyncio.create_task(self._fetch(turn, q, audio, upcoming))
        try:
            while True:
                item = await audio.get()
                if item is None or turn.cancelled.is_set():
                    break
                await turn.emit(TurnEvent("reply_audio", item[1], audio=item[0]))
            if not turn.cancelled.is_set():
                await fetcher                # a TTS failure fails the turn, as before
        finally:
            fetcher.cancel()

    async def _fetch(self, turn: Turn, q: asyncio.Queue, audio: asyncio.Queue, upcoming: Callable[[], str]) -> None:
        """One TTS request at a time: the sentences ready when it starts (a filler always alone), with what was
        said before them and what the model has written after them so far. Its audio goes out in whole 20 ms
        frames (a chunk's odd end waits for the next chunk), so the hub's framing pads only a request's last one,
        which falls in the clip's own trailing silence, not the middle of a word."""
        said, ended, held = "", False, None
        context = bool(getattr(self.tts, "takes_context", False))
        clock = {"start": 0.0, "samples": 0}

        def left() -> float:                 # seconds of fetched audio not yet played, if it plays as it comes
            return clock["start"] + clock["samples"] / 16000 - time.monotonic() if clock["start"] else 0.0

        def take(item) -> bool:              # False: the item ends this request's text (the end, or a filler)
            nonlocal ended, held
            if item is None:
                ended = True
                return False
            if isinstance(item, (Filler, Foreign)) or isinstance(parts[0], (Filler, Foreign)):
                held = item
                return False
            parts.append(item)
            return True

        try:
            while not ended:
                s = held if held is not None else await q.get()
                held = None
                if s is None:
                    return
                parts = [s]
                while True:
                    if not all(take(q.get_nowait()) for _ in range(q.qsize())):
                        break
                    wait = left() - KEEP_AHEAD_S
                    if wait <= 0:
                        break
                    try:
                        nxt = await asyncio.wait_for(q.get(), wait)
                    except asyncio.TimeoutError:
                        break
                    if not take(nxt):
                        break
                filler = isinstance(s, Filler)
                if filler and turn.cue_pcm is not None:
                    # night: the hub's soft cue, at once, with no speech fetched for it (D115)
                    if turn.cue_pcm:
                        if not clock["start"] or left() <= 0:
                            clock["start"], clock["samples"] = time.monotonic(), 0
                        clock["samples"] += len(turn.cue_pcm) // 2
                        audio.put_nowait((turn.cue_pcm, {"filler": True, "filler_start": True}))
                    continue
                other = isinstance(s, Foreign)
                text = " ".join(str(p) for p in parts)
                kw: dict[str, str] = {}
                tts = self.tts
                if other:
                    tts = language_tts(self.tts)
                    if getattr(tts, "takes_language", False):
                        kw = {"language": s.language}
                elif context and not filler:
                    kw = {"previous_text": said, "next_text": "" if ended else _whole_words(upcoming())}
                # the hub swaps a filler for one soft cue at night: filler_start marks where it goes (D115)
                data = {"filler": True, "filler_start": True} if filler else {}
                carry = b""
                meter: dict[str, str] = {}
                if getattr(tts, "takes_meter", False):
                    kw = {**kw, "meter": meter}         # which voice spoke (a Fish voice may fall back)
                try:
                    async for pcm in tts.synthesize(text, **kw):
                        if turn.cancelled.is_set():
                            return
                        if not clock["start"] or left() <= 0:      # playing from now (the first audio, or a gap)
                            clock["start"], clock["samples"] = time.monotonic(), 0
                        clock["samples"] += len(pcm) // 2
                        pcm = carry + pcm
                        cut = len(pcm) - len(pcm) % FRAME_BYTES
                        carry = pcm[cut:]
                        if cut:
                            audio.put_nowait((pcm[:cut], data))
                            data = {"filler": True} if filler else data   # filler_start on its first chunk only
                finally:                                # billed once sent, whether or not it all played
                    try:
                        await turn.emit(TurnEvent("tts_usage", tts_usage(tts, text, kw.get("language"),
                                                                         meter.get("model"),
                                                                         meter.get("fallback"))))
                    except Exception:  # noqa: BLE001 - the meter never fails the turn
                        pass
                if carry:
                    audio.put_nowait((carry, data))
                if not filler and not other:
                    said = f"{said} {text}".strip()
        finally:
            audio.put_nowait(None)


def _whole_words(text: str) -> str:
    """Streamed text up to its last whole word ("Want me to tu" -> "Want me to"), for next_text."""
    text = text.strip()
    if not text:
        return ""
    return text if text[-1] in ".,!?;:" else text.rpartition(" ")[0].strip()
