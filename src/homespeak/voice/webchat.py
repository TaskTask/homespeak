# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Talking to an agent from the web page: the browser is a device called "web" that sends typed text or its mic
(tap to talk), through the same brains, tools and safety checks as a nightstand. Core passes each message in over
the localhost control API; the events come back as they happen (heard, reply text, tools, refusals) and every
exchange goes to the turn log as device "web" (wake.web), like any other turn.

What differs from a nightstand: the web has no room, speaker or screen, so the tools that need one (timers, alarms,
reminders, sleep sounds, recipes on the screen, good night) are not offered, and the "Now:" line says so. Safe mode,
confirmations (a pending "yes" is per conversation, as it is per device) and the web-search rule are the tools' own,
so they hold here unchanged. A conversation is kept for CONV_KEEP_S between messages; "New conversation" on the page
starts another.

Tap to talk streams the mic as it is heard (`Listening`, over the /chat/stream websocket): the frames go through the
hub's own listening loop (`Hub._audio_iter`) into the agent's streaming speech to text, so the page sees the words as
they are recognised and the turn ends when the speaker stops, with the same end-of-speech rules and timeouts as a
nightstand (the STT's endpoint, QUIET_END_S without speech, NO_WORDS_S without a word, max_turn_seconds). The page
can end it early ("stop") or drop it ("cancel"). A whole recording (`pcm`) is still taken, for scripts."""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from collections import OrderedDict
from typing import Any, AsyncIterator, Awaitable, Callable
from zoneinfo import ZoneInfo

from .audio import EnergyVAD, wav_bytes
from .brains.base import Turn, TurnEvent
from .brains.chain import language_tts, take_speak_in
from .speech import mode as speech_mode
from .devices.endings import ending
from .devices.hub import SPEAKER_PROMPT_WAIT_S, DeviceConversation, keep_conversation, resume_conversation
from .speakers import commands
from .speakers.commands import voice_command
from .speakers.identity import log_entry, login_person, page_event, web_identity
from .speech.base import tts_usage
from .tools.phone import remember_reply
from .protocol import FRAME_BYTES
from .tools.base import READ_ONLY_TOOLS, DeviceContext, ToolContext, ToolSet, keep_for_history
from .turnlog.store import Recorder, TurnRecord, new_turn_id

log = logging.getLogger(__name__)


async def speaker_of_match(dev: DeviceContext):
    """The recognition result of this exchange (the Match, clear or not), or None."""
    try:
        return await asyncio.wait_for(asyncio.shield(dev.speaker_task), 2.0)
    except Exception:  # noqa: BLE001
        return None

WEB_DEVICE = "web"
CONV_KEEP_S = 30 * 60
MAX_CONVS = 20
MAX_TEXT = 1000
MAX_AUDIO_BYTES = 30 * 16000 * 2         # 30 s of 16 kHz mono PCM16
MAX_SPEAK_CHARS = 1500
MAX_TRANSLATIONS = 50
MAX_PREVIEW_CHARS = 300          # the agent editor's voice preview: a sentence or two
# Tools that act on the device asked (its timers, its speaker, its screen) or on the bedroom as a routine: a browser
# has none of that.
DEVICE_TOOLS = {"set_timer", "cancel_timer", "extend_timer", "list_timers", "set_alarm", "cancel_alarm",
                "stop_timer_alert", "snooze_alarm", "play_sound", "stop_sound", "set_sound_volume", "set_sleep_timer",
                "set_reminder", "list_reminders", "edit_reminder", "delete_reminder", "show_recipe", "good_night"}

Send = Callable[[dict[str, Any]], Awaitable[None]]


class ChatError(ValueError):
    """A request the chat refuses (unknown agent, too long, no speech to text): told to the page as it is."""


def web_toolset(toolset: ToolSet) -> ToolSet:
    return ToolSet({n: t for n, t in toolset.tools.items() if n not in DEVICE_TOOLS}, version=toolset.version)


def describe_web(services) -> str:
    now = dt.datetime.fromtimestamp(services.now(), ZoneInfo(services.timezone))
    home = getattr(services.ha, "home", None)
    home_s = f" Home: {home.describe()}." if home else ""
    return (f"[Now: {now.strftime('%A %B %-d %Y, %-I:%M %p')}.{home_s} This is a typed chat on the Homespeak web "
            "page, not a nightstand: there is no room, loudspeaker or screen here, so timers, alarms, reminders, sleep "
            "sounds, recipes and good night only work when asked on a nightstand. Replies are read, so they may be "
            "a little longer than spoken ones.]")


async def _frames(pcm: bytes, recorder: Recorder) -> AsyncIterator[bytes]:
    """A recording as the 20 ms frames a device sends, as fast as the STT takes them."""
    for i in range(0, len(pcm) - len(pcm) % 2, FRAME_BYTES):
        f = pcm[i:i + FRAME_BYTES]
        if len(f) < FRAME_BYTES:
            f = f + b"\0" * (FRAME_BYTES - len(f))
        recorder.add_mic(f)
        yield f
        await asyncio.sleep(0)


class Listening:
    """A streamed web turn's mic, as the hub's listening loop sees a device's: 20 ms frames on `queue` (None ends
    them), and `last_speech`, when the VAD last called a frame speech. The page's chunks can be any even size."""

    def __init__(self, max_bytes: int = MAX_AUDIO_BYTES):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.vad = EnergyVAD()
        self.last_speech = 0.0
        self.max_bytes = max_bytes
        self.taken = 0
        self.ended = False
        self._buf = b""

    def feed(self, data: bytes) -> None:
        if self.ended:
            return
        self._buf += data
        while len(self._buf) >= FRAME_BYTES:
            f, self._buf = self._buf[:FRAME_BYTES], self._buf[FRAME_BYTES:]
            if self.vad(f):
                self.last_speech = time.monotonic()
            self.queue.put_nowait(f)
            self.taken += FRAME_BYTES
            if self.taken >= self.max_bytes:
                self.end()
                return

    def end(self) -> None:
        """No more audio: the page stopped (a tap), or it went away."""
        if not self.ended:
            self.ended = True
            self.queue.put_nowait(None)


def split_translations(text: str, lines: dict[str, tuple[str, str]]) -> list[tuple[str, str | None]]:
    """`text` as the parts to speak in order: (English, None) and, for each translation line a turn showed (#36),
    (the translated text, its language) in place of the whole line."""
    parts: list[tuple[str, str | None]] = []
    rest = text
    while rest:
        found = [(rest.find(show), show) for show in lines if show and show in rest]
        if not found:
            break
        at, show = min(found)
        if rest[:at].strip():
            parts.append((rest[:at].strip(), None))
        parts.append(lines[show])
        rest = rest[at + len(show):]
    if rest.strip():
        parts.append((rest.strip(), None))
    return parts


class WebChat:
    def __init__(self, hub):
        self.hub = hub
        self.convs: OrderedDict[str, DeviceConversation] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}
        self._tools: ToolSet | None = None
        # the translations this page's turns showed (#36): their shown line -> (the translated text, its language),
        # so "Speak replies" says only the translation, in its own language, as a nightstand does
        self._translations: OrderedDict[str, tuple[str, str]] = OrderedDict()

    @property
    def cfg(self):
        return self.hub.cfg

    @property
    def tools(self) -> ToolSet:
        if self._tools is None:
            self._tools = web_toolset(self.hub.toolset)
        return self._tools

    def agents(self) -> list[str]:
        return sorted(self.cfg.agents.agents)

    def _agent(self, name: str | None) -> str:
        name = name or self.cfg.agents.default
        if name not in self.cfg.agents.agents:
            raise ChatError(f"no agent {name!r}")
        return name

    def brain_key(self, agent: str, brain: str | None = None) -> str:
        """As the hub names it: "chain-haiku" for the default agent, "rocky/chain-haiku" for another."""
        brain = brain or self.cfg.agents.agents[agent].brain or self.cfg.brain
        return brain if agent == self.cfg.agents.default else f"{agent}/{brain}"

    def _conv(self, key: str) -> DeviceConversation:
        now = time.monotonic()
        for k in [k for k, c in self.convs.items() if c.last and now - c.last > CONV_KEEP_S]:
            del self.convs[k]
        dc = self.convs.get(key)
        if dc is None:
            dc = self.convs[key] = DeviceConversation()
            dc.last = now
            # a conversation a restart cut into goes on (its session and history), within its window
            resume_conversation(self.hub.turnlog, "web|" + key, dc, CONV_KEEP_S)
            while len(self.convs) > MAX_CONVS:
                self.convs.popitem(last=False)
        self.convs.move_to_end(key)
        return dc

    async def run(self, send: Send, *, user: str, agent: str | None, conversation: str, text: str | None = None,
                  pcm: bytes | None = None, listening: Listening | None = None) -> dict[str, Any]:
        """One message and its answer, its events sent as they come. Returns the done event. `text` typed, `pcm` a
        whole recording, or `listening` the mic as it streams in."""
        agent = self._agent(agent)
        if text is not None:
            text = text.strip()
            if not text:
                raise ChatError("say something")
            if len(text) > MAX_TEXT:
                raise ChatError(f"at most {MAX_TEXT} characters")
        elif listening is not None:
            pcm = None
        elif not pcm:
            raise ChatError("no text and no recording")
        elif len(pcm) > MAX_AUDIO_BYTES:
            raise ChatError("recordings are at most 30 seconds")
        key = f"{user}|{conversation[:64]}|{agent}"
        async with self._locks.setdefault(key, asyncio.Lock()):
            dc = self._conv(key)
            done: dict[str, Any] = {}
            heard_by: Any = None             # the first try's voice check: a retry of what was said keeps it (D57)
            waited = False                   # the first try gave the request's one "working on it" cue (#31, D115)
            for i, brain in enumerate(dict.fromkeys([self.brain_key(agent), self.brain_key(agent,
                                                                                         self.cfg.fallback_brain)])):
                if i and not done.get("retry"):
                    break
                done = await self._exchange(send, dc, key, user, agent, conversation, brain, text, pcm,
                                            fallback=i > 0,
                                            listening=listening, heard_by=heard_by, waited=waited)
                if done.get("retry"):
                    text, pcm, listening = done["heard"], None, None    # the fallback answers what was heard
                    heard_by = done.pop("speaker_task", None)
                    waited = bool(done.pop("waited", False))
            if done.get("retry"):
                done = {"t": "error", "message": done.get("error") or "the agent couldn't answer"}
            done.pop("retry", None)
            done.pop("heard", None)
            await send(done)
            return done

    async def _exchange(self, send: Send, dc: DeviceConversation, key: str, user: str, agent: str,
                        conversation: str,
                        brain_name: str, text: str | None, pcm: bytes | None, fallback: bool,
                        listening: Listening | None = None, heard_by: Any = None,
                        waited: bool = False) -> dict[str, Any]:
        """`heard_by`: on a fallback retry of a spoken turn, the first try's speaker recognition, so the words now
        given as text are still taken as whoever said them (a voice that clashed with the sign-in stays nobody's)."""
        brain = self.hub.brain_factory(brain_name)
        if text is None and getattr(brain, "stt", None) is None:
            raise ChatError(f"agent {agent}'s brain has no speech to text; type instead")
        dc.conv.turn_index += 1
        # the signed-in account's person is who "me" is in this browser, typed or spoken (D56); the voice is still
        # checked when there is a mic, and a clear match with someone else makes the turn nobody's (D57)
        signed_in = login_person(self.hub.services.features, user)
        dev = DeviceContext(WEB_DEVICE, "", None, agent=agent, speaker=signed_in, signed_in=signed_in,
                            identity="sign-in" if signed_in else "")
        rec = TurnRecord(id=new_turn_id(), started_at=time.time(), session=dc.session, device=WEB_DEVICE, room="", brain=brain_name, models=getattr(brain, "models", {}),
                         prompt_hash=self.cfg.prompt_hash_for(agent),
                         entities_hash=self.hub.services.exposure.file.text_hash,
                         toolset_version=self.tools.version, fw="",
                         wake={"web": True, "user": user, "agent": agent,
                               "mic": pcm is not None or listening is not None,
                               **({"stream": True} if listening is not None else {}),
                               "conversation": conversation[:12], **({"fallback": True} if fallback else {}),
                               **({"local_speech": speech_mode.local_only()} if speech_mode.local_only() else {})})
        recorder = Recorder(rec, log=self.hub.turnlog)     # the row is there from now on, kept up as it goes
        cancel = asyncio.Event()
        state: dict[str, Any] = {"ended": False, "text": False, "heard": text or "", "voice": None, "acted": False}
        endpointed = asyncio.Event()     # the STT found the end of speech: its endpointing takes over (as the hub's)
        words = asyncio.Event()          # the STT has heard a word
        sp = self.hub.services.speakers

        async def emit(ev: TurnEvent) -> None:
            recorder.event(ev)
            k, d = ev.kind, ev.data
            if k == "end_of_speech":
                endpointed.set()
            elif k == "heard_partial":
                if (d.get("text") or "").strip():
                    words.set()
                await send({"t": "partial", "text": d.get("text", "")})
            elif k == "heard_final":
                state["heard"] = d.get("text") or ""
                if listening is not None:
                    listening.end()                 # stop feeding the STT, as the hub does on heard_final
                    if sp is not None and sp.active and state["heard"] and dev.speaker_task is None:
                        dev.speaker_task = asyncio.create_task(sp.identify(bytes(recorder.mic)))
                await send({"t": "heard", "text": state["heard"]})
                if state["heard"] and ending(state["heard"]):
                    state["ended"] = True       # "never mind", "that's all": the conversation ends, no model call
                    cancel.set()
                elif state["heard"] and voice_command(state["heard"]):
                    state["voice"] = voice_command(state["heard"])     # "learn my voice", "who am I?": the server's
                    cancel.set()
                elif state["heard"] and text is None:          # spoken (typed: the sign-in, set before the turn)
                    m = None
                    if dev.speaker_task is not None:
                        try:
                            m = await asyncio.wait_for(asyncio.shield(dev.speaker_task), SPEAKER_PROMPT_WAIT_S)
                        except Exception:  # noqa: BLE001
                            m = None
                    dev.speaker, dev.identity = web_identity(signed_in, m)
                    dev.speaker_line = self.hub.speaker_line(agent, signed_in, m, True, self.hub.unchecked())
                    self.hub._apply_speaker(turn, agent, dev.speaker, dev.speaker_line)
            elif k == "reply_text":
                state["text"] = True
                await send({"t": "delta", "text": d.get("delta", "")})
            elif k == "tool_call":
                if d.get("name") not in READ_ONLY_TOOLS:
                    state["acted"] = True     # it may have changed something: never run again on the fallback (#237)
                await send({"t": "tool", "name": d.get("name"), "args": d.get("args") or {}})
            elif k == "tool_wait":
                await send({"t": "wait"})         # a slow tool: the page says so and plays the earcon (#59)
            elif k == "tool_result":
                r = d.get("result") or {}
                _, line = take_speak_in(r)
                if line is not None:
                    self._translations[line["show"]] = (line["text"], line["language"])
                    while len(self._translations) > MAX_TRANSLATIONS:
                        self._translations.popitem(last=False)
                out: dict[str, Any] = {"t": "tool_result", "name": d.get("name"), "ok": not r.get("error")}
                if r.get("refused"):
                    out["refused"] = r.get("error") or r["refused"]          # safe mode, in the server's words
                if r.get("needs_confirmation"):
                    out["needs_confirmation"] = True
                await send(out)

        if pcm is not None and sp is not None and sp.active:
            dev.speaker_task = asyncio.create_task(sp.identify(pcm))    # a whole recording: who is talking (#14)
        if listening is not None:
            audio_in = self._listen(send, listening, recorder, endpointed,
                                    words if getattr(brain, "partials", False) else None)
        else:
            audio_in = _frames(pcm, recorder) if pcm is not None else None
        turn = Turn(id=rec.id, device=dev, tools=await self.hub.services.turn_tools(self.tools, agent),
                    tool_ctx=ToolContext(self.hub.services, dev, dc.conv, rec.id), emit=emit,
                    audio_in=audio_in, text=text,
                    history=list(dc.history), context=describe_web(self.hub.services), cancelled=cancel, speak=False,
                    waited=waited, woken=audio_in is not None)
        if heard_by is not None:
            dev.speaker_task = heard_by
            m = await speaker_of_match(dev)
            dev.speaker, dev.identity = web_identity(signed_in, m)
            dev.speaker_line = self.hub.speaker_line(agent, signed_in, m, True, self.hub.unchecked())
            self.hub._apply_speaker(turn, agent, dev.speaker, dev.speaker_line)
        elif text is not None:              # typed: the sign-in is all there is (no voice), or nobody
            dev.speaker_line = self.hub.speaker_line(agent, signed_in, None, False)
            self.hub._apply_speaker(turn, agent, signed_in, dev.speaker_line)
        try:
            added = await brain.run_turn(turn)
            if state["voice"]:
                added = []
                await self._voice_id(send, recorder, state["voice"], dev)
            if state["ended"]:
                dc.history.clear()
                dc.conv.pending_confirm = None
            else:
                remember_reply(dc.conv, added)           # what "send that to my phone" sends
                dc.history.extend(keep_for_history(added, dc.conv))
            dc.last = time.monotonic()
            keep_conversation(self.hub.turnlog, "web|" + key, WEB_DEVICE, dc)
        except asyncio.CancelledError:
            rec.error = "cancelled"                  # the page cancelled, or went away
            rec.ended = "cancelled (page)"
            self.hub.turnlog.save(recorder.finish(), bytes(recorder.mic), b"")
            raise
        except Exception as e:  # noqa: BLE001 - told to the page; the fallback brain gets a go first
            log.warning("web chat: brain %s failed: %s", brain_name, e)
            rec.error = f"{type(e).__name__}: {e}"
            self.hub.turnlog.save(recorder.finish(), bytes(recorder.mic), b"")
            if state["heard"] and not state["text"] and not state["acted"] and not fallback:
                return {"retry": True, "heard": state["heard"], "error": rec.error, "speaker_task": dev.speaker_task,
                        "waited": turn.waited}
            return {"t": "error", "message": f"the agent couldn't answer ({type(e).__name__})", "turn": rec.id}
        await self.hub._log_speaker(dev, recorder.rec)
        who = await self._who(send, dev, recorder.rec)
        rec = recorder.finish()
        self.hub.turnlog.save(rec, bytes(recorder.mic), b"")
        return {"t": "done", "text": rec.reply, "heard": state["heard"], "turn": rec.id, "agent": agent,
                "ended": state["ended"], **({"who": who} if who else {})}

    def _say(self, person: str) -> str:
        sp = self.hub.services.speakers
        return commands.speaker_say(person, self.hub.services.features, sp.store.people if sp else None)

    async def _who(self, send: Send, dev: DeviceContext, rec: TurnRecord) -> dict[str, Any] | None:
        """Who the turn was taken as, in the turn log (`speaker`: the voice's answer, the sign-in person and how it
        was decided) and on the page (a "who" event): "Jordan (signed in; voice: not sure)"."""
        m = await speaker_of_match(dev) if dev.speaker_task is not None else None
        if not dev.signed_in and m is None:
            return None
        rec.speaker = log_entry(dev.signed_in, m)
        ev = page_event(dev.signed_in, m, self._say)
        await send(ev)
        return ev

    async def _listen(self, send: Send, listening: Listening, recorder: Recorder, endpointed: asyncio.Event,
                      words: asyncio.Event | None) -> AsyncIterator[bytes]:
        """The streamed mic for the STT, through the hub's listening loop: it ends where a nightstand's would. Then
        the page is told to stop its mic ("listened")."""
        async for f in self.hub._audio_iter(listening, listening.queue, endpointed, words):
            recorder.add_mic(f)
            yield f
        listening.end()
        await send({"t": "listened"})

    async def _voice_id(self, send: Send, recorder: Recorder, cmd: tuple[str, str], dev: DeviceContext) -> None:
        """"learn my voice" here points to Settings > Voices (three recordings; a chat has no follow-up phrases);
        "who am I?" said into the mic answers from the recording, typed it can't tell."""
        sp = self.hub.services.speakers
        known = commands.people(self.hub.services.features, sp.store.people if sp else {})
        name = "who_am_i" if cmd[0] == "who" else "learn_voice"
        result: dict[str, Any] = {"ok": True}
        if cmd[0] == "learn":
            say = ("To learn a voice here, use Settings, Voices: it asks for three sentences. On a nightstand, say "
                   "learn my voice.")
        elif dev.signed_in:
            m = await speaker_of_match(dev) if dev.speaker_task is not None else None
            result.update(log_entry(dev.signed_in, m))
            say = commands.who_signed_in(dev.signed_in, self._say(dev.signed_in), m, known,
                                         dev.speaker_task is not None)
        elif dev.speaker_task is None:
            say = (commands.who(None, known, bool(sp and sp.active)) if not (sp and sp.active) else
                   "I can only tell who you are from your voice: tap the mic and ask again.")
        else:
            m = await speaker_of_match(dev)
            result.update(m.log() if m else {})
            say = commands.who(m, known, True)
        recorder.event(TurnEvent("tool_call", {"id": "voice-id", "name": name, "args": {}}))
        recorder.event(TurnEvent("tool_result", {"id": "voice-id", "name": name, "ms": 0, "result": result}))
        recorder.event(TurnEvent("reply_done", {"text": say}))
        await send({"t": "tool", "name": name, "args": {}})
        await send({"t": "delta", "text": say})

    def _spent(self, kind: str, usage: list[dict[str, Any]], user: str | None) -> None:
        """Speech the page asked for outside any turn, in the turn log's costs (#141), for the person signed in
        (else the sign-in). Never fails the speech."""
        log_ = getattr(self.hub, "turnlog", None)
        if log_ is None or not usage:
            return
        try:
            who = login_person(self.hub.services.features, user) or (user or "")
            log_.add_speech_spend(kind, usage, who)
        except Exception:  # noqa: BLE001
            log.exception("speech cost")

    async def speak(self, agent: str | None, text: str, user: str | None = None) -> bytes:
        """The agent's voice saying `text`, as a WAV (16 kHz mono): the same speech as its devices get. `user`: who
        asked (the costs)."""
        agent = self._agent(agent)
        text = (text or "").strip()
        if not text:
            raise ChatError("nothing to say")
        if len(text) > MAX_SPEAK_CHARS:
            raise ChatError(f"at most {MAX_SPEAK_CHARS} characters")
        tts = None
        for b in dict.fromkeys([self.brain_key(agent), self.brain_key(agent, self.cfg.fallback_brain)]):
            try:
                tts = getattr(self.hub.brain_factory(b), "tts", None)
            except Exception:  # noqa: BLE001
                continue
            if tts is not None:
                break
        if tts is None:
            raise ChatError(f"agent {agent} has no voice")
        pcm = bytearray()
        usage: list[dict[str, Any]] = []
        try:
            for part, language in split_translations(text, self._translations):
                if language is None:
                    meter: dict[str, Any] = {}
                    try:
                        async for chunk in self._synth(tts, part, meter):
                            pcm += chunk
                    finally:
                        usage.append(tts_usage(tts, part, used=meter.get("model"), fallback=meter.get("fallback")))
                    continue
                other = language_tts(tts)
                kw: dict[str, Any] = {"language": language} if getattr(other, "takes_language", False) else {}
                meter = {}
                if getattr(other, "takes_meter", False):
                    kw["meter"] = meter             # the local voice may say it (D154): billed as what spoke
                try:
                    async for chunk in other.synthesize(part, **kw):
                        pcm += chunk
                finally:
                    usage.append(tts_usage(other, part, language, used=meter.get("model"),
                                           fallback=meter.get("fallback")))
        finally:
            self._spent("speak", usage, user)
        return wav_bytes(bytes(pcm))

    @staticmethod
    def _synth(tts: Any, text: str, meter: dict[str, Any]):
        """A voice that says which model it used (a Fish voice that fell back) is asked to."""
        return tts.synthesize(text, meter=meter) if getattr(tts, "takes_meter", False) else tts.synthesize(text)

    async def preview(self, agent: str | None, tts_cfg: dict[str, Any], text: str, user: str | None = None) -> bytes:
        """The agent editor's voice preview (D66): `text` in a voice that may not be saved yet, as a WAV. `tts_cfg`
        is agents.preview_tts's checked block; {} is the voice the agent's brain has of its own (the editor's
        "Server default"). No fallback voice: if the chosen provider fails, the page says so rather than playing
        a different voice that sounds like it worked."""
        from .brains.factory import make_tts
        agent = self._agent(agent)
        text = (text or "").strip()
        if not text:
            raise ChatError("nothing to say")
        if len(text) > MAX_PREVIEW_CHARS:
            raise ChatError(f"a preview is at most {MAX_PREVIEW_CHARS} characters")
        if tts_cfg:
            tts = make_tts(tts_cfg, local_fallback=False)
        else:
            tts = None
            for b in dict.fromkeys([self.cfg.agents.agents[agent].brain or self.cfg.brain, self.cfg.fallback_brain]):
                own = (self.cfg.brains.get(b) or {}).get("tts") if b else None
                if own:
                    tts = make_tts({k: v for k, v in own.items() if k != "fallback"}, local_fallback=False)
                    break
            if tts is None:
                raise ChatError("this agent's brain has no voice of its own; choose a speech provider")
        pcm = bytearray()
        meter: dict[str, Any] = {}
        try:
            async for chunk in self._synth(tts, text, meter):
                pcm += chunk
        finally:
            self._spent("preview", [tts_usage(tts, text, used=meter.get("model"))], user)
        if not pcm:
            raise ChatError("the speech provider sent no audio")
        return wav_bytes(bytes(pcm))
