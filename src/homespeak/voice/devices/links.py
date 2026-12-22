# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Link takeovers and the reconnect limit (#24).

A new link for a device name closes the open one (Hub.satellite_connected). That is how a device that restarted, or
lost Wi-Fi, gets its link back before the server has noticed the old one die. It is also what two devices sharing one
token do (a copied token, or someone else's device holding it): each takes the link from the other every few seconds,
and nothing said so. LinkWatch keeps what the Devices page and the log need to say it, and the limit at the upgrade
that stops such a fight from churning a link a second.

A takeover from the address the open link came from is a reconnect and is only logged. One from another address is
what this is for: it is logged as a warning and kept for an hour for the Devices page.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

TAKEOVER_KEEP_S = 3600.0       # how long a takeover from another address shows on the Devices page
RECONNECT_WINDOW_S = 60.0      # the reconnect limit: at most RECONNECT_LIMIT links in this many seconds per device
RECONNECT_LIMIT = 6


@dataclass
class Takeover:
    at: float           # wall clock (services.now())
    new: str            # the address of the link that took over
    old: str            # the address of the link it closed


class LinkWatch:
    def __init__(self, now: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic,
                 limit: int = RECONNECT_LIMIT, window_s: float = RECONNECT_WINDOW_S):
        self.now = now
        self.mono = mono
        self.limit = limit
        self.window_s = window_s
        self._takeovers: dict[str, deque[Takeover]] = {}
        self._links: dict[str, deque[float]] = {}     # device -> monotonic times of the links it was let open
        self._held: dict[str, deque[float]] = {}      # device -> wall times of the reconnects refused (429)

    # ------------------------------------------------------------------ the reconnect limit (at the upgrade)
    def allow(self, name: str) -> bool:
        """May a link for `name` open now? Counts it if so. A refused one isn't counted, so a device that keeps
        retrying is let in again once its oldest link in the window is older than the window."""
        now = self.mono()
        q = self._links.setdefault(name, deque())
        while q and now - q[0] >= self.window_s:
            q.popleft()
        if len(q) >= self.limit:
            held = self._held.setdefault(name, deque())
            held.append(self.now())
            self._trim(held, self.now())
            return False
        q.append(now)
        return True

    # ------------------------------------------------------------------ takeovers (Hub.satellite_connected)
    def took_over(self, name: str, new: str, old: str) -> bool:
        """A new link for `name` closed the open one. Kept (and True) only when it came from another address."""
        if new == old:
            return False
        q = self._takeovers.setdefault(name, deque())
        q.append(Takeover(at=self.now(), new=new, old=old))
        while len(q) > 50:
            q.popleft()
        return True

    def recent(self, name: str) -> int:
        """Takeovers from another address in the last hour."""
        return len(self._trim(self._takeovers.get(name), self.now()))

    def status(self, name: str) -> dict[str, Any]:
        """For the Devices page (via GET /status): {} when there is nothing to say."""
        now = self.now()
        out: dict[str, Any] = {}
        q = self._trim(self._takeovers.get(name), now)
        if q:
            last = q[-1]
            out.update(takeovers=len(q), last_at=last.at, last_from=last.new, last_was=last.old)
        held = self._trim(self._held.get(name), now)
        if held:
            out["held_back"] = len(held)
        if out:
            out["window_s"] = TAKEOVER_KEEP_S
        return out

    @staticmethod
    def _trim(q: deque | None, now: float) -> deque:
        if q is None:
            return deque()
        while q and now - (q[0].at if isinstance(q[0], Takeover) else q[0]) >= TAKEOVER_KEEP_S:
            q.popleft()
        return q
