# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The voice engine's recent log lines, kept in memory for bug reports (#160): the last few thousand records, so
a report can carry what the server logged around the turn. Nothing is written anywhere by this; the lines are
cleaned of secrets when a report takes them (redact.py)."""
from __future__ import annotations

import logging
import threading
from collections import deque

CAPACITY = 4000


class LogRing(logging.Handler):
    def __init__(self, capacity: int = CAPACITY, level: int = logging.INFO):
        super().__init__(level)
        # (time, level, logger, message, template): the template is the call's format string without its arguments,
        # what a public issue gets by default (report.py)
        self.lines: deque[tuple[float, str, str, str, str]] = deque(maxlen=capacity)
        self._lock2 = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                e = record.exc_info[1]
                msg += f" [{type(e).__name__}: {e}]"
        except Exception:  # noqa: BLE001 - a bad format string must not break logging
            msg = str(record.msg)
        # our own log calls use constant format strings; another library's message may be formatted already (an
        # access log line with a URL), so without arguments it is withheld
        template = str(record.msg) if (record.name.startswith("homespeak") or record.args) else "(message withheld)"
        if record.exc_info and record.exc_info[1] is not None:
            template += f" [{type(record.exc_info[1]).__name__}]"
        with self._lock2:
            self.lines.append((record.created, record.levelname, record.name, msg[:2000], template[:500]))

    def between(self, since: float, until: float, limit: int = 200) -> list[tuple[float, str, str, str, str]]:
        """The lines logged from `since` to `until`, the last `limit` of them."""
        with self._lock2:
            out = [x for x in self.lines if since <= x[0] <= until]
        return out[-limit:] if limit > 0 else []


_ring: LogRing | None = None


def install(capacity: int = CAPACITY) -> LogRing:
    """Add the ring to the root logger once (the voice engine's main does it at start); returns it."""
    global _ring
    if _ring is None:
        _ring = LogRing(capacity)
        logging.getLogger().addHandler(_ring)
    return _ring


def ring() -> LogRing | None:
    return _ring
