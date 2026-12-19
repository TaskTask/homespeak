# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""One container, three processes (plan U4): the voice engine, core (web page, config, secrets) and the screen
engine. Each is restarted on its own when it exits, so editing a page or a crash in core never takes the voice
engine (and a ringing alarm) down. Logs go to stdout. SIGTERM stops all three."""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import time

from .core.secretstore import Secrets
from .paths import data_dir
from .voice.control import make_token

log = logging.getLogger("homespeak.supervisor")
PROCESSES = ("voice", "core", "screens")
BACKOFF_MAX_S = 30.0
HEALTHY_S = 60.0            # a process that ran this long starts again at once
STOP_S = 10.0


class Supervisor:
    def __init__(self, names: tuple[str, ...] = PROCESSES):
        self.names = names
        self.procs: dict[str, asyncio.subprocess.Process] = {}
        self.stopping = asyncio.Event()

    def env(self) -> dict[str, str]:
        return {**Secrets(data_dir() / "secrets.yaml").child_env(), **os.environ}

    async def keep(self, name: str) -> None:
        backoff = 1.0
        while not self.stopping.is_set():
            started = time.monotonic()
            p = await asyncio.create_subprocess_exec(sys.executable, "-m", "homespeak", name, env=self.env())
            self.procs[name] = p
            log.info("%s started (pid %d)", name, p.pid)
            code = await p.wait()
            if self.stopping.is_set():
                break
            ran = time.monotonic() - started
            backoff = 1.0 if ran >= HEALTHY_S else min(backoff * 2, BACKOFF_MAX_S)
            log.warning("%s exited with %s after %.0f s; starting it again in %.0f s", name, code, ran, backoff)
            try:
                await asyncio.wait_for(self.stopping.wait(), backoff)
            except asyncio.TimeoutError:
                pass

    async def stop(self) -> None:
        self.stopping.set()
        for p in self.procs.values():
            if p.returncode is None:
                p.send_signal(signal.SIGTERM)
        deadline = time.monotonic() + STOP_S
        for name, p in self.procs.items():
            try:
                await asyncio.wait_for(p.wait(), max(0.1, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                log.warning("%s didn't stop; killing it", name)
                p.kill()

    async def run(self) -> None:
        make_token()
        loop = asyncio.get_running_loop()
        done = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, done.set)
        tasks = [asyncio.create_task(self.keep(n)) for n in self.names]
        await done.wait()
        log.info("stopping")
        await self.stop()
        for t in tasks:
            t.cancel()
