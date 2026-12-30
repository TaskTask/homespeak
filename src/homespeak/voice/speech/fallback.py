# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Scribe first, our own speech to text when it fails (#34).

FallbackSTT stands in for the brain's Scribe session and passes the turn's audio through to it, keeping every frame
it gave. If Scribe raises (an error message, a socket that closed or never answered, no connection within its
connect timeout, no internet), the same audio is heard again from its start by the local engine (speech/local.py),
then the rest of the turn's audio as it comes, and that transcript is the turn's. The transcript says which engine
heard it and why (Transcript.engine, .fallback): the chain brain puts both in the turn's stt meter, so the turn log
shows them, and each fallback is logged.

After a failure Scribe is skipped for BREAKER_S, so an outage costs one slow turn, not one per turn; the next turn
after that tries it again. The local model is loaded (1.2 s, 620 MB) only once a turn needs it: when Scribe has
failed, or has not connected after WARM_S, so that a slow connection's fallback doesn't also wait for the load.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, AsyncIterator

from .base import OnPartial, Transcript
from .local import LocalSTT

log = logging.getLogger(__name__)

BREAKER_S = 60.0         # after Scribe fails, turns go straight to the local engine this long
WARM_S = 1.0             # Scribe hasn't connected by then: the local model starts loading, in case


class _Tee:
    """The turn's audio, as frames given out to one reader and then, from the start, to another: the frames given
    out are kept. Each read of the source is shielded, so a reader cancelled while it waits (Scribe cancels its
    sender at its commit) leaves that frame for the next one, and never closes the source under it."""

    def __init__(self, source: AsyncIterator[bytes]):
        self._it = source.__aiter__()
        self._next: asyncio.Future | None = None
        self.kept: list[bytes] = []
        self.ended = False

    async def frames(self):
        i = 0
        while True:
            if i < len(self.kept):
                i += 1
                yield self.kept[i - 1]
                continue
            if self.ended:
                return
            if self._next is None:
                self._next = asyncio.ensure_future(self._it.__anext__())
            try:
                f = await asyncio.shield(self._next)
            except StopAsyncIteration:
                self._next = None
                self.ended = True
                return
            self._next = None
            self.kept.append(f)
            i += 1
            yield f

    async def close(self) -> None:
        """Close the source as a reader stopping would have (chain._transcribe counts and closes it)."""
        self.kept = []
        if self._next is not None:
            nxt, self._next = self._next, None
            nxt.add_done_callback(lambda t: t.cancelled() or t.exception())    # retrieved: no warning
            nxt.cancel()
            return
        aclose = getattr(self._it, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except RuntimeError:        # still running elsewhere: it closes when that read ends
                pass


class _Breaker:
    """Shared by every agent's STT: Scribe is one service."""

    def __init__(self) -> None:
        self.until = 0.0
        self.reason = ""

    def open(self, reason: str, for_s: float) -> None:
        self.until, self.reason = time.monotonic() + for_s, reason

    def is_open(self) -> bool:
        return time.monotonic() < self.until


BREAKER = _Breaker()


def _reason(e: BaseException) -> str:
    if isinstance(e, asyncio.TimeoutError):
        return "timeout"
    s = str(e).strip()
    return f"{type(e).__name__}: {s}"[:200] if s else type(e).__name__


class FallbackSTT:
    """The primary STT (Scribe realtime), with the local engine behind it. It has the primary's name, flags and
    settings, so the brain treats it as the primary; the transcript says which one heard it."""

    def __init__(self, primary: Any, local: LocalSTT, breaker_s: float = BREAKER_S, warm_s: float = WARM_S,
                 breaker: _Breaker | None = None):
        self.primary = primary
        self.local = local
        self.breaker_s = breaker_s
        self.warm_s = warm_s
        self.breaker = breaker or BREAKER

    def __getattr__(self, k: str) -> Any:     # name, partials, word_timings, silence_s, keyterms, unsure_*...
        if k in ("primary", "local"):
            raise AttributeError(k)
        return getattr(self.primary, k)

    async def transcribe(self, audio: AsyncIterator[bytes], on_partial: OnPartial, timings: bool = False,
                         keyterms: list[str] | None = None) -> Transcript:
        tee = _Tee(audio)
        try:
            if self.breaker.is_open():
                return await self._local(tee, on_partial, f"scribe skipped after {self.breaker.reason}")
            kw: dict[str, Any] = {}
            if timings:
                kw["timings"] = True
            if keyterms:
                kw["keyterms"] = keyterms
            connected = asyncio.Event()
            warm = asyncio.ensure_future(self._warm_if_slow(connected))
            try:
                tr = await self.primary.transcribe(tee.frames(), on_partial, connected=connected, **kw)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - any failure of Scribe's is the local engine's turn
                why = _reason(e)
                transient = bool(getattr(e, "transient", False))
            else:
                tr.engine = getattr(self.primary, "name", "")
                return tr
            finally:
                if not warm.done():
                    warm.cancel()        # (a load it started runs on in its thread: the local engine waits for it)
            if not transient:
                self.breaker.open(why, self.breaker_s)
            log.warning("speech to text: scribe failed (%s), hearing the turn with %s%s", why, self.local.name,
                        "" if transient else f"; scribe is skipped for {self.breaker_s:.0f} s")
            return await self._local(tee, on_partial, why)
        finally:
            await tee.close()

    async def _warm_if_slow(self, connected: asyncio.Event) -> None:
        try:
            await asyncio.wait_for(connected.wait(), self.warm_s)
        except asyncio.TimeoutError:
            log.info("speech to text: scribe hasn't connected after %.1f s: loading %s in case", self.warm_s,
                     self.local.name)
            await self.local.warm()

    async def _local(self, tee: _Tee, on_partial: OnPartial, why: str) -> Transcript:
        t0 = time.monotonic()
        tr = await self.local.transcribe(tee.frames(), on_partial)
        tr.engine, tr.fallback = self.local.name, why
        log.info("speech to text: %s heard the turn (%d characters, %.1f s of audio, %.2f s), because %s",
                 self.local.name, len(tr.text), sum(map(len, tee.kept)) / 32000, time.monotonic() - t0, why)
        return tr
