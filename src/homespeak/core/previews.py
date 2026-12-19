# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The agent editor's voice previews (D66): a short cache, so the same voice, settings and text clicked again is
served from memory instead of billed again, and a per-person limit on what reaches the provider.

Both live in core's memory: a restart empties them, which costs at most one more call per sample."""
from __future__ import annotations

import hashlib
import json
import math
import time
from collections import OrderedDict, deque
from typing import Any, Callable


class PreviewCache:
    """WAVs by (voice, settings, text): kept TTL_S, at most MAX_ENTRIES and MAX_BYTES, least recently used out first."""

    TTL_S = 6 * 3600
    MAX_ENTRIES = 64
    MAX_BYTES = 32 * 1024 * 1024

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._items: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
        self._bytes = 0

    @staticmethod
    def key(tts: dict[str, Any], text: str, agent: str = "") -> str:
        raw = json.dumps({"tts": tts, "text": text, "agent": agent}, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    def get(self, key: str) -> bytes | None:
        hit = self._items.get(key)
        if hit is None:
            return None
        if self.clock() - hit[0] > self.TTL_S:
            self._drop(key)
            return None
        self._items.move_to_end(key)
        return hit[1]

    def put(self, key: str, wav: bytes) -> None:
        if not wav or len(wav) > self.MAX_BYTES:
            return
        if key in self._items:
            self._drop(key)
        self._items[key] = (self.clock(), wav)
        self._bytes += len(wav)
        while len(self._items) > self.MAX_ENTRIES or self._bytes > self.MAX_BYTES:
            self._drop(next(iter(self._items)))

    def _drop(self, key: str) -> None:
        _, wav = self._items.pop(key)
        self._bytes -= len(wav)

    def __len__(self) -> int:
        return len(self._items)


class PreviewLimit:
    """At most PER_MINUTE provider calls a minute and PER_HOUR an hour for each person (cache hits are free)."""

    PER_MINUTE = 6
    PER_HOUR = 40

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._calls: dict[str, deque[float]] = {}

    def take(self, user: str) -> int:
        """0 and the call is counted, or the seconds to wait before the next one is allowed."""
        now = self.clock()
        calls = self._calls.setdefault(user, deque())
        while calls and now - calls[0] >= 3600:
            calls.popleft()
        recent = [t for t in calls if now - t < 60]
        if len(recent) >= self.PER_MINUTE:
            return max(1, math.ceil(60 - (now - recent[0])))
        if len(calls) >= self.PER_HOUR:
            return max(1, math.ceil(3600 - (now - calls[0])))
        calls.append(now)
        return 0
