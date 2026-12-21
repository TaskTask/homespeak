# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Homespeak's timers and alarms published to Home Assistant (#96, D106): a sensor per voice device and an event
when one rings."""
import asyncio

import aiohttp
from aiohttp import web

from homespeak.voice.devices.hub import Hub
from homespeak.voice.ha.base import HAUnavailable
from homespeak.voice.ha.client import HAClient
from homespeak.voice.timers.publish import EVENT_FINISHED, TimerPublisher, entity_id
from homespeak.voice.turnlog.store import TurnLog


class RecordingHA:
    def __init__(self, fail=False):
        self.states: dict[str, tuple[str, dict]] = {}
        self.events: list[tuple[str, dict]] = []
        self.fail = fail

    async def publish_state(self, eid, state, attrs):
        if self.fail:
            raise HAUnavailable("not connected to Home Assistant")
        self.states[eid] = (state, attrs)

    async def fire_event(self, kind, data):
        if self.fail:
            raise HAUnavailable("not connected to Home Assistant")
        self.events.append((kind, data))


async def until(cond, timeout=2.0):
    end = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


def test_entity_ids_are_stable_for_the_later_integration():
    assert entity_id("voice-left") == "sensor.homespeak_voice_left_timers"
    assert entity_id("Kitchen PE") == "sensor.homespeak_kitchen_pe_timers"
    other = entity_id("voice_left", {"sensor.homespeak_voice_left_timers"})   # taken: told apart by a hash
    assert other.startswith("sensor.homespeak_voice_left_") and other != "sensor.homespeak_voice_left_timers"


def test_a_device_keeps_its_entity_id_when_another_with_the_same_slug_comes(tmp_path, cfg, services):
    path = tmp_path / "ha_timer_entities.json"
    pub = TimerPublisher(RecordingHA(), services.timers, cfg, path)
    assert pub.entity_for("voice-left") == "sensor.homespeak_voice_left_timers"
    cfg.devices["voice_left"] = cfg.devices["voice-left"]          # paired later (Server.reload adds it)
    try:
        again = TimerPublisher(RecordingHA(), services.timers, cfg, path)   # and after a restart
        assert again.entity_for("voice-left") == "sensor.homespeak_voice_left_timers"
        assert again.entity_for("voice_left") != "sensor.homespeak_voice_left_timers"
    finally:
        del cfg.devices["voice_left"]


async def test_a_failed_update_is_tried_again_with_no_other_change(cfg, services):
    ha = RecordingHA()
    pub = TimerPublisher(ha, services.timers, cfg)
    calls = []
    real = ha.publish_state

    async def flaky(eid, state, attrs):
        calls.append(eid)
        if len(calls) <= 2:
            raise HAUnavailable("HTTP 502")
        await real(eid, state, attrs)
    ha.publish_state = flaky
    task = asyncio.create_task(pub.run(max_backoff=0.05))
    try:
        await services.timers.add("voice-left", 60, "tea")
        pub.changed("voice-left")
        await until(lambda: ha.states.get(entity_id("voice-left"), ("",))[0] == "1")
        assert len(calls) == 3
    finally:
        task.cancel()


async def test_each_voice_device_has_a_sensor_and_a_ring_fires_the_event(cfg, services, toolset, clock):
    ha = RecordingHA()
    pub = TimerPublisher(ha, services.timers, cfg)
    services.timer_publisher = pub
    hub = Hub(cfg, services, toolset, lambda n: None, TurnLog(None))
    pub.start()
    try:
        # every voice device is there from the start, with 0
        await until(lambda: set(ha.states) == {entity_id(d) for d in cfg.devices})
        assert ha.states[entity_id("voice-left")][0] == "0"
        t = await services.timers.add("voice-left", 300, "pasta")
        await services.timers.add("voice-left", 0, "", kind="alarm", clock="6:30 AM")
        await until(lambda: ha.states[entity_id("voice-left")][0] == "2")
        state, attrs = ha.states[entity_id("voice-left")]
        assert attrs["device"] == "voice-left" and attrs["room"] == cfg.device("voice-left").room
        pasta = next(x for x in attrs["timers"] if x["id"] == t.id)
        assert pasta["name"] == "pasta timer" and pasta["kind"] == "timer" and not pasta["ringing"]
        assert pasta["ends_at"].endswith("+00:00")
        # it rings: the event, and the sensor says so
        clock.t += 301
        await services.timers.fire_due()
        await until(lambda: any(e[1]["id"] == t.id for e in ha.events))
        kind, data = next(e for e in ha.events if e[1]["id"] == t.id)
        assert kind == EVENT_FINISHED and data["name"] == "pasta timer" and data["device"] == "voice-left"
        await until(lambda: "pasta timer" in ha.states[entity_id("voice-left")][1]["ringing"])
        # stopped: gone from the sensor
        await services.timers.dismiss("voice-left")
        await until(lambda: ha.states[entity_id("voice-left")][0] == "0")
        assert hub is not None
    finally:
        pub.stop()


async def test_home_assistant_down_never_holds_a_timer_up_and_reconnect_publishes_again(cfg, services, caplog):
    ha = RecordingHA(fail=True)
    pub = TimerPublisher(ha, services.timers, cfg)
    pub.start()
    try:
        t = await services.timers.add("voice-left", 60, "tea")
        pub.changed("voice-left")
        pub.rang(t)
        await asyncio.sleep(0.05)
        assert ha.states == {} and ha.events == []
        assert sum("timers to Home Assistant" in r.message for r in caplog.records) == 1   # logged once
        ha.fail = False
        pub.all()                                   # what HAClient.on_connect calls
        await until(lambda: ha.states.get(entity_id("voice-left"), ("",))[0] == "1")
    finally:
        pub.stop()


async def test_the_client_posts_the_state_and_fires_the_event(aiohttp_server):
    got = []

    async def states(req):
        got.append((req.match_info["eid"], req.headers["Authorization"], await req.json()))
        return web.json_response({}, status=201)
    app = web.Application()
    app.router.add_post("/api/states/{eid}", states)
    server = await aiohttp_server(app)
    async with aiohttp.ClientSession() as session:
        ha = HAClient(str(server.make_url("")).rstrip("/"), "tok", session=session)
        try:
            await ha.publish_state("sensor.x", "1", {"a": 1})
            raise AssertionError("published while not connected")
        except HAUnavailable:
            pass
        ha._connected.set()
        sent = []

        async def command(payload, timeout=10.0):
            sent.append(payload)
        ha.command = command
        await ha.publish_state("sensor.homespeak_voice_left_timers", "1", {"timers": []})
        await ha.fire_event(EVENT_FINISHED, {"id": "t1"})
    assert got == [("sensor.homespeak_voice_left_timers", "Bearer tok", {"state": "1", "attributes": {"timers": []}})]
    assert sent == [{"type": "fire_event", "event_type": EVENT_FINISHED, "event_data": {"id": "t1"}}]
