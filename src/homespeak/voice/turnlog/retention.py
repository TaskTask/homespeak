# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The turn log's text retention (item 275): `turns.keep_text_days` (90; 0 keeps it for good). At start, then once a
day, the turns that started longer ago than that (what was heard, the reply, tool calls and results, the model's
responses, and their audio if still there), the timer history from then and kept follow-up history are deleted, a
small batch at a time with the event loop given back in between, so a turn going on never waits on it. A turn
promoted to an eval case keeps its text, as it keeps its audio. Then the freed pages go back to the file system a few
at a time (incremental vacuum). What a pruned turn cost stays (TurnLog's cost_ledger)."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from .store import TurnLog

log = logging.getLogger(__name__)

EVERY_S = 86400.0      # how often it runs after the one at start
BATCH = 500            # rows a transaction deletes
PAUSE_S = 0.05         # between batches and vacuum steps: the voice path's writes go first
VACUUM_PAGES = 1000    # pages (4 KB) given back per step


def describe(keep_text_days: float, keep_audio_days: float) -> dict[str, Any]:
    """What the Conversations page says about it."""
    text = float(keep_text_days or 0)
    return {"text_days": text if text > 0 else None, "audio_days": float(keep_audio_days or 0),
            "promoted_kept": True}


async def purge_text(turnlog: TurnLog, keep_days: float, dry_run_log: bool = False, batch: int = BATCH,
                     pause_s: float = PAUSE_S, now: float | None = None) -> dict[str, int]:
    """Delete what is past keep_days, a batch at a time. dry_run_log: first log what it is about to delete (the
    line at start). Returns the totals deleted."""
    total = {"turns": 0, "sessions": 0, "timer_events": 0, "audio_files": 0}
    if not keep_days or keep_days <= 0:
        if dry_run_log:
            log.info("turn log: text is kept for good (turns.keep_text_days: 0)")
        return total
    if dry_run_log:
        c = turnlog.text_purge_counts(keep_days, now)
        log.info("turn log: text is kept %g days: %d turns (%d conversations) and %d timer events are older and go "
                 "now; %d promoted turns older than that stay", keep_days, c["turns"], c["sessions"],
                 c["timer_events"], c["promoted_kept"])
    while True:
        n = turnlog.purge_text_batch(keep_days, now=now, limit=batch)
        for k in total:
            total[k] += n[k]
        if n["turns"] < batch and n["timer_events"] < batch:
            break
        await asyncio.sleep(pause_s)
    if total["turns"] or total["timer_events"]:
        log.info("turn log: deleted %d turns (%d conversations, %d audio files) and %d timer events older than %g "
                 "days", total["turns"], total["sessions"], total["audio_files"], total["timer_events"], keep_days)
        for _ in range(100_000):        # ~400 GB of pages: only a guard against a freelist that never empties
            if turnlog.vacuum_step(VACUUM_PAGES) <= 0:
                break
            await asyncio.sleep(pause_s)
    return total
