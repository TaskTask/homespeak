# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""ElevenLabs first, our own voice when it fails (D154).

FallbackTTS stands in for an agent's ElevenLabs voice. A line goes to ElevenLabs as before; if that fails before
any audio came (out of credit, a bad key, no internet, an error status) or no audio comes within FIRST_AUDIO_S, the
same line is said by the local engine (speech/local_tts.py) instead, so the room still hears the reply and the
brain never sees a voice failure for it (nothing is run again: the line is only said, D153). After a failure
ElevenLabs is skipped for a while: QUOTA_S after a quota or key error (the credit won't come back by itself within
minutes), NETWORK_S after a network error, a timeout or a server error; a request's own error (a 400) skips
nothing. The next line after the window tries ElevenLabs again.

A failure after some audio already played is raised, as before (saying the line again would repeat its start),
and it opens the breaker, so the next line goes to the local voice.

Each line's meter (synthesize(meter=...)) says which engine spoke it and why ElevenLabs didn't: the turn log's
usage.tts entries carry both (`model`, `fallback`), and the cost prices the local engine at nothing (`local/`).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, AsyncIterator

import aiohttp

from . import mode
from .base import billed_name
from .fallback import _Breaker, _reason

log = logging.getLogger(__name__)

QUOTA_S = 900.0          # after a quota or key error, lines go straight to the local voice this long (15 min)
NETWORK_S = 60.0         # after a network error, a timeout or a server error: as the STT's breaker
FIRST_AUDIO_S = 4.0      # ElevenLabs' first audio takes 0.3-1 s (v3 up to about 2 s); none by then: a timeout

BREAKER = _Breaker()     # shared by every agent's voice: ElevenLabs is one account

_STATUS = re.compile(r"\btts (\d{3})\b")


class NoAudio(Exception):
    """The primary voice gave no audio within its deadline."""


def classify(e: BaseException) -> tuple[str, float | None]:
    """Why the primary failed, and how long to skip it (None: this line only)."""
    if isinstance(e, NoAudio):
        return str(e), NETWORK_S
    if isinstance(e, (aiohttp.ClientError, OSError, asyncio.TimeoutError)):
        return _reason(e), NETWORK_S
    s = str(e)
    low = s.lower()
    if "quota_exceeded" in low or "elevenlabs_api_key is not set" in low or "invalid_api_key" in low:
        return _reason(e), QUOTA_S
    m = _STATUS.search(s)
    if m:
        code = int(m.group(1))
        if code in (401, 402, 403):
            return _reason(e), QUOTA_S
        if code == 429 or code >= 500:
            return _reason(e), NETWORK_S
        if 400 <= code < 500:
            return _reason(e), None
    return _reason(e), NETWORK_S


class FallbackTTS:
    """The primary voice (ElevenLabs) with the local engine behind it. It has the primary's name, flags and
    settings (takes_context, takes_language, tags, billed_model), so the brain treats it as the primary; the meter
    says which one spoke."""

    takes_meter = True

    def __init__(self, primary: Any, local: Any, first_audio_s: float = FIRST_AUDIO_S,
                 breaker: _Breaker | None = None):
        self.primary = primary
        self.local = local
        self.first_audio_s = first_audio_s
        self.breaker = breaker or BREAKER

    def __getattr__(self, k: str) -> Any:     # name, voice, model, takes_context, takes_language, tags, billed_model...
        if k in ("primary", "local"):
            raise AttributeError(k)
        return getattr(self.primary, k)

    async def synthesize(self, text: str, meter: dict | None = None, **kw: Any) -> AsyncIterator[bytes]:
        if meter is not None:
            meter["model"] = billed_name(self.primary, kw.get("language"))
        local = mode.local_only()
        if local:                               # test traffic (D155): never ElevenLabs
            async for pcm in self._local(text, meter, f"local speech only ({local})"):
                yield pcm
            return
        if self.breaker.is_open():
            async for pcm in self._local(text, meter, f"elevenlabs skipped after {self.breaker.reason}"):
                yield pcm
            return
        pkw = dict(kw)
        if meter is not None and getattr(self.primary, "takes_meter", False):
            pkw["meter"] = meter
        agen = self.primary.synthesize(text, **pkw).__aiter__()
        failed: BaseException | None = None
        try:
            try:
                first = await asyncio.wait_for(agen.__anext__(), self.first_audio_s)
            except StopAsyncIteration:
                return                          # nothing to say (an empty line): not a failure
            except asyncio.TimeoutError as e:
                # our deadline, or the request's own timeout inside it: a timeout either way
                failed = (e if isinstance(e, aiohttp.ClientError)
                          else NoAudio(f"no audio after {self.first_audio_s:.1f} s"))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - any failure before audio is the local voice's line
                failed = e
            if failed is None:
                yield first
                try:
                    async for pcm in agen:
                        yield pcm
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    why, for_s = classify(e)
                    if for_s:
                        self.breaker.open(why, for_s)
                    log.warning("text to speech: %s failed mid-line (%s)%s", self._pname(), why,
                                f"; it is skipped for {for_s:.0f} s" if for_s else "")
                    raise
                return
        finally:
            try:
                await agen.aclose()
            except Exception:  # noqa: BLE001 - its own cleanup failing changes nothing here
                pass
        why, for_s = classify(failed)
        if for_s:
            self.breaker.open(why, for_s)
        log.warning("text to speech: %s failed (%s), speaking with %s%s", self._pname(), why, self.local.name,
                    f"; it is skipped for {for_s:.0f} s" if for_s else "")
        async for pcm in self._local(text, meter, why):
            yield pcm

    def _pname(self) -> str:
        return str(getattr(self.primary, "name", "") or "the voice")

    async def _local(self, text: str, meter: dict | None, why: str) -> AsyncIterator[bytes]:
        if meter is not None:
            meter["model"] = self.local.name
            meter["fallback"] = why
        t0 = time.monotonic()
        first: float | None = None
        n = 0
        try:
            async for pcm in self.local.synthesize(text):
                if first is None:
                    first = time.monotonic() - t0
                n += len(pcm)
                yield pcm
        except Exception:
            log.warning("text to speech: %s failed too", self.local.name, exc_info=True)
            raise
        log.info("text to speech: %s said %d characters (%.1f s of audio; first audio after %.2f s, all in %.2f s), "
                 "because %s", self.local.name, len(text), n / 32000, first or 0.0, time.monotonic() - t0, why)
