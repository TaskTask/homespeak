# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
from __future__ import annotations

from pathlib import Path

import pytest

from homespeak.voice.config import load_config
from homespeak.voice.ha.entities import EntityFile
from homespeak.voice.ha.fake import FakeHA
from homespeak.voice.ha.snapshot import Snapshot
from homespeak.voice.services import Services, build_toolset
from homespeak.voice.sounds.catalog import Catalog
from homespeak.voice.sounds.controller import SoundController
from homespeak.voice.timers.store import TimerStore
from homespeak.voice.tools.base import Conversation, DeviceContext, ToolContext
from homespeak.voice.tools.web_search import FakeSearcher

DATA = Path(__file__).parent / "data"


@pytest.fixture(autouse=True)
def no_tail_guard(request, monkeypatch):
    """The scripted hub tests speak the moment a follow-up or alert window opens; on a device the reply's tail is
    still sounding then, and the hub drops it for TAIL_GUARD_S (#142). Off here; test_tail_guard.py tests it (mark
    a test `tail_guard` to keep it on)."""
    if request.node.get_closest_marker("tail_guard") is None:
        import homespeak.voice.devices.hub as hub_mod
        monkeypatch.setattr(hub_mod, "TAIL_GUARD_S", 0.0)


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class FakeDeviceSend:
    """Plays the device's part for sound messages: records them and reports state back."""

    def __init__(self):
        self.sent: list[dict] = []
        self.controller: SoundController | None = None
        self.fetch_ok = True

    async def __call__(self, device: str, m: dict) -> bool:
        self.sent.append(m)
        c = self.controller
        if m["t"] == "sound.fetch":
            c.device_fetched(device, {"id": m["id"], "ok": self.fetch_ok})
            if self.fetch_ok:
                await c.device_state(device, {"playing": True, "sound": m["id"], "volume": 3})
        elif m["t"] == "sound.play":
            await c.device_state(device, {"playing": True, "sound": m["sound"], "volume": m.get("volume", 3)})
        elif m["t"] == "sound.stop":
            await c.device_state(device, {"playing": False})
        return True


@pytest.fixture
def snapshot() -> Snapshot:
    return Snapshot.load(DATA / "snapshot.json")


@pytest.fixture
def exposure(snapshot):
    return EntityFile.load(DATA / "entities.yaml").expose(snapshot)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def catalog(tmp_path):
    c = Catalog.load(DATA / "sounds.yaml", build_dir=tmp_path / "build")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "rain.nsnd").write_bytes(b"NSND" + b"\0" * 100)
    return c


@pytest.fixture
def device_send():
    return FakeDeviceSend()


@pytest.fixture
def services(snapshot, exposure, clock, catalog, device_send):
    ha = FakeHA(snapshot)
    sounds = SoundController(catalog, device_send, public_url="http://voice.invalid:8765", fetch_timeout=0.5,
                             now=clock)
    device_send.controller = sounds
    sounds.device_hello("voice-left", {"sounds": [{"id": "ocean", "hash": "x"}], "generated": ["fan"]}, None)
    return Services(ha=ha, exposure=exposure, timers=TimerStore(now=clock), catalog=catalog, sounds=sounds,
                    searcher=FakeSearcher({"weather": "Rain tonight, low of 4."}), timezone="America/Los_Angeles",
                    now=clock)


@pytest.fixture
def toolset(catalog):
    return build_toolset(catalog)


@pytest.fixture
def ctx(services):
    return ToolContext(services, DeviceContext("voice-left", "bedroom", "nightstand-left"), Conversation())


@pytest.fixture
def cfg():
    return load_config(DATA / "voice.yaml", env={})
