# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Localhost control API for the screen engine, plus the optional MQTT and Home Assistant loops.

The loops start only when their env vars are set. MQTT uses the login `home-mqtt-homespeak`
(`MQTT_HOST`, `MQTT_USERNAME`, `MQTT_PASSWORD`), one client for both of its uses, each with its own switch (D124):
`SCREENS_MQTT=on` drives protocol 1.0 screens, `HA_MQTT=on` publishes the devices to Home Assistant
(screens/ha_mqtt.py). Home Assistant uses `HA_SCREENS_TOKEN`: for now the voice
user's token (D33), later the user `homespeak-screens`. With neither set, this process serves the control API
and publishes nothing.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

import aiohttp
from aiohttp import web

from ..voice.control import control_port, read_token
from . import ha_mqtt, mqtt_alerts
from .engine import CREDENTIALS, ScreenEngine, ha_mqtt_enabled, mqtt_configured, screens_mqtt_enabled, screens_port
from .model import ScreenError
from .render import render

log = logging.getLogger("homespeak.screens")


async def _json_object(req: web.Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except (json.JSONDecodeError, aiohttp.ContentTypeError, UnicodeError):
        raise web.HTTPBadRequest(text="body must be a JSON object") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="body must be a JSON object")
    return body


class MqttBus:
    """Publishes through the connected client. Drops the payload while the client is down."""

    def __init__(self) -> None:
        self.client: Any = None
        self._lock = asyncio.Lock()

    async def publish(self, topic: str, payload: bytes | str, retain: bool = False) -> bool:
        client = self.client
        if client is None:
            log.info("mqtt not connected; dropped %s", topic)
            return False
        async with self._lock:
            await client.publish(topic, payload, retain=retain)
        return True


class _Runner:
    def __init__(self, runner: web.AppRunner, tasks: list[asyncio.Task[Any]], engine: ScreenEngine | None = None):
        self.runner = runner
        self.tasks = tasks
        self.engine = engine

    async def cleanup(self) -> None:
        extra = self.engine.stop() if self.engine is not None else []
        for task in [*self.tasks, *extra]:
            task.cancel()
        for task in [*self.tasks, *extra]:
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self.engine is not None:
            # Close the relays' WebSockets first: aiohttp would otherwise wait for them at shutdown.
            for link in list(self.engine.p2links.values()):
                close = getattr(link.owner, "close", None)
                if close is not None:
                    await close()
        await self.runner.cleanup()


def _text(payload: Any) -> str:
    return payload.decode("utf-8", "replace") if isinstance(payload, (bytes, bytearray)) else str(payload)


class Control:
    def __init__(self, engine: ScreenEngine, token: str | None = None):
        self.engine = engine
        self._token = token
        self._ha_lock = asyncio.Lock()
        self.ha_publisher: ha_mqtt.HAPublisher | None = None
        self._alert_rate = mqtt_alerts.RateLimit()   # banners by MQTT (#189)

    def _expected(self) -> str:
        return self._token if self._token is not None else read_token()

    async def _voice_mute(self, satellite: str, on: bool | None) -> None:
        """Ask the voice engine to mute or unmute `satellite`. `on` None toggles. A voice engine that is down
        is logged; the screen keeps running."""
        token = read_token()
        url = f"http://127.0.0.1:{control_port()}/screen-mute"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
                async with session.post(url, json={"satellite": satellite, "state": on},
                                        headers={"Authorization": f"Bearer {token}"}) as resp:
                    if resp.status >= 400:
                        log.warning("voice mute for %s: %s %s", satellite, resp.status, (await resp.text())[:200])
        except aiohttp.ClientError as e:
            log.warning("voice mute for %s: %s", satellite, e)

    async def _post_event(self, event: dict[str, Any], reach: str | None = None) -> dict[str, Any] | None:
        """Put an event up through the voice engine (its POST /events). `reach="banner_now"`: only the named screens
        that are linked now and draw banners (the greeting, #20). Returns the voice engine's answer (`delivered`,
        `skipped`...), or None when it refused it or is down (logged)."""
        url = f"http://127.0.0.1:{control_port()}/events"
        body: dict[str, Any] = {"via": "", "event": event, **({"reach": reach} if reach else {})}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.post(url, json=body,
                                        headers={"Authorization": f"Bearer {read_token()}"}) as resp:
                    if resp.status >= 400:
                        log.warning("event to the voice engine: %s %s", resp.status, (await resp.text())[:200])
                        return None
                    data = await resp.json(content_type=None)
                    return data if isinstance(data, dict) else None
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            log.warning("event to the voice engine: %s", e)
            return None

    async def _voice_doorbell(self, skip: list[str]) -> None:
        """The doorbell rang: the voice engine's /doorbell, for the voice devices' LED rings (#95)."""
        url = f"http://127.0.0.1:{control_port()}/doorbell"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
                async with session.post(url, json={"skip": skip},
                                        headers={"Authorization": f"Bearer {read_token()}"}) as resp:
                    if resp.status >= 400:
                        log.warning("doorbell to the voice engine: %s %s", resp.status, (await resp.text())[:200])
        except aiohttp.ClientError as e:
            log.warning("doorbell to the voice engine: %s", e)

    async def start(self, connect_mqtt: bool | None = None, connect_ha: bool | None = None,
                    publish_ha: bool | None = None) -> _Runner:
        if self.engine.voice_mute is None:
            self.engine.voice_mute = self._voice_mute
        if self.engine.post_event is None:
            self.engine.post_event = self._post_event
        if self.engine.voice_doorbell is None:
            self.engine.voice_doorbell = self._voice_doorbell
        app = web.Application(middlewares=[self._guard])
        app.router.add_get("/status", self.status)
        app.router.add_post("/reload", self.reload)
        app.router.add_post("/restart", self.restart)
        app.router.add_post("/show", self.show)
        app.router.add_post("/ring", self.ring)
        app.router.add_post("/picture", self.picture)
        app.router.add_post("/mute", self.mute)
        app.router.add_post("/preview", self.preview)
        app.router.add_get("/p2", self.p2_link)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", screens_port()).start()
        log.info("screen control API on 127.0.0.1:%d", screens_port())
        tasks: list[asyncio.Task[Any]] = [asyncio.create_task(self._clock_loop(), name="screens-clock")]
        if connect_mqtt is None:
            connect_mqtt = screens_mqtt_enabled()
        if publish_ha is None:
            publish_ha = ha_mqtt_enabled()
        if connect_ha is None:
            connect_ha = bool(os.environ.get("HA_URL") and os.environ.get("HA_SCREENS_TOKEN"))
        if connect_mqtt or publish_ha:
            tasks.append(asyncio.create_task(self._mqtt_loop(screens=connect_mqtt, ha=publish_ha),
                                             name="screens-mqtt"))
        elif mqtt_configured():
            log.info("MQTT_HOST is set but neither SCREENS_MQTT nor HA_MQTT is on; not connecting. %s", CREDENTIALS)
        else:
            log.info("screen engine idle on MQTT: no MQTT_HOST. %s", CREDENTIALS)
        if connect_ha:
            tasks.append(asyncio.create_task(self._ha_loop(), name="screens-ha"))
        elif os.environ.get("HA_URL"):
            log.info("HA_URL is set without HA_SCREENS_TOKEN; screens do not read Home Assistant")
        return _Runner(runner, tasks, self.engine)

    @web.middleware
    async def _guard(self, req: web.Request, handler):
        import hmac
        token = self._expected()
        got = req.headers.get("Authorization", "")
        if not token or not hmac.compare_digest(got.encode(), f"Bearer {token}".encode()):
            raise web.HTTPUnauthorized(text="control token")
        return await handler(req)

    async def p2_link(self, req: web.Request) -> web.StreamResponse:
        """A screen's protocol 2 frames, relayed by the voice process, which owns the screen's link: binary both
        ways, one WebSocket per screen. Text frames are not used."""
        name = req.query.get("name", "")
        if name not in self.engine.docs:
            raise web.HTTPNotFound(text="no such screen")
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=1 << 20)
        await ws.prepare(req)

        async def send(data: bytes) -> bool:
            if ws.closed:
                return False
            try:
                await ws.send_bytes(data)
            except (ConnectionError, RuntimeError):
                return False
            return True

        self.engine.p2_attach(name, send, owner=ws)
        try:
            async for m in ws:
                if m.type == aiohttp.WSMsgType.BINARY:
                    try:
                        await self.engine.p2_message(name, m.data)
                    except Exception:  # noqa: BLE001 - one bad tap (an HA call that failed) must not drop the link
                        log.exception("%s: protocol 2 message", name)
                elif m.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                    break
        finally:
            self.engine.p2_detach(name, owner=ws)
        return ws

    async def status(self, req: web.Request) -> web.Response:
        return web.json_response(self.engine.status())

    async def restart(self, req: web.Request) -> web.Response:
        """The Home Assistant address or the screens' token changed under Integrations: they are read at start, so
        the screen engine stops and the supervisor starts it again. Screens relink on their own."""
        import signal

        async def later() -> None:
            await asyncio.sleep(0.2)
            log.info("restarting for new settings (asked from the web page)")
            os.kill(os.getpid(), signal.SIGTERM)
        self._restart_task = asyncio.get_running_loop().create_task(later())
        return web.json_response({"ok": True})

    async def reload(self, req: web.Request) -> web.Response:
        try:
            return web.json_response(await self.engine.reload())
        except ScreenError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=422)

    async def show(self, req: web.Request) -> web.Response:
        body = await _json_object(req)
        try:
            result = await self.engine.show(str(body.get("name") or ""), str(body.get("page") or ""))
        except ScreenError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=422)
        except KeyError as e:
            return web.json_response({"ok": False, "error": f"no page {e}"}, status=422)
        return web.json_response({"ok": True, "page": result.page, "note": result.note})

    async def ring(self, req: web.Request) -> web.Response:
        body = await _json_object(req)
        try:
            return web.json_response(await self.engine.ring(str(body.get("name") or "")))
        except ScreenError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=422)

    async def picture(self, req: web.Request) -> web.Response:
        """POST /picture?name=&caption=&timeout= with a baseline JPEG body: a pop-up picture (route maps, #30)."""
        try:
            timeout = int(req.query.get("timeout") or 60)
        except ValueError:
            return web.json_response({"ok": False, "error": "timeout must be seconds"}, status=400)
        data = await req.read()
        try:
            return web.json_response(await self.engine.show_picture(
                str(req.query.get("name") or ""), data, str(req.query.get("caption") or ""), timeout))
        except ScreenError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=422)

    async def mute(self, req: web.Request) -> web.Response:
        body = await _json_object(req)
        name = str(body.get("name") or "")
        doc = self.engine.docs.get(name)
        if doc is None:
            return web.json_response({"ok": False, "error": f"no screen {name!r}"}, status=404)
        if not doc.get("enabled"):
            return web.json_response({"ok": False, "error": f"{name} is disabled"}, status=422)
        if not doc.get("paired_voice"):
            return web.json_response({"ok": False, "error": f"{name} has no paired voice"}, status=422)
        if self.engine.voice_mute:
            await self.engine.voice_mute(doc["paired_voice"], body.get("state", None))
        return web.json_response({"ok": True, "satellite": doc["paired_voice"]})

    async def preview(self, req: web.Request) -> web.Response:
        """Render one page. A draft `doc` is drawn with live states when Home Assistant is connected."""
        from .model import validate
        body = await _json_object(req)
        name = str(body.get("name") or "")
        draft = body.get("doc") if isinstance(body.get("doc"), dict) else None
        try:
            doc = validate(name, draft) if draft is not None else self.engine.docs.get(name)
        except ScreenError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=422)
        if doc is None:
            return web.json_response({"ok": False, "error": f"no screen {name!r}"}, status=404)
        page = str(body.get("page") or doc.get("default_page") or "")
        if not page and doc.get("pages"):
            page = doc["pages"][0]["id"]
        try:
            frame = render(doc, page or "screensaver", self.engine.state_of, self.engine.now(),
                           unit_system=self.engine.unit_system(), domain=self.engine.domain_entities,
                           series=self.engine.series)
        except KeyError:
            return web.json_response({"ok": False, "error": f"no page {page!r}"}, status=422)
        self.engine.kick_series()       # sparklines it asked for: fetched now, so the next preview has them
        return web.json_response({"ok": True, "page": frame.page_id, "messages": frame.messages, "note": frame.note,
                                  "board": doc.get("board") or "sunton-4.3", "protocol": frame.protocol})

    async def _mqtt_loop(self, screens: bool = True, ha: bool = False) -> None:
        """One broker client for both uses: protocol 1.0 screens (`screens`) and the HA publisher (`ha`). The 1.0
        driver gets the bus only when `screens` is on, so turning on the HA publisher never drives a 1.0 screen."""
        try:
            import aiomqtt
        except ImportError:
            log.error("MQTT_HOST is set but aiomqtt is not installed; not connecting")
            return
        host = os.environ.get("MQTT_HOST") or ""
        try:
            port = int(os.environ.get("MQTT_PORT") or 1883)
        except ValueError:
            log.error("MQTT_PORT is not a number; not connecting")
            return
        username = os.environ.get("MQTT_USERNAME") or None
        password = os.environ.get("MQTT_PASSWORD") or None
        bus = MqttBus()
        if screens:
            self.engine.bus = bus
        publisher = self.ha_publisher = None
        will = None
        if ha:
            will = aiomqtt.Will(ha_mqtt.STATUS_TOPIC, "offline", qos=1, retain=True)
        log.info("screen MQTT %s:%s as %s (the login must be home-mqtt-homespeak): %s", host, port,
                 username or "(none)", ", ".join(x for x, on in (("1.0 screens", screens),
                                                                 ("Home Assistant discovery", ha)) if on))
        delay = 1.0
        while True:
            feeder: asyncio.Task[Any] | None = None
            try:
                async with aiomqtt.Client(hostname=host, port=port, username=username, password=password,
                                          will=will) as client:
                    bus.client = client
                    delay = 1.0
                    if screens:
                        self.engine._last.clear()
                        await client.subscribe("tele/+/RESULT")
                    if ha:
                        async def publish(topic: str, payload: str, retain: bool, client: Any = client) -> None:
                            await client.publish(topic, payload, qos=1, retain=retain)
                        if publisher is None:
                            publisher = self.ha_publisher = ha_mqtt.HAPublisher(publish, sleep=asyncio.sleep)
                        publisher.publish = publish
                        await client.subscribe(ha_mqtt.HA_STATUS_TOPIC)
                        await client.subscribe(mqtt_alerts.TOPIC, qos=1)   # alerts from HA (#189, D141)
                        await client.subscribe(mqtt_alerts.CLEAR_TOPIC, qos=1)
                        feeder = asyncio.create_task(self._ha_publish_loop(publisher), name="screens-ha-mqtt")
                    async for message in client.messages:
                        if ha and str(message.topic) == mqtt_alerts.TOPIC:
                            await self._on_mqtt_alert(message.payload, bool(getattr(message, "retain", False)))
                        elif ha and str(message.topic) == mqtt_alerts.CLEAR_TOPIC:
                            await self._on_mqtt_clear(message.payload, bool(getattr(message, "retain", False)))
                        elif ha and str(message.topic) == ha_mqtt.HA_STATUS_TOPIC:
                            if _text(message.payload).strip() == "online" and publisher is not None:
                                log.info("Home Assistant came online: publishing the devices again")
                                async with self._ha_lock:
                                    await publisher.ha_online(await self._ha_devices(publisher))
                        elif screens:
                            await self._on_mqtt(message)
            except asyncio.CancelledError:
                bus.client = None
                raise
            except Exception as e:  # noqa: BLE001 - stay up across broker restarts; never log the password
                bus.client = None
                text = str(e)
                if password:
                    text = text.replace(password, "***")
                log.warning("screen MQTT: %s", text[:200])
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)
            finally:
                if feeder is not None:
                    feeder.cancel()

    async def _on_mqtt_clear(self, payload: Any, retain: bool) -> None:
        """`homespeak/alert/clear` (D141): the alert up with this `dedupe` key goes, as `DELETE /api/events?dedupe=`.
        Shares the alerts' rate limit; bad ones and keys with nothing up are logged and dropped."""
        if not self._alert_rate.allow(time.monotonic()):
            log.warning("MQTT alert clear dropped: more than %d a minute", mqtt_alerts.RATE_MAX)
            return
        try:
            key = mqtt_alerts.parse_clear(payload if isinstance(payload, (bytes, bytearray, str)) else b"", retain)
        except mqtt_alerts.Refused as e:
            log.warning("MQTT alert clear on %s dropped: %s", mqtt_alerts.CLEAR_TOPIC, e)
            return
        except Exception:  # noqa: BLE001 - never let a payload take the client down
            log.exception("MQTT alert clear on %s dropped: unreadable", mqtt_alerts.CLEAR_TOPIC)
            return
        url = f"http://127.0.0.1:{control_port()}/events"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.delete(url, params={"dedupe": key},
                                          headers={"Authorization": f"Bearer {read_token()}"}) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status == 404:
                        log.info("MQTT alert clear %r: nothing up with that dedupe key", key)
                    elif resp.status >= 300:
                        log.warning("MQTT alert clear refused (%s): %s", resp.status,
                                    (data or {}).get("error") if isinstance(data, dict) else data)
                    else:
                        closed = (data or {}).get("closed") if isinstance(data, dict) else None
                        log.info("MQTT alert clear %r: closed %s", key, ", ".join(map(str, closed or [])) or "none")
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
            log.warning("MQTT alert clear: the voice engine didn't take it: %s", e)
        except Exception:  # noqa: BLE001 - one bad message must never close the broker connection
            log.exception("MQTT alert clear: dropped after an unexpected error")

    async def _on_mqtt_alert(self, payload: Any, retain: bool) -> None:
        """An alert Home Assistant published on `homespeak/alert` (#189, D141): a banner, or a text alert with
        `show: card`. Checked here for shape and size, then given to the voice engine like `POST /api/events` (which
        checks every field). Bad ones are logged and dropped."""
        if not self._alert_rate.allow(time.monotonic()):
            log.warning("MQTT alert dropped: more than %d a minute", mqtt_alerts.RATE_MAX)
            return
        try:
            body = mqtt_alerts.parse(payload if isinstance(payload, (bytes, bytearray, str)) else b"", retain)
        except mqtt_alerts.Refused as e:
            log.warning("MQTT alert on %s dropped: %s", mqtt_alerts.TOPIC, e)
            return
        except Exception:  # noqa: BLE001 - never let a payload take the client down
            log.exception("MQTT alert on %s dropped: unreadable", mqtt_alerts.TOPIC)
            return
        req: dict[str, Any] = {"via": mqtt_alerts.VIA, "event": body}
        skipped: dict[str, list[str]] = {}
        everywhere = mqtt_alerts.is_all(body)
        if everywhere:
            # every screen that can show it now (D135): this process knows the screen files, the opt-outs and the
            # night; the voice engine keeps the ones linked now that draw banners (`reach`)
            names, skipped = self.engine.all_alert_screens()
            if not names:
                log.info("MQTT alert to all screens: %s", mqtt_alerts.summary([], skipped))
                return
            body["to"] = {"screens": names}
            req["reach"] = "banner_now"
        url = f"http://127.0.0.1:{control_port()}/events"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.post(url, json=req,
                                        headers={"Authorization": f"Bearer {read_token()}"}) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status >= 300:
                        log.warning("MQTT alert refused (%s): %s", resp.status,
                                    (data or {}).get("error") if isinstance(data, dict) else data)
                        return
                    data = data if isinstance(data, dict) else {}
                    delivered = [str(x) for x in data.get("delivered") or []]
                    if everywhere:
                        theirs = data.get("skipped") if isinstance(data.get("skipped"), dict) else {}
                        skipped = {**{k: [str(x) for x in v] for k, v in theirs.items() if isinstance(v, list)},
                                   **skipped}
                        if data.get("failed"):
                            skipped["didn't take it"] = [str(x) for x in data["failed"]]
                        log.info("MQTT alert %s to all screens: %s", data.get("id") or "(none up)",
                                 mqtt_alerts.summary(delivered, skipped))
                        return
                    log.info("MQTT alert %s: delivered to %s", data.get("id"), ", ".join(delivered) or "no screen")
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
            log.warning("MQTT alert: the voice engine didn't take it: %s", e)
        except Exception:  # noqa: BLE001 - one bad message must never close the broker connection
            log.exception("MQTT alert: dropped after an unexpected error")

    async def _voice_status(self) -> dict[str, Any] | None:
        """The voice engine's GET /status (who is linked, their hello's firmware and diag); None if it is down."""
        url = f"http://127.0.0.1:{control_port()}/status"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
                async with session.get(url, headers={"Authorization": f"Bearer {read_token()}"}) as resp:
                    if resp.status >= 400:
                        return None
                    body = await resp.json()
                    return body if isinstance(body, dict) else None
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
            return None

    async def _ha_devices(self, publisher: ha_mqtt.HAPublisher) -> list[ha_mqtt.Device]:
        voice = await self._voice_status()
        if voice is None:
            # The voice engine holds the links: while it is down (a restart) its devices are not linked either.
            voice = {"devices": {n: {"connected": False} for n in publisher.voice_devices()}}
        return ha_mqtt.devices_from(voice, self.engine.status())

    async def _ha_publish_loop(self, publisher: ha_mqtt.HAPublisher) -> None:
        first = True
        while True:
            try:
                async with self._ha_lock:
                    devices = await self._ha_devices(publisher)
                    if first:
                        await publisher.connected(devices)
                        first = False
                    else:
                        await publisher.update(devices)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - one bad round must not stop the publisher
                log.warning("Home Assistant discovery: %s", str(e)[:200])
            await asyncio.sleep(ha_mqtt.POLL_S)

    async def _on_mqtt(self, message: Any) -> None:
        topic = str(message.topic)
        parts = topic.split("/")
        if len(parts) < 3 or parts[0] != "tele" or parts[-1] != "RESULT":
            return
        payload = message.payload
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8", "replace")
        try:
            await self.engine.on_result(parts[1], str(payload))
        except Exception as e:  # noqa: BLE001 - one bad event must not drop the broker connection
            log.warning("screen event from %s: %s", parts[1], e)

    async def _clock_loop(self) -> None:
        while True:
            await asyncio.sleep(30)
            try:
                await self.engine.tick()
            except Exception as e:  # noqa: BLE001 - the clock is not worth dropping the process
                log.warning("screen clock: %s", e)

    async def _ha_loop(self) -> None:
        from ..voice.ha.client import HAClient
        client = HAClient(os.environ["HA_URL"], os.environ["HA_SCREENS_TOKEN"], display_precision=True)
        self.engine.ha = client
        self._ha_jobs: set[asyncio.Task[Any]] = set()
        self._bind_ha(client)
        log.info("screens read Home Assistant with HA_SCREENS_TOKEN")
        try:
            await client.run()
        finally:
            for task in list(self._ha_jobs):
                task.cancel()
            await client.close()

    async def _run_ha_event(self, entity: str, previous: str | None, current: str | None) -> None:
        try:
            await self.engine.on_ha(entity, previous, current)
        except Exception as e:  # noqa: BLE001 - one bad HA update must not crash or leak a task error
            log.warning("screen HA event %s: %s", entity, e)

    def _bind_ha(self, client: Any) -> None:
        original = client._handle
        jobs = self._ha_jobs

        def handle(message: dict[str, Any]) -> None:
            entity = None
            previous = None
            event = message.get("event") or {}
            if message.get("type") == "event" and event.get("event_type") == "state_changed":
                data = event.get("data") or {}
                entity = data.get("entity_id")
                old = data.get("old_state") or {}
                previous = old.get("state") if isinstance(old, dict) else None
            original(message)
            if not entity:
                return
            watching = getattr(client, "watching", None)
            if callable(watching) and not watching(entity):
                return
            current = (client.state(entity) or {}).get("state")
            task = asyncio.create_task(self._run_ha_event(entity, previous, current))
            jobs.add(task)
            task.add_done_callback(jobs.discard)

        client._handle = handle
        domains = self.engine.watched_domains()
        if domains:
            client.watch(self.engine.watched_entities(), domains=domains)
        else:
            client.watch(self.engine.watched_entities())
