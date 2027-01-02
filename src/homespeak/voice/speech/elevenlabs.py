# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""ElevenLabs: Scribe realtime STT (WebSocket, VAD commits), batch STT, and streaming TTS."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import os
import re
import time
from typing import AsyncIterator
from urllib.parse import urlencode

import aiohttp

from ..audio import EnergyVAD, wav_bytes
from ..keys import key
from . import mode
from .base import UNSURE_MEAN_LOGPROB, UNSURE_WORD_LOGPROB, OnPartial, Transcript, Word, merge_keyterms, tokens

log = logging.getLogger(__name__)

API = "https://api.elevenlabs.io"


def _key() -> str:
    k = key("elevenlabs")
    if not k:
        raise RuntimeError("ELEVENLABS_API_KEY is not set")
    return k


FINAL_COMMIT_S = 2.0     # once the audio has ended, the longest wait for Scribe's answer to the closing commit
STAMPS_WAIT_S = 0.3      # after the commit that ends the words, the longest wait for its word timings
CONNECT_S = 3.0          # the longest wait for the realtime socket to open (it takes 0.2-0.4 s): then it has failed
                         # and a fallback STT hears the turn (speech/fallback.py, #34); the audio queues meanwhile


# Scribe's error messages (its realtime event reference, read Dec 30 2026): each comes just before it closes the
# socket. Only some end in "error"; any message type ending in "error" counts too.
ERRORS = frozenset({"auth_error", "quota_exceeded", "transcriber_error", "input_error", "invalid_request", "error",
                    "commit_throttled", "unaccepted_terms", "rate_limited", "queue_overflow", "resource_exhausted",
                    "session_time_limit_exceeded", "chunk_size_exceeded", "insufficient_audio_activity"})
# ... of which these are about this session alone, not Scribe being down: the next turn still tries it
SESSION_ERRORS = frozenset({"insufficient_audio_activity", "session_time_limit_exceeded", "chunk_size_exceeded",
                            "commit_throttled"})


def _sent(sender: asyncio.Task) -> None:
    """The audio pump ended: raise what it failed on (a send on a dropped socket), as Scribe failing."""
    if not sender.cancelled() and sender.exception() is not None:
        e = sender.exception()
        raise ScribeFailed(f"scribe: sending the audio failed ({type(e).__name__}: {e})"[:200]) from e


class ScribeFailed(RuntimeError):
    """The session ended without the words: Scribe sent an error, the socket closed before any words, or Scribe
    never said anything. `transient`: about this session only (SESSION_ERRORS), so a fallback keeps trying Scribe."""

    def __init__(self, message: str, transient: bool = False):
        super().__init__(message)
        self.transient = transient


def _cut_off(text: str) -> bool:
    """Scribe marks a word it heard only the start of with a trailing hyphen ("S-", "turn on the-")."""
    return text.rstrip().endswith("-")


def _words_end(d: dict) -> float | None:
    """The end (s into the audio sent) of the last word of a committed_transcript_with_timestamps."""
    ends = [w.get("end") for w in d.get("words") or [] if isinstance(w, dict) and w.get("type", "word") == "word"]
    ends = [e for e in ends if isinstance(e, (int, float)) and not isinstance(e, bool) and math.isfinite(e)]
    return float(max(ends)) if ends else None


_words = tokens


def _scored(d: dict) -> list[Word]:
    """A committed_transcript_with_timestamps' words with their logprobs (None where it gave none)."""
    out = []
    for w in d.get("words") or []:
        if not isinstance(w, dict) or w.get("type", "word") != "word" or not _words(str(w.get("text") or "")):
            continue
        lp = w.get("logprob")
        ok = isinstance(lp, (int, float)) and not isinstance(lp, bool) and math.isfinite(lp)
        out.append(Word(text=str(w["text"]), logprob=float(lp) if ok else None))
    return out


def _log_scores(words: list[Word]) -> None:
    """One line per commit: each word's logprob and their mean, never the words themselves (item 264)."""
    s = [w.logprob for w in words if w.logprob is not None]
    if not s:
        log.info("scribe: a commit of %d words, no logprobs", len(words))
        return
    log.info("scribe: a commit of %d words, logprobs %s, mean %.2f", len(words),
             " ".join(f"{x:.2f}" for x in s), sum(s) / len(s))


def _same_words(stamped: dict, committed: str) -> bool:
    """Whether a committed_transcript_with_timestamps is the commit with text `committed`: by its text, or by its
    words' own tokens (agy on #212: the two may differ in punctuation, spacing or an audio-event tag)."""
    want = _words(committed)
    text = str(stamped.get("text") or "")
    said = " ".join(str(w.get("text") or "") for w in stamped.get("words") or []
                   if isinstance(w, dict) and w.get("type", "word") == "word")
    if _cut_off(text) or _cut_off(said):
        return False                 # a cut-off commit's ("Stop-"): never the words that ended the listen
    return bool(want) and want in (_words(text), _words(said))


def _same_cut(stamped: dict, committed: str) -> bool:
    """A cut-off commit's own timings ("Turn on the-"), for its words' scores only, never for where the words
    ended: both cut off, the same words."""
    text = str(stamped.get("text") or "")
    said = " ".join(str(w.get("text") or "") for w in stamped.get("words") or []
                    if isinstance(w, dict) and w.get("type", "word") == "word")
    want = _words(committed)
    return _cut_off(committed) and bool(want) and any(_cut_off(t) and _words(t) == want for t in (text, said))


def _join(before: str, after: str) -> str:
    """The words so far and what came next, in one line."""
    return f"{before} {after}".strip() if before else after


class ScribeRealtimeSTT:
    """Streams 16 kHz PCM to Scribe; the first committed transcript with text ends the utterance."""

    partials = True        # partial transcripts stream as words are heard (the hub's no-words cap relies on it)
    word_timings = True    # a transcript gives where the words ended in the audio (words_end_s)

    def __init__(self, model: str = "scribe_v3_live", silence_s: float = 0.5, language: str | None = "en",
                 keyterms: list[str] | None = None, unsure_word_logprob: float = UNSURE_WORD_LOGPROB,
                 unsure_mean_logprob: float = UNSURE_MEAN_LOGPROB):
        self.name = f"elevenlabs/{model}"
        self.model = model
        self.silence_s = silence_s
        self.language = language
        self.keyterms = keyterms or []
        self.unsure_word_logprob = unsure_word_logprob      # the brain reads these (speech/base.py unsure)
        self.unsure_mean_logprob = unsure_mean_logprob

    takes_keyterms = True   # transcribe(keyterms=...): a turn's own words to catch, before the session's

    async def transcribe(self, audio: AsyncIterator[bytes], on_partial: OnPartial,
                         timings: bool = False, keyterms: list[str] | None = None,
                         connected: asyncio.Event | None = None) -> Transcript:
        """Raises when Scribe can't be reached within CONNECT_S, sends an error, closes the socket before any words,
        or never answers at all (ScribeFailed), so a fallback can hear the turn; `connected` is set once the socket
        is open. Every session asks for word timings, which carry each word's logprob (item 264), and after the commit
        that ends the words waits up to STAMPS_WAIT_S for that commit's ones. `timings` is kept for the STT
        protocol: the timings now always come. `keyterms`: this session's own (an alert turn's timer words), first,
        then the configured ones."""
        mode.refuse("Scribe")                           # D155
        q = {"model_id": self.model, "audio_format": "pcm_16000", "commit_strategy": "vad",
             "vad_silence_threshold_secs": self.silence_s, "include_timestamps": "true"}
        if self.language:
            q["language_code"] = self.language
        url = f"wss://api.elevenlabs.io/v1/speech-to-text/realtime?{urlencode(q)}"
        for k in merge_keyterms(keyterms, self.keyterms) if keyterms else self.keyterms:
            url += "&" + urlencode({"keyterms": k})
        vad = EnergyVAD()
        last_speech = None
        async with aiohttp.ClientSession() as s:
            ws = await asyncio.wait_for(s.ws_connect(url, headers={"xi-api-key": _key()}, heartbeat=20), CONNECT_S)
            if connected is not None:
                connected.set()
            async with ws:
                done = asyncio.get_running_loop().create_future()

                async def pump():
                    nonlocal last_speech
                    buf = b""
                    async for frame in audio:
                        if vad(frame):
                            last_speech = time.monotonic()
                        buf += frame
                        if len(buf) >= 3200:          # 100 ms chunks
                            await ws.send_json({"message_type": "input_audio_chunk", "sample_rate": 16000,
                                                "audio_base_64": base64.b64encode(buf).decode(), "commit": False})
                            buf = b""
                        if done.done():
                            return
                    # audio ended (turn closed or file ran out): force a commit
                    await ws.send_json({"message_type": "input_audio_chunk", "sample_rate": 16000,
                                        "audio_base_64": base64.b64encode(buf).decode(), "commit": True})

                sender = asyncio.create_task(pump())
                inbox: asyncio.Queue = asyncio.Queue()

                async def read():
                    try:
                        async for m in ws:
                            await inbox.put(m)
                    finally:
                        inbox.put_nowait(None)       # the socket closed (or this read was stopped)

                reader = asyncio.create_task(read())
                text = ""
                ended_at = None                      # when the audio ran out (pump sent the closing commit)
                # Word timings (committed_transcript_with_timestamps, sent with each commit): where the words ended
                # in the audio itself, which the chain brain needs to tell the wake word's end from a request
                # (#209 timed it with the energy VAD, which calls a noisy room speech throughout, Dec 26 2026)
                # Only the timings sent with the commit that ended the words count, matched by its text: an
                # earlier (cut-off) commit's, or a later one from audio already sent, would place other words.
                words_end = None
                final = ""                           # the last commit's own words, whose timings are wanted
                done_at = None                       # the words are complete: waiting only for their timings
                # each commit of the words (its text, its scored words once its timings came) and timings that
                # came before their commit: the transcript's words are the commits' in order
                commits: list[list] = []
                early: list[dict] = []
                answered = False                     # any message from Scribe (session_started comes first)

                def stamp(d: dict) -> bool:
                    """Give timings to the first commit still waiting for them that they match; False if none. A
                    cut-off commit takes only its own cut-off ones, so it never takes the next commit's (agy on
                    #213: "Stop-", then "Stop."'s timings before its commit)."""
                    for c in commits:
                        if c[1] is None and (_same_cut(d, c[0]) if _cut_off(c[0]) else _same_words(d, c[0])):
                            c[1] = _scored(d)
                            _log_scores(c[1])
                            return True
                    return False
                try:
                    while True:
                        if done_at is None and sender.done() and ended_at is None:
                            _sent(sender)
                            ended_at = time.monotonic()
                        wait = 0.2
                        if done_at is not None:
                            wait = STAMPS_WAIT_S - (time.monotonic() - done_at)
                            if wait <= 0:
                                break
                        try:
                            m = await asyncio.wait_for(inbox.get(), wait)
                        except asyncio.TimeoutError:
                            # the audio is over and Scribe hasn't answered its closing commit: what it has is it
                            if done_at is None and ended_at is not None and \
                                    time.monotonic() - ended_at >= FINAL_COMMIT_S:
                                if not answered:
                                    raise ScribeFailed("scribe: no answer")
                                break
                            continue
                        if m is None or m.type != aiohttp.WSMsgType.TEXT:
                            # before the words (none, or only a cut-off start: "S-"); a turn the VAD never heard
                            # speech in is this session's end only, not Scribe down (agy on #231)
                            if (not text.strip() or _cut_off(text)) and done_at is None:
                                how = "ended" if m is None else m.type.name.lower()
                                raise ScribeFailed(f"scribe: the socket closed before the words ({how})",
                                                   transient=last_speech is None)
                            break
                        answered = True
                        d = json.loads(m.data)
                        mt = d.get("message_type")
                        if mt == "committed_transcript_with_timestamps":
                            if not stamp(d):
                                early.append(d)
                            elif done_at is not None and _same_words(d, final):
                                words_end = _words_end(d)
                                break
                        elif done_at is not None:
                            continue                 # the words are complete: nothing else changes them
                        elif mt == "partial_transcript" and d.get("text"):
                            await on_partial(_join(text, d["text"]))
                        elif mt == "committed_transcript":
                            got = (d.get("text") or "").strip()
                            text = _join(text, got)
                            came = None                      # its timings, if they were here first
                            if _words(got):
                                commits.append([got, None])
                                came = next((e for e in early if stamp(e)), None)
                                if came is not None:
                                    early.remove(came)
                            # a commit that ends in a cut-off word ("S-") is the start of the words, not all of
                            # them: Scribe's VAD committed on a short gap (Dec 26 2026, "stop the sound" over the
                            # ocean sound came back as "S-" after 0.63 s). The next commit carries on from it; the
                            # hub's quiet cap ends the audio (and so forces a commit) if nothing more comes.
                            if text and not _cut_off(text):
                                if not _words(got):
                                    break                # ("(noise)" has no words whose timings could count)
                                if came is not None and _same_words(came, got):
                                    words_end = _words_end(came)
                                    break
                                final, done_at = got, time.monotonic()
                                sender.cancel()      # no more of the turn's audio is read (a frame it waits
                                continue             # for stays for the next reader: chain._Resumable)
                            if got:
                                await on_partial(text)   # words were heard: the hub keeps listening for the rest
                            if sender.done():
                                _sent(sender)
                                break
                        elif mt and (mt in ERRORS or mt.endswith("error")):
                            raise ScribeFailed(f"scribe: {mt}: {str(d.get('error') or '')[:160]}",
                                               transient=mt in SESSION_ERRORS)
                finally:
                    if not done.done():
                        done.set_result(True)
                    for t in (sender, reader):
                        t.cancel()
                        t.add_done_callback(lambda t: t.cancelled() or t.exception())   # retrieved: no warning
        words = [w for c in commits if c[1] for w in c[1]]
        return Transcript(text=text, end_of_speech=last_speech, words_end_s=words_end, words=words)


class ScribeBatchSTT:
    """Local energy endpointing, then one HTTP transcription. Used where streaming isn't needed (evals)."""

    def __init__(self, model: str = "scribe_v2", silence_ms: int = 600):
        self.name = f"elevenlabs/{model}"
        self.model = model
        self.silence_frames = silence_ms // 20

    async def transcribe(self, audio: AsyncIterator[bytes], on_partial: OnPartial) -> Transcript:
        mode.refuse("Scribe")                           # D155
        vad = EnergyVAD()
        pcm, heard, quiet, end = b"", False, 0, None
        async for frame in audio:
            pcm += frame
            if vad(frame):
                heard, quiet = True, 0
            elif heard:
                quiet += 1
                if quiet >= self.silence_frames:
                    end = time.monotonic()
                    break
        if not heard:
            return Transcript("", None)
        end = end or time.monotonic()
        form = aiohttp.FormData()
        form.add_field("model_id", self.model)
        form.add_field("language_code", "en")
        form.add_field("file", wav_bytes(pcm), filename="turn.wav", content_type="audio/wav")
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{API}/v1/speech-to-text", data=form, headers={"xi-api-key": _key()},
                              timeout=aiohttp.ClientTimeout(total=30)) as r:
                if r.status != 200:
                    raise RuntimeError(f"scribe {r.status}: {(await r.text())[:200]}")
                d = await r.json()
        return Transcript((d.get("text") or "").strip(), end)


# optimize_streaming_latency is deprecated (stream API reference), and eleven_v4_turbo refuses it with a 400
# "unsupported_model" (seen Dec 19). It is left off for every v4 and v3 model; the older ones keep it as before.
_NO_LATENCY_PARAM = ("eleven_v3", "eleven_v4")
# How much of what was already said goes with each request as previous_text: enough for the sentence before and
# the one before that, which is what carries the intonation over.
PREVIOUS_TEXT_CHARS = 600


def takes_latency_param(model: str) -> bool:
    return not model.startswith(_NO_LATENCY_PARAM)


# Models that perform audio tags ([laughs], [whispers], ...); the rest would say them (docs, Dec 19).
_TAG_MODELS = ("eleven_v3", "eleven_v4")
VOICE_SETTINGS = ("stability", "similarity_boost", "style", "use_speaker_boost", "speed")
# "Both variants use two voice settings: Stability and Similarity ... Style and Speed sliders are not available in
# Eleven v4" (docs, Eleven v4 page).
V4_SETTINGS = ("stability", "similarity_boost")
SAVED_TTL_S = 600.0
_saved: dict[str, tuple[float, dict]] = {}


def takes_tags(model: str) -> bool:
    return model.startswith(_TAG_MODELS)


# A line in another language (#36, tools/translate.py) is spoken with the language set (`language_code`, ISO 639-1)
# on the models that take it, which keeps a short phrase ("gracias") from being read with English rules. The
# multilingual v2 models don't take the code (API reference, changelog 2026-06-29). Each model speaks only its own
# languages (docs, "Models" and "What languages do you support?"): a line goes to the agent's model if it speaks
# that language, else to Flash v2.5 if it does, else to Eleven v4 Turbo (the v4 family: 90+ languages).
_LANGUAGE_CODE_MODELS = ("eleven_flash_v2_5", "eleven_turbo_v2_5", "eleven_v3", "eleven_v4")
_MULTILINGUAL_MODELS = (*_LANGUAGE_CODE_MODELS, "eleven_multilingual")
LANGUAGE_MODEL = "eleven_flash_v2_5"
WIDE_LANGUAGE_MODEL = "eleven_v4_turbo"
V2_LANGUAGES = frozenset("en ja zh de hi fr ko pt it es id nl tr fil pl sv bg ro ar cs el fi hr ms sk da ta uk "
                         "ru".split())
FLASH_LANGUAGES = V2_LANGUAGES | {"hu", "no", "vi"}            # Flash and Turbo v2.5: 32
V3_LANGUAGES = FLASH_LANGUAGES | frozenset(
    "af hy as ast az be bn bs my yue ca ceb ny et gl ka gu ha he is ga jv kn kk ky lv ln lt lb mk ml mt mi mr mn ne "
    "no oc or ps fa pa sr sd sk sl so sw tg te th ur uz cy yo".split())
V4_LANGUAGES = V3_LANGUAGES | frozenset(
    "ace am gcf ba eu ban bci bew bhb bik doi ee fan ff ilo jam kab kam ks km rw kok lo lg luy mak mg mfe ryu pap "
    "sas sn si ckb suk su tt bo ti tn ug wo zza zu".split()) - {"ny", "ln"}


def model_languages(model: str) -> frozenset[str]:
    """The languages a model speaks (ISO codes); empty for an English-only one."""
    if model.startswith("eleven_v4"):
        return V4_LANGUAGES
    if model.startswith("eleven_v3"):
        return V3_LANGUAGES
    if model.startswith(("eleven_flash_v2_5", "eleven_turbo_v2_5")):
        return FLASH_LANGUAGES
    if model.startswith("eleven_multilingual"):
        return V2_LANGUAGES
    return frozenset()


def language_model(model: str, language: str = "") -> str:
    """The model a line in `language` is spoken with: the voice's own if it speaks it, else the first of Flash v2.5
    and Eleven v4 Turbo that does. A language with no known code ("") stays on a multilingual model, else Flash."""
    if not language:
        return model if model.startswith(_MULTILINGUAL_MODELS) else LANGUAGE_MODEL
    if language in model_languages(model):
        return model
    return LANGUAGE_MODEL if language in FLASH_LANGUAGES else WIDE_LANGUAGE_MODEL


def takes_language_code(model: str) -> bool:
    return model.startswith(_LANGUAGE_CODE_MODELS)


async def saved_settings(voice: str) -> dict:
    """The voice's saved settings (GET /v1/voices/{id}/settings), cached for SAVED_TTL_S; {} if they can't be had
    (the agent's own values still go)."""
    hit = _saved.get(voice)
    if hit and time.monotonic() - hit[0] < SAVED_TTL_S:
        return hit[1]
    try:
        async with _http().get(f"{API}/v1/voices/{voice}/settings", headers={"xi-api-key": _key()},
                               timeout=aiohttp.ClientTimeout(total=3)) as r:
            d = await r.json(content_type=None) if r.status == 200 else {}
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        d = {}
    got = {k: d[k] for k in VOICE_SETTINGS if isinstance(d, dict) and d.get(k) is not None}
    _saved[voice] = (time.monotonic(), got)
    return got


_http_session: tuple[asyncio.AbstractEventLoop, aiohttp.ClientSession] | None = None


def _http() -> aiohttp.ClientSession:
    """One HTTP session for every ElevenLabs voice (agents' brains, previews), kept alive between requests, so the
    requests of a reply after the first don't each open a new TLS connection. A session belongs to one event
    loop (tests and tools run several), so a new loop gets a new one."""
    global _http_session
    loop = asyncio.get_running_loop()
    if _http_session is None or _http_session[0] is not loop or _http_session[1].closed:
        _http_session = (loop, aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)))
    return _http_session[1]


class ElevenLabsTTS:
    """Streams 16 kHz PCM from POST /v1/text-to-speech/{voice}/stream, over the shared session (_http).

    `previous_text` / `next_text` (stream API body fields) tell the model what was said before this request and
    what comes after it, so a reply spoken in several requests keeps its intonation across them instead of each
    sentence starting fresh and ending as if it were the last."""

    takes_context = True
    takes_language = True        # synthesize(language=...): a line in another language (#36)

    def __init__(self, voice: str, model: str = "eleven_flash_v2_5", speed: float | None = None,
                 stability: float | None = None, similarity_boost: float | None = None, style: float | None = None,
                 tags: bool = False):
        self.name = f"elevenlabs/{model}"
        self.voice = voice
        self.model = model
        self.speed = speed
        # the agent's own delivery settings; None leaves the voice's saved one
        self.overrides = {k: float(v) for k, v in (("stability", stability), ("similarity_boost", similarity_boost),
                                                   ("style", style), ("speed", speed)) if v not in (None, "")}
        self.tags = bool(tags) and takes_tags(model)       # audio tags reach the model (D96); else they're removed

    def billed_model(self, language: str | None = None) -> str:
        """The model a request goes to, as the cost's price list names it (tts_usage)."""
        return f"elevenlabs/{language_model(self.model, language) if language is not None else self.model}"

    async def voice_settings(self, model: str | None = None) -> dict:
        """What goes in voice_settings: nothing when the agent sets nothing (the voice's saved settings apply, as
        the API does without the field); else the agent's values over the voice's saved ones (fetched once), so
        setting one never resets the others. Eleven v4 takes only stability and similarity. `model`: the model
        the request goes to, if not the agent's own (a line in another language)."""
        if not self.overrides:
            return {}
        merged = {**await saved_settings(self.voice), **self.overrides}
        allowed = V4_SETTINGS if (model or self.model).startswith("eleven_v4") else VOICE_SETTINGS
        return {k: v for k, v in merged.items() if k in allowed}

    def request(self, text: str, previous_text: str = "", next_text: str = "",
                settings: dict | None = None, language: str | None = None) -> tuple[str, dict]:
        """The URL and JSON body for one request. `language` (#36): the text is a line in another language, so it
        goes to a multilingual model, with `language_code` where the model takes it; "" when the language's code
        isn't known (the model detects it). None: the agent's own speech."""
        model = language_model(self.model, language) if language is not None else self.model
        body: dict = {"text": text, "model_id": model}
        if language and takes_language_code(model):
            body["language_code"] = language
        if settings:
            body["voice_settings"] = settings
        if previous_text:
            body["previous_text"] = previous_text[-PREVIOUS_TEXT_CHARS:]
        if next_text:
            body["next_text"] = next_text
        q = {"output_format": "pcm_16000"}
        if takes_latency_param(model):
            q["optimize_streaming_latency"] = "3"
        return f"{API}/v1/text-to-speech/{self.voice}/stream?{urlencode(q)}", body

    async def synthesize(self, text: str, previous_text: str = "", next_text: str = "",
                         language: str | None = None) -> AsyncIterator[bytes]:
        """`language`: as request() takes it."""
        mode.refuse("ElevenLabs text to speech")        # D155: test traffic never spends ElevenLabs credit
        model = language_model(self.model, language) if language is not None else self.model
        url, body = self.request(text, previous_text, next_text, await self.voice_settings(model), language)
        async with _http().post(url, json=body, headers={"xi-api-key": _key()}) as r:
            if r.status != 200:
                raise RuntimeError(f"tts {r.status}: {(await r.text())[:200]}")
            carry = b""
            async for chunk in r.content.iter_chunked(3200):
                chunk = carry + chunk
                cut = len(chunk) - (len(chunk) % 2)
                carry = chunk[cut:]
                if cut:
                    yield chunk[:cut]
