# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The voice engine's control API for Homespeak core: localhost only, with a per-boot token the supervisor writes
to the run directory. Core calls POST /reload after it saves an agent or a device's agent; GET /status feeds its
Devices page; POST /chat, /chat/audio, /speak and /speak/preview (the agent editor's voice preview) carry the page's chat with the agents (webchat.py), and the
websocket GET /chat/stream its tap to talk (the mic streamed in, the turn's events out); /voices lists,
enrolls and deletes voiceprints (speakers/); /restart stops it between turns and rings for the supervisor to
start again; /pair/* lists, approves and rejects pairing requests and lists and
revokes paired devices' tokens (pairing.py); /turns, /conversations, /timer-history and /costs read the turn log
for the Reports pages (turnlog/api.py). Nothing here is reachable from the LAN."""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import secrets
import signal
from pathlib import Path
from typing import Any, Callable

from aiohttp import web

from ..paths import run_dir
from .speech import mode as speech_mode

log = logging.getLogger(__name__)
DEFAULT_PORT = 8790
TOKEN_FILE = "control.token"
MAX_ENROLL_BYTES = 30 * 16000 * 2         # 30 s of recordings in all (the page sends three phrases)


def control_port() -> int:
    return int(os.environ.get("HOMESPEAK_CONTROL_PORT") or DEFAULT_PORT)


def token_path() -> Path:
    return run_dir() / TOKEN_FILE


def make_token(path: Path | None = None) -> str:
    """A new per-boot token, readable only by the app's user (the supervisor calls this once at start)."""
    path = path or token_path()
    d = path.parent
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(d)
    import stat
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise SystemExit(f"{d} must be a directory of this user with mode 700 (HOMESPEAK_RUN)")
    tok = secrets.token_urlsafe(32)
    tmp = d / f".{TOKEN_FILE}.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok)
    os.replace(tmp, path)
    return tok


def read_token(path: Path | None = None) -> str:
    try:
        return (path or token_path()).read_text().strip()
    except OSError:
        return ""


# A restart waits for turns and rings to end: an alarm nobody stops rings for ALARM_RING_MAX_S (10 minutes), so wait a
# little longer than that, then restart anyway.
RESTART_WAIT_S = 660.0
RESTART_POLL_S = 0.25


def _local_q(req: web.Request) -> str:
    """A web chat recording's or stream's `local_speech=1` (D155): test traffic, local speech only."""
    return "requested" if req.query.get("local_speech") in ("1", "true") else ""


def control_app(server: Any, load: Callable[[], Any], token: str) -> web.Application:
    """`server` is the voice Server; `load()` reads the config again (raises ConfigError on a bad one)."""

    @web.middleware
    async def guard(req: web.Request, handler):
        got = req.headers.get("Authorization", "")
        if not token or not hmac.compare_digest(got.encode(), f"Bearer {token}".encode()):
            raise web.HTTPUnauthorized(text="control token")
        return await handler(req)

    async def reload(req: web.Request) -> web.Response:
        try:
            new = load()
        except Exception as e:  # noqa: BLE001 - a bad config is reported, the running one is kept
            log.warning("reload refused: %s", e)
            return web.json_response({"ok": False, "error": str(e)}, status=422)
        return web.json_response(await server.reload(new))

    async def status(req: web.Request) -> web.Response:
        return web.json_response(server.status())

    restart_tasks: set[asyncio.Task[None]] = set()

    async def restart(req: web.Request) -> web.Response:
        """A key or a calendar changed under Integrations, or Restart the voice engine on the web page (#3): the
        environment and the services are read at start, so the voice engine stops and the supervisor starts it again,
        with the new keys. It stops between turns: it waits while any device has a turn under way or a timer or alarm
        ringing (server.busy()), up to RESTART_WAIT_S. A second press while one waits joins it. Devices relink on
        their own."""
        busy = server.busy()
        if restart_tasks:
            return web.json_response({"ok": True, "busy": busy, "waiting": bool(busy), "already": True})

        async def later() -> None:
            for _ in range(int(RESTART_WAIT_S / RESTART_POLL_S)):
                if not server.busy():
                    break
                await asyncio.sleep(RESTART_POLL_S)
            log.info("restarting for new settings (asked from the web page)")
            os.kill(os.getpid(), signal.SIGTERM)
        task = asyncio.get_running_loop().create_task(later())
        restart_tasks.add(task)
        task.add_done_callback(restart_tasks.discard)
        return web.json_response({"ok": True, "busy": busy, "waiting": bool(busy)})

    async def _chat(req: web.Request, local: str = "", **kw: Any) -> web.StreamResponse:
        """One chat message; its events as NDJSON lines, sent as they happen."""
        from .webchat import ChatError
        chat = getattr(server, "webchat", None)
        if chat is None:
            return web.json_response({"ok": False, "error": "chat isn't available"}, status=503)
        resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson", "Cache-Control": "no-store"})
        await resp.prepare(req)

        async def send(ev: dict[str, Any]) -> None:
            await resp.write((json.dumps(ev) + "\n").encode())
        try:
            with speech_mode.local_speech(local):
                await chat.run(send, **kw)
        except ChatError as e:
            await send({"t": "error", "message": str(e)})
        except Exception as e:  # noqa: BLE001
            log.exception("web chat")
            await send({"t": "error", "message": f"{type(e).__name__}"})
        await resp.write_eof()
        return resp

    async def chat_text(req: web.Request) -> web.StreamResponse:
        b = await req.json()
        return await _chat(req, user=str(b.get("user") or ""), agent=b.get("agent") or None,
                           conversation=str(b.get("conversation") or "web"), text=str(b.get("text") or ""),
                           local="requested" if b.get("local_speech") is True else "")

    async def chat_audio(req: web.Request) -> web.StreamResponse:
        from .webchat import MAX_AUDIO_BYTES
        pcm = await req.content.read(MAX_AUDIO_BYTES + 1)
        return await _chat(req, user=req.query.get("user") or "", agent=req.query.get("agent") or None,
                           conversation=req.query.get("conversation") or "web", pcm=pcm,
                           local=_local_q(req))

    async def chat_stream(req: web.Request) -> web.StreamResponse:
        """Tap to talk: binary messages are the mic (16 kHz mono 16-bit PCM, any even size), text messages
        {"t": "stop"} (send what was said now) and {"t": "cancel"} (drop the turn); the turn's events come back as
        JSON text messages, "listened" when the mic is no longer wanted, and the socket closes after "done" or
        "error". Closing it early cancels the turn."""
        from .webchat import ChatError, Listening
        chat = getattr(server, "webchat", None)
        if chat is None:
            return web.json_response({"ok": False, "error": "chat isn't available"}, status=503)
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 16)
        await ws.prepare(req)
        socks = getattr(server, "sockets", None)
        if socks is not None:
            socks.add(ws)          # closed on shutdown with the devices' links (app.py close_links)
        listening = Listening()

        async def send(ev: dict[str, Any]) -> None:
            if not ws.closed:
                await ws.send_str(json.dumps(ev))

        async def run() -> None:
            try:
                with speech_mode.local_speech(_local_q(req)):
                    await chat.run(send, user=req.query.get("user") or "", agent=req.query.get("agent") or None,
                                   conversation=req.query.get("conversation") or "web", listening=listening)
            except ChatError as e:
                await send({"t": "error", "message": str(e)})
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.exception("web chat stream")
                await send({"t": "error", "message": f"{type(e).__name__}"})

        async def read() -> None:
            async for m in ws:
                if m.type == web.WSMsgType.BINARY:
                    if len(m.data) % 2 == 0:
                        listening.feed(m.data)
                elif m.type == web.WSMsgType.TEXT:
                    try:
                        t = (json.loads(m.data) or {}).get("t")
                    except (ValueError, AttributeError):
                        t = None
                    if t == "stop":
                        listening.end()
                    elif t == "cancel":
                        return
            # the page went away (or cancelled): the turn goes with it

        turn, reader = asyncio.create_task(run()), asyncio.create_task(read())
        try:
            await asyncio.wait({turn, reader}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            listening.end()
            for t in (turn, reader):
                if not t.done():
                    t.cancel()
            await asyncio.gather(turn, reader, return_exceptions=True)
            await ws.close()
        return ws

    async def chat_me(req: web.Request) -> web.Response:
        """Who a web sign-in is (speakers/identity.py, D56): the person it maps to and how to say them, or null."""
        from .speakers.identity import login_person
        chat = getattr(server, "webchat", None)
        if chat is None:
            return web.json_response({"ok": False, "error": "chat isn't available"}, status=503)
        user = req.query.get("user") or ""
        person = login_person(chat.hub.services.features, user)
        return web.json_response({"ok": True, "user": user, "person": person,
                                  "say": chat._say(person) if person else None})

    async def speak(req: web.Request) -> web.Response:
        from .webchat import ChatError
        chat = getattr(server, "webchat", None)
        if chat is None:
            return web.json_response({"ok": False, "error": "chat isn't available"}, status=503)
        b = await req.json()
        try:
            with speech_mode.local_speech("requested" if b.get("local_speech") is True else ""):
                wav = await chat.speak(b.get("agent") or None, str(b.get("text") or ""), user=b.get("user"))
        except ChatError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=422)
        except Exception as e:  # noqa: BLE001
            log.warning("web chat speech: %s", e)
            return web.json_response({"ok": False, "error": f"speech failed ({type(e).__name__})"}, status=502)
        return web.Response(body=wav, content_type="audio/wav")

    async def speak_preview(req: web.Request) -> web.Response:
        """The agent editor's voice preview (D66): {agent, tts, text}, with tts the form's unsaved voice. Core
        checks who may ask, caches and rate-limits; this only speaks. A provider failure is a 502 whose error the
        page shows as it is."""
        from .agents import AgentError, preview_tts
        from .webchat import ChatError
        chat = getattr(server, "webchat", None)
        if chat is None:
            return web.json_response({"ok": False, "error": "chat isn't available"}, status=503)
        b = await req.json()
        try:
            tts = preview_tts(b.get("tts"))
            wav = await chat.preview(b.get("agent") or None, tts, str(b.get("text") or ""), user=b.get("user"))
        except (AgentError, ChatError) as e:
            return web.json_response({"ok": False, "error": str(e)}, status=422)
        except Exception as e:  # noqa: BLE001 - the provider's own words (a bad voice id, no credit, no key)
            log.warning("voice preview: %s", e)
            return web.json_response({"ok": False, "error": str(e)[:300] or type(e).__name__}, status=502)
        return web.Response(body=wav, content_type="audio/wav")

    # ------------------------------------------------------------------ events (core's /api/events, events/)
    async def events_post(req: web.Request) -> web.Response:
        """{"via": who sent it (core sets it from the token or the person), "event": the caller's body}."""
        from ..events import EventError, parse_event
        try:
            b = await req.json()
        except ValueError:
            return web.json_response({"ok": False, "error": "body must be JSON"}, status=400)
        hub = server.hub
        reach = (b or {}).get("reach")
        if reach not in (None, "banner_now"):
            return web.json_response({"ok": False, "error": "reach must be banner_now"}, status=422)
        try:
            ev = parse_event((b or {}).get("event"), str((b or {}).get("via") or ""), server.services.now())
        except EventError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=422)
        skipped: dict[str, list[str]] = {}
        if reach == "banner_now":
            # a banner for every screen (MQTT `to: all`, D135; core's /api/events never sets reach): only the screens
            # named that are linked now and draw banners, and only those, so one linking later doesn't get it
            if ev.show != "banner" or not ev.to:
                return web.json_response({"ok": False, "error": "reach banner_now is for a banner to named screens"},
                                         status=422)
            ev.to, skipped = hub.banner_now(ev.to)
            if not ev.to:
                return web.json_response({"ok": True, "id": None, "delivered": [], "queued": [], "failed": [],
                                          "skipped": skipped}, status=202)
        targets = [n for n in hub.known_screens() if hub.event_for_screen(ev, n)]
        _, shown = await hub.events.put(ev)
        shown = shown or {}
        # delivered: the linked screens that took it; queued: known screens offline now (they get it when they
        # link, while it is up); failed: linked but didn't take it in time (they get it when they relink)
        return web.json_response({"ok": True, "id": ev.id, "delivered": shown.get("delivered", []),
                                  "queued": [n for n in targets if n not in hub.displays()],
                                  "failed": shown.get("failed", []), **({"skipped": skipped} if reach else {})},
                                 status=202)

    async def doorbell_post(req: web.Request) -> web.Response:
        """{"skip": [voice device names]}: the screen engine says the doorbell rang; the voice devices' rings show
        it (#95). `skip`: quiet devices at night."""
        try:
            b = await req.json()
        except ValueError:
            b = {}
        skip = (b or {}).get("skip") or []
        if not isinstance(skip, list):
            return web.json_response({"ok": False, "error": "skip must be a list"}, status=422)
        sent = await server.hub.doorbell([str(x) for x in skip])
        return web.json_response({"ok": True, "sent": sent})

    async def events_get(req: web.Request) -> web.Response:
        hub = server.hub
        if req.query.get("active") in ("1", "true", "yes"):
            return web.json_response({"ok": True, "events": [e.as_dict() for e in hub.events.active()]})
        return web.json_response({"ok": True, "events": hub.events.history()})

    async def events_delete(req: web.Request) -> web.Response:
        eid = req.match_info.get("eid") or ""
        events = server.hub.events
        if eid:
            gone = await events.close([eid], "deleted")
        elif req.query.get("dedupe"):
            gone = await events.close_dedupe(req.query["dedupe"])
        else:
            return web.json_response({"ok": False, "error": "name an event id or ?dedupe="}, status=422)
        if not gone:
            return web.json_response({"ok": False, "error": "no such event up"}, status=404)
        return web.json_response({"ok": True, "closed": [e.id for e in gone]})

    async def events_ack(req: web.Request) -> web.Response:
        """Got it on a screen Homespeak doesn't draw (the NSPanel add-on, #97): as a screen's notice.ack."""
        try:
            b = await req.json()
        except ValueError:
            b = {}
        by = str((b or {}).get("by") or "")[:64]
        gone = await server.hub.events.close([req.match_info["eid"]], "acked", by=by)
        if not gone:
            return web.json_response({"ok": False, "error": "no such event up"}, status=404)
        return web.json_response({"ok": True, "closed": [e.id for e in gone]})

    # ---- timers and alarms for screens Homespeak doesn't draw (#97): list them, Stop, Snooze, +1 min
    def _timer_out(t: Any) -> dict[str, Any]:
        d = server.hub._dev(t.device)
        return {**t.public(), "device": t.device, "room": (d.room if d else "") or ""}

    async def _body(req: web.Request) -> dict[str, Any]:
        try:
            b = await req.json()
        except ValueError:
            return {}
        return b if isinstance(b, dict) else {}

    async def timers_get(req: web.Request) -> web.Response:
        store = server.services.timers
        return web.json_response({"ok": True, "now": store.now(),
                                  "timers": [_timer_out(t) for t in store.list(order="set")]})

    async def timers_stop(req: web.Request) -> web.Response:
        ids = (await _body(req)).get("ids")
        if not isinstance(ids, list) or not ids:
            return web.json_response({"ok": False, "error": "ids: the ringing timers to stop"}, status=422)
        gone = await server.services.timers.dismiss_ids([str(i) for i in ids])
        return web.json_response({"ok": True, "stopped": [t.id for t in gone]})

    async def timers_snooze(req: web.Request) -> web.Response:
        from .tools.timer_tools import snooze
        t = server.services.timers.get(str((await _body(req)).get("id") or ""))
        if t is None or not t.ringing:
            return web.json_response({"ok": False, "error": "no such ring"}, status=404)
        alarms = await snooze(server.services.timers, t.device)   # as the device's own Snooze button
        return web.json_response({"ok": True, "snoozed": [a.name for a in alarms]})

    async def timers_extend(req: web.Request) -> web.Response:
        b = await _body(req)
        try:
            secs = float(b.get("s") or 60)
        except (TypeError, ValueError):
            return web.json_response({"ok": False, "error": "s: seconds"}, status=422)
        t = await server.services.timers.extend(str(b.get("id") or ""), secs)
        if t is None:
            return web.json_response({"ok": False, "error": "no such timer (an alarm snoozes instead)"}, status=404)
        return web.json_response({"ok": True, "timer": _timer_out(t)})

    async def screen_mute(req: web.Request) -> web.Response:
        """Mute a satellite from a protocol 1.0 mute tile. `state` null toggles the screen's own bit."""
        body = await req.json()
        satellite = str(body.get("satellite") or "")
        if not satellite:
            return web.json_response({"ok": False, "error": "satellite is required"}, status=422)
        if "state" not in body or body.get("state") is None:
            on = not bool(server.hub._screen_mute.get(satellite, False))
        else:
            on = bool(body.get("state"))
        await server.hub.apply_screen_mute(satellite, on)
        return web.json_response({"ok": True, "satellite": satellite, "state": on})

    # ------------------------------------------------------------------ pairing (voice/pairing.py)
    def _pairing():
        p = getattr(server, "pairing", None)
        if p is None:
            raise web.HTTPServiceUnavailable(text="pairing isn't set up in the voice engine")
        return p

    async def pair_pending(req: web.Request) -> web.Response:
        from .mdns import short_pin
        # the server's short pin: the page shows it beside each code, and a device shows the one it pinned
        return web.json_response({"ok": True, "pending": _pairing().pending(),
                                  "pin": short_pin(getattr(server, "tls_pin", "") or "")})

    async def pair_slots(req: web.Request) -> web.Response:
        """Who already holds a voice or screen name (before core saves anything)."""
        _pairing()
        also = tuple(n for n in (req.query.get("also") or "").split(",") if n)
        return web.json_response({"ok": True, **server.slot_users(req.query.get("voice") or "",
                                                                  req.query.get("screen") or "",
                                                                  req.query.get("hw") or "", also)})

    async def pair_approve(req: web.Request) -> web.Response:
        """Core has already saved the device (and reloaded us, so its names are known); mint and send the token."""
        _pairing()
        try:
            b = await req.json()
        except ValueError:
            b = None
        if not isinstance(b, dict):
            return web.json_response({"ok": False, "error": "body must be a JSON object"}, status=400)
        from .pairing import SlotInUse
        also = tuple(str(n) for n in (b.get("also") if isinstance(b.get("also"), list) else []) if n)
        try:
            rec = await server.approve_pair(req.match_info["rid"], str(b.get("code") or ""), str(b.get("device") or ""),
                                            str(b.get("voice") or ""), str(b.get("screen") or ""),
                                            str(b.get("by") or "page")[:64], replace=bool(b.get("replace")),
                                            also=also)
        except SlotInUse as e:
            return web.json_response({"ok": False, "error": str(e), "in_use": e.users}, status=409)
        except KeyError:
            return web.json_response({"ok": False, "error": "that pairing request is gone (expired, or the device "
                                                            "left)"}, status=404)
        except ValueError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=422)
        return web.json_response({"ok": True, "token": rec.public()})

    async def pair_reject(req: web.Request) -> web.Response:
        ok = _pairing().reject(req.match_info["rid"])
        return web.json_response({"ok": ok}, status=200 if ok else 404)

    async def pair_tokens(req: web.Request) -> web.Response:
        return web.json_response({"ok": True, "tokens": _pairing().store.list(req.query.get("device") or None)})

    async def pair_revoke(req: web.Request) -> web.Response:
        _pairing()
        ids = await server.revoke_tokens(tid=req.match_info["tid"])
        return web.json_response({"ok": bool(ids), "revoked": ids}, status=200 if ids else 404)

    async def pair_revoke_device(req: web.Request) -> web.Response:
        _pairing()
        device = req.query.get("device") or ""
        if not device:
            return web.json_response({"ok": False, "error": "device is required"}, status=400)
        return web.json_response({"ok": True, "revoked": await server.revoke_tokens(device=device)})

    # ------------------------------------------------------------------ voices (speaker recognition, #14)
    def _speakers():
        sp = getattr(server.services, "speakers", None) if hasattr(server, "services") else None
        if sp is None:
            raise web.HTTPServiceUnavailable(text="speaker recognition isn't set up in the voice engine")
        return sp

    async def voices(req: web.Request) -> web.Response:
        import asyncio
        from .speakers import commands
        from .speakers.model import available
        sp = _speakers()
        ok = await asyncio.to_thread(lambda: sp.available)
        why = "" if ok else (available()[1] or "the speaker model didn't load")
        st = sp.settings()
        known = commands.people(server.services.features, sp.store.people)
        return web.json_response({
            "available": ok, "why": why, "active": sp.active,
            "enrolled": sp.store.summary(),
            "people": [{"person": k, "say": v["say"]} for k, v in sorted(known.items())],
            "phrases": commands.PHRASES, "needed": commands.NEEDED,
            "settings": {"enabled": st.enabled, "threshold": st.threshold, "margin": st.margin,
                         "min_seconds": st.min_seconds, "voice_enrollment": st.voice_enrollment}})

    async def voice_enroll(req: web.Request) -> web.Response:
        """The page's recordings (16 kHz mono PCM16, one after another; `clips` gives each one's bytes)."""
        from .speakers.store import KEY_RE
        sp = _speakers()
        person = req.match_info["person"]
        if not KEY_RE.match(person):
            return web.json_response({"ok": False, "error": "a person is a short lower-case name"}, status=422)
        body = await req.read()           # client_max_size (2 MB) caps it; MAX_ENROLL_BYTES below
        try:
            sizes = [int(x) for x in (req.query.get("clips") or "").split(",") if x]
        except ValueError:
            sizes = []
        if not sizes or sum(sizes) != len(body) or len(body) > MAX_ENROLL_BYTES or any(n % 2 or n <= 0 for n in sizes):
            return web.json_response({"ok": False, "error": "clips must give each recording's length in bytes"},
                                     status=422)
        clips, at = [], 0
        for n in sizes:
            clips.append(body[at:at + n])
            at += n
        user = (req.query.get("user") or "page")[:64]
        r = await sp.enroll(person, clips, f"web:{user}", replace=True)
        log.info("voices: %s enrolled %s from the page: %s", user, person, r.reason)
        return web.json_response({"ok": r.ok, "reason": r.reason, "other": r.other, "samples": r.samples,
                                  "seconds": round(r.seconds, 1)}, status=200 if r.ok else 422)

    async def voice_delete(req: web.Request) -> web.Response:
        sp = _speakers()
        ok = sp.delete(req.match_info["person"])
        return web.json_response({"ok": ok}, status=200 if ok else 404)

    # ------------------------------------------------------------------ Home Assistant registries (Areas & Entities)
    entity_cache: dict[str, Any] = {"at": 0.0, "rows": []}

    def _snapshot():
        from .ha.snapshot import Snapshot
        cfg = getattr(server, "cfg", None)
        data_dir = getattr(cfg, "data_dir", None)
        if not data_dir:
            return None
        p = Path(data_dir) / "ha_snapshot.json"
        if not p.exists():
            return None
        try:
            return Snapshot.load(p)
        except Exception as e:  # noqa: BLE001
            log.debug("ha snapshot read: %s", e)
            return None

    async def ha_areas(req: web.Request) -> web.Response:
        ha = getattr(server, "ha_client", None) or (
            getattr(server.services, "ha", None) if hasattr(server, "services") else None
        )
        if ha is not None and getattr(ha, "connected", False) and callable(getattr(ha, "command", None)):
            try:
                raw = await ha.command({"type": "config/area_registry/list"}, timeout=5.0)
                if isinstance(raw, list):
                    areas = sorted(
                        (
                            {"area_id": str(a.get("area_id") or ""), "name": str(a.get("name") or a.get("area_id") or "")}
                            for a in raw
                            if isinstance(a, dict) and (a.get("name") or a.get("area_id"))
                        ),
                        key=lambda x: x["name"].lower(),
                    )
                    return web.json_response({"ok": True, "online": True, "source": "ha", "areas": areas})
            except Exception as e:  # noqa: BLE001 - fall back to snapshot if HA is busy/offline
                log.debug("ha areas registry: %s", e)
        snap = _snapshot()
        if snap is not None and snap.areas:
            areas = sorted(
                ({"area_id": str(aid), "name": str(name or aid)} for aid, name in snap.areas.items()),
                key=lambda x: x["name"].lower(),
            )
            return web.json_response({"ok": True, "online": False, "source": "snapshot", "areas": areas})
        return web.json_response({"ok": True, "online": False, "source": "none", "areas": []})

    async def ha_entities(req: web.Request) -> web.Response:
        import time as _time
        ha = getattr(server, "ha_client", None) or (
            getattr(server.services, "ha", None) if hasattr(server, "services") else None
        )
        rows: list[dict[str, Any]] = []
        source = "none"
        online = False

        if ha is not None and getattr(ha, "connected", False) and callable(getattr(ha, "command", None)):
            now = _time.monotonic()
            if entity_cache["rows"] and now - entity_cache["at"] < 30.0:
                rows = entity_cache["rows"]
                source = "ha"
                online = True
            else:
                try:
                    raw = await ha.command({"type": "get_states"}, timeout=8.0)
                    if isinstance(raw, list):
                        rows = []
                        for s in raw:
                            if not isinstance(s, dict):
                                continue
                            eid = str(s.get("entity_id") or "")
                            if "." not in eid:
                                continue
                            attrs = s.get("attributes") if isinstance(s.get("attributes"), dict) else {}
                            # Never include coordinates/location attributes.
                            rows.append({
                                "entity_id": eid,
                                "domain": eid.split(".", 1)[0],
                                "name": str(attrs.get("friendly_name") or eid.split(".", 1)[1].replace("_", " ")),
                                "device_class": str(attrs.get("device_class") or ""),
                                "unit": str(attrs.get("unit_of_measurement") or ""),
                            })
                        rows.sort(key=lambda x: x["entity_id"])
                        entity_cache["at"] = now
                        entity_cache["rows"] = rows
                        source = "ha"
                        online = True
                except Exception as e:  # noqa: BLE001
                    log.debug("ha entities get_states: %s", e)

        if not rows:
            snap = _snapshot()
            if snap is not None and (snap.states or snap.entities):
                seen: set[str] = set()
                for eid in sorted(snap.all_entity_ids()):
                    if "." not in eid or eid in seen or not snap.enabled(eid):
                        continue
                    seen.add(eid)
                    st = snap.states.get(eid) or {}
                    attrs = st.get("attributes") if isinstance(st.get("attributes"), dict) else {}
                    rows.append({
                        "entity_id": eid,
                        "domain": eid.split(".", 1)[0],
                        "name": snap.friendly_name(eid),
                        "device_class": str(attrs.get("device_class") or ""),
                        "unit": str(attrs.get("unit_of_measurement") or ""),
                    })
                source = "snapshot"
            else:
                exp = getattr(getattr(server, "services", None), "exposure", None)
                if exp is not None and getattr(exp, "entities", None):
                    for eid, ent in sorted(exp.entities.items()):
                        rows.append({
                            "entity_id": eid,
                            "domain": getattr(ent, "domain", eid.split(".", 1)[0]),
                            "name": (getattr(ent, "names", None) or [eid])[0],
                            "device_class": "",
                            "unit": "",
                        })
                    source = "exposure"

        return web.json_response({"ok": True, "online": online, "source": source, "entities": rows})

    async def device_say(req: web.Request) -> web.Response:
        """{"text", "by"}: a typed command into the device's voice session, as if said there (D134; core checks who
        may ask). Answers when the turn is over: what was heard, said and done. 409 when the device can't take it."""
        from .devices.hub import TEXT_TURN_MAX, TextTurnRefused
        try:
            b = await req.json()
        except ValueError:
            b = None
        if not isinstance(b, dict):
            return web.json_response({"ok": False, "error": "a JSON object is needed"}, status=400)
        text = str(b.get("text") or "").strip()
        if not text or len(text) > TEXT_TURN_MAX:
            return web.json_response({"ok": False, "error": f"text is 1 to {TEXT_TURN_MAX} characters"}, status=400)
        try:
            out = await server.hub.text_turn(req.match_info["name"], text, by=str(b.get("by") or ""),
                                             local_speech=b.get("local_speech") is True)
        except TextTurnRefused as e:
            return web.json_response({"ok": False, "error": str(e), "code": e.code}, status=409)
        return web.json_response(out)

    async def device_test_mode(req: web.Request) -> web.Response:
        """{"minutes": n, "by"}: the device's test mode (D155): local speech only for n minutes (at most 120), 0 turns
        it off. Answers when it ends (epoch seconds, 0 for off)."""
        from .speech.mode import TEST_MODE_MAX_MIN
        try:
            b = await req.json()
        except ValueError:
            b = None
        if not isinstance(b, dict):
            return web.json_response({"ok": False, "error": "a JSON object is needed"}, status=400)
        name = req.match_info["name"]
        if name not in server.cfg.devices:
            return web.json_response({"ok": False, "error": f"{name} is not a voice device"}, status=404)
        m = b.get("minutes")
        if isinstance(m, bool) or not isinstance(m, (int, float)) or not (0 <= m <= TEST_MODE_MAX_MIN):
            return web.json_response({"ok": False, "error": f"minutes is 0 (off) to {TEST_MODE_MAX_MIN}"},
                                     status=400)
        until = server.hub.set_test_mode(name, float(m))
        if b.get("by"):
            log.info("%s: test mode set by %s", name, str(b["by"])[:64])
        return web.json_response({"ok": True, "device": name, "test_mode_until": until,
                                  "max_minutes": TEST_MODE_MAX_MIN})

    async def firmware_offer(req: web.Request) -> web.Response:
        """Core asks for an update offer (core/firmware_updates.py): checked here again for a busy device."""
        from pathlib import Path
        from .firmware import FirmwareOfferError, blocker
        b = await req.json()
        kind, device = str(b.get("kind") or ""), str(b.get("device") or "")
        why = blocker(server.hub, kind, device, server.services.now())
        if why:
            return web.json_response({"ok": False, "busy": why}, status=409)
        try:
            o = await server.firmware.offer(
                kind, device, Path(str(b.get("path") or "")), str(b.get("sha256") or ""), int(b.get("size") or 0),
                str(b.get("version") or ""), str(b.get("board") or ""), str(b.get("variant") or ""),
                base64.b64decode(str(b.get("manifest") or "")), str(b.get("sig") or ""), job=str(b.get("job") or ""))
        except (FirmwareOfferError, ValueError) as e:
            return web.json_response({"ok": False, "error": str(e)}, status=422)
        return web.json_response({"ok": True, "offer": o.public()})

    async def firmware_cancel(req: web.Request) -> web.Response:
        b = await req.json()
        return web.json_response({"ok": await server.firmware.cancel(str(b.get("id") or ""),
                                                                     str(b.get("why") or "cancelled"))})

    app = web.Application(middlewares=[guard], client_max_size=2 << 20)
    if hasattr(server, "close_links"):
        app.on_shutdown.append(server.close_links)     # its chat sockets too, after it stops listening
    # ---------------------------------------------------------------- the turn log (core's Conversations page)
    def _turnlog():
        return getattr(server, "turnlog", None)

    async def _turns_call(fn, req: web.Request) -> web.Response:
        from .turnlog import api as turns_api
        log_ = _turnlog()
        if log_ is None:
            return web.json_response({"ok": False, "error": "no turn log"}, status=503)
        try:
            return web.json_response(fn(log_, req.query))
        except ValueError as e:
            return turns_api.bad_request(e)

    async def turns_get(req: web.Request) -> web.Response:
        from .turnlog import api as turns_api
        return await _turns_call(turns_api.turns_page, req)

    async def conversations_get(req: web.Request) -> web.Response:
        from .turnlog import api as turns_api
        return await _turns_call(turns_api.sessions_page, req)

    async def timer_history_get(req: web.Request) -> web.Response:
        from .turnlog import api as turns_api
        return await _turns_call(turns_api.timers_page, req)

    async def costs_get(req: web.Request) -> web.Response:
        from .turnlog import api as turns_api
        tz = getattr(getattr(server, "cfg", None), "timezone", None)
        return await _turns_call(lambda log_, q: turns_api.cost_page(log_, q, tz), req)

    async def cost_sessions_get(req: web.Request) -> web.Response:
        from .turnlog import api as turns_api
        tz = getattr(getattr(server, "cfg", None), "timezone", None)
        return await _turns_call(lambda log_, q: turns_api.cost_sessions_page(log_, q, tz), req)

    async def conversation_get(req: web.Request) -> web.Response:
        from .turnlog import api as turns_api
        log_ = _turnlog()
        if log_ is None:
            return web.json_response({"ok": False, "error": "no turn log"}, status=503)
        out = turns_api.session_detail(log_, req.match_info["sid"])
        if out is None:
            return web.json_response({"ok": False, "error": "no such conversation"}, status=404)
        return web.json_response(out)

    async def turns_export(req: web.Request) -> web.StreamResponse:
        from .turnlog import api as turns_api
        log_ = _turnlog()
        if log_ is None:
            return web.json_response({"ok": False, "error": "no turn log"}, status=503)
        return await turns_api.export(req, log_)

    async def turn_audio(req: web.Request) -> web.StreamResponse:
        from .turnlog import api as turns_api
        log_ = _turnlog()
        p = turns_api.audio_file(log_, req.match_info["name"]) if log_ is not None else None
        if p is None:
            raise web.HTTPNotFound(text="no such audio (audio is kept for turns.keep_audio_days)")
        return web.FileResponse(p, headers={"Content-Type": "audio/wav", "Cache-Control": "private, max-age=3600"})

    app.router.add_get("/turns", turns_get)
    app.router.add_get("/turns/export", turns_export)
    app.router.add_get("/turns/audio/{name}", turn_audio)
    app.router.add_get("/conversations", conversations_get)
    app.router.add_get("/conversations/{sid}", conversation_get)
    app.router.add_get("/timer-history", timer_history_get)
    app.router.add_get("/costs", costs_get)
    app.router.add_get("/costs/sessions", cost_sessions_get)
    app.router.add_post("/devices/{name}/say", device_say)
    app.router.add_post("/devices/{name}/test-mode", device_test_mode)
    app.router.add_post("/firmware/offer", firmware_offer)
    app.router.add_post("/firmware/cancel", firmware_cancel)
    app.router.add_post("/reload", reload)
    app.router.add_post("/restart", restart)
    app.router.add_get("/status", status)
    app.router.add_post("/chat", chat_text)
    app.router.add_post("/chat/audio", chat_audio)
    app.router.add_get("/chat/stream", chat_stream)
    app.router.add_get("/chat/me", chat_me)
    app.router.add_post("/speak", speak)
    app.router.add_post("/speak/preview", speak_preview)
    app.router.add_post("/screen-mute", screen_mute)
    app.router.add_post("/events", events_post)
    app.router.add_post("/doorbell", doorbell_post)
    app.router.add_get("/events", events_get)
    app.router.add_delete("/events", events_delete)
    app.router.add_delete("/events/{eid}", events_delete)
    app.router.add_post("/events/{eid}/ack", events_ack)
    app.router.add_get("/timers", timers_get)
    app.router.add_post("/timers/stop", timers_stop)
    app.router.add_post("/timers/snooze", timers_snooze)
    app.router.add_post("/timers/extend", timers_extend)
    app.router.add_get("/pair/pending", pair_pending)
    app.router.add_get("/pair/slots", pair_slots)
    app.router.add_post("/pair/{rid}/approve", pair_approve)
    app.router.add_post("/pair/{rid}/reject", pair_reject)
    app.router.add_get("/pair/tokens", pair_tokens)
    app.router.add_delete("/pair/tokens", pair_revoke_device)
    app.router.add_delete("/pair/tokens/{tid}", pair_revoke)
    app.router.add_get("/voices", voices)
    app.router.add_post("/voices/{person}/enroll", voice_enroll)
    app.router.add_delete("/voices/{person}", voice_delete)
    async def ha_status(req: web.Request) -> web.Response:
        """Settings > Services > Home Assistant: connected or not, HA's version, how many entities HA has and how
        many voice uses. Never the token."""
        ha = getattr(server, "ha_client", None)
        snap = getattr(server, "_snap", None)
        cfg = getattr(server, "cfg", None)
        exp = getattr(getattr(server, "services", None), "exposure", None)
        return web.json_response({
            "ok": True, "connected": bool(getattr(ha, "connected", False)),
            "version": str(getattr(ha, "version", "") or ""), "url": str(getattr(cfg, "ha_url", "") or ""),
            "ha_entities": len(snap[1].all_entity_ids()) if snap else None,
            "voice_entities": len(getattr(exp, "entities", {}) or {}),
            "entity_error": str(getattr(server, "entity_error", "") or "")})

    async def ha_test(req: web.Request) -> web.Response:
        ha = getattr(server, "ha_client", None)
        if ha is None or not hasattr(ha, "check"):
            return web.json_response({"ok": False, "error": "no Home Assistant client"})
        return web.json_response(await ha.check())

    async def ha_catalog(req: web.Request) -> web.Response:
        """HA's areas, devices and entities for the Voice access page, read now (at most every 30 s). States keep
        only what the page and safe mode need: no coordinates (the snapshot never has them) and no other
        attributes."""
        snap, source = await server.ha_snapshot(max_age_s=0 if req.query.get("fresh") else 30.0)
        keep = ("friendly_name", "device_class", "entity_id")
        states = {eid: {"state": st.get("state"),
                        "attributes": {k: v for k, v in (st.get("attributes") or {}).items() if k in keep}}
                  for eid, st in snap.states.items()}
        return web.json_response({"ok": True, "source": source, "snapshot": {
            "areas": snap.areas, "device_area": snap.device_area, "devices": snap.devices,
            "entities": snap.entities, "states": states}})

    async def ha_assist(req: web.Request) -> web.Response:
        """What Home Assistant's own voice settings expose to Assist: the import's starting point."""
        ha = getattr(server, "ha_client", None)
        if ha is None or not getattr(ha, "connected", False) or not hasattr(ha, "assist_exposed"):
            return web.json_response({"ok": False, "error": "not connected to Home Assistant"})
        try:
            exposed = await ha.assist_exposed()
        except Exception as e:  # noqa: BLE001
            return web.json_response({"ok": False, "error": f"Home Assistant: {e}"})
        return web.json_response({"ok": True, "exposed": sorted(exposed)})

    app.router.add_get("/ha/status", ha_status)
    app.router.add_post("/ha/test", ha_test)
    app.router.add_get("/ha/catalog", ha_catalog)
    app.router.add_get("/ha/assist", ha_assist)
    app.router.add_get("/ha/areas", ha_areas)
    app.router.add_get("/ha/entities", ha_entities)
    return app


async def start_control(server: Any, load: Callable[[], Any], port: int | None = None,
                        token: str | None = None) -> web.AppRunner:
    token = token if token is not None else read_token()
    if not token:
        log.warning("control: no token in %s; core can't reload the voice engine", token_path())
    # a handler still running at shutdown (a chat turn) is cancelled after this: the supervisor waits 10 s
    runner = web.AppRunner(control_app(server, load, token), access_log=None, shutdown_timeout=2.0)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port or control_port()).start()
    log.info("control API on 127.0.0.1:%d", port or control_port())
    return runner
