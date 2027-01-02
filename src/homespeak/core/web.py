# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Homespeak core: the web page and its API (port 8780), the config store, the secrets store. It never talks to a
device; after a save it asks the voice engine to reload (localhost control API), which it does between turns."""
from __future__ import annotations

import asyncio
import hmac
import html
import json
import logging
import mimetypes
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

mimetypes.add_type("application/wasm", ".wasm")
mimetypes.add_type("font/ttf", ".ttf")

import aiohttp
from aiohttp import web

from .. import __version__
from ..paths import config_dir, data_dir
from ..screens.engine import screens_port
from ..voice.auth import hash_token, parse_tokens
from ..voice.control import control_port, read_token
from .capabilities import Seen as CapsSeen, resolve as resolve_caps
from .firmware import FirmwareFeed, parse_fw
from .firmware_updates import FirmwareUpdates, UpdateRefused
from .auth import COOKIE, Sessions, client_of, set_session_cookie
from .oidc import ERROR_MESSAGES, OIDCClient, OIDCConfig, OIDCError, clear_txn_cookie, safe_next, set_txn_cookie
from .integrations_api import IntegrationsAPI
from .secretstore import Secrets
from .store import Store, StoreError
from .previews import PreviewCache, PreviewLimit
from .voices import TTSVoiceCatalog

log = logging.getLogger("homespeak.core")
UI = Path(__file__).parent / "ui"
RELOAD_WAIT_S = 8.0
OPEN = (
    "/healthz",
    "/api/login",
    "/api/me",
    "/signin",
    "/auth/oidc/login",
    "/auth/oidc/callback",
    "/manifest.webmanifest",
    "/favicon.ico",
)
# A scoped API token can't read or change the settings (secrets, integrations, people, voiceprints, MCP servers),
# and no API token can talk to the agents: house control from the page is for a signed-in person (decisions.md D26).
# The way past /api/settings/ is a whole-API token (no `:scope`), Ryan's D137: it can do everything the Settings page
# can, the secrets and API_TOKENS included (set write-only, never read back). Nor can a token pair devices or see or
# revoke their tokens: letting a device in is for a signed-in person too, whatever the token's scope.
# /api/firmware/: stopping an update and checking the feed are for a person signed in on the page only, never an API
# token (docs/plans/firmware-updates.md). GET /api/firmware (the feed's status) is not under it.
# The ways past it are POST /api/firmware/update and PUT /api/firmware/settings with a whole-API token (no `:scope`),
# Ryan's D133: the API can start an update and turn a device's Updates from Homespeak on or off, as the Devices page
# does. A scoped token can do neither.
# A person on the page only: no API token, whatever its scope, reaches these (/api/voice-engine/ restarts it).
# /api/conversations: the turn log (transcripts, tool results, bedroom audio) is for a person on the page; a script
# reads the voice engine's own /api/turns with the admin password.
# /api/reports: what the turns cost and whom they were for (#141), the same.
# The one way past it is a token made with `--scope conversations` (D126): it reads the turn log (GET only, no audio)
# and nothing else, so a whole-API token still can't. CONVERSATIONS_READ is what it reads.
TOKEN_DENIED = ("/api/settings/", "/api/chat", "/api/pairing", "/api/firmware/", "/api/voice-engine/",
                "/api/conversations", "/api/reports")
FIRMWARE_UPDATE = "/api/firmware/update"
FIRMWARE_SETTINGS = "/api/firmware/settings"
SETTINGS = "/api/settings/"
# A typed command into a device's voice session (D134): a person on the page or a whole-API token (no `:scope`),
# never a scoped one, though `agents` otherwise opens /api/devices: this is talking to the agent on that device.
# a typed command, and a device's test mode (D155): a person on the page or a whole-API token, never a scoped one
DEVICE_SAY = re.compile(r"/api/devices/[^/]+/(?:say|test-mode)")
DEVICE_SAY_ANY = re.compile(r"/api/devices/.+/(?:say|test-mode)")    # what an encoded slash in the id decodes to
CONVERSATIONS_READ = re.compile(r"/api/conversations(/turns|/timers|/export|/(?!audio(/|$))[^/]+)?")
CHAT_MAX_TEXT = 1000
DEVICE_SAY_TIMEOUT_S = 180.0     # a typed command's turn: the answer, its tools and the reply played on the device
CHAT_MAX_AUDIO = 30 * 16000 * 2         # 30 s of 16 kHz mono PCM16 (a device turn is at most max_turn_seconds)
VOICE_MAX_AUDIO = 30 * 16000 * 2        # enrollment recordings, 30 s in all (under client_max_size)
PREVIEW_MAX_TEXT = 300                  # the agent editor's voice preview (D66): a sentence or two
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; img-src 'self' data:; "
                               "media-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
                               "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
}


_SCOPES = {"screens", "agents", "events", "timers", "conversations"}


def conversations_read(scopes: set[str], method: str, path: str) -> bool:
    """A `conversations` token's whole reach: GET (or HEAD) of the turn log's list, a conversation, its turns, the
    timer events and the export. Never a turn's audio, a write or anything else under TOKEN_DENIED."""
    return "conversations" in scopes and method in ("GET", "HEAD") and CONVERSATIONS_READ.fullmatch(path) is not None


def is_device_say(req: web.Request) -> bool:
    """The typed-command path (D134), on the decoded path or the raw one: `/api/devices/a%2Fb/say` decodes to a
    path DEVICE_SAY doesn't match but is still routed to it."""
    raw = req.raw_path.split("?", 1)[0]
    return bool(DEVICE_SAY.fullmatch(req.path) or DEVICE_SAY.fullmatch(raw) or DEVICE_SAY_ANY.fullmatch(req.path))


def firmware_by_token(scopes: set[str], method: str, path: str) -> bool:
    """A whole-API token (`*`) may start a firmware update and turn a device's updates on or off (D133): POST
    /api/firmware/update and PUT /api/firmware/settings, nothing else under /api/firmware/. A scoped token never can."""
    return "*" in scopes and (method, path) in (("POST", FIRMWARE_UPDATE), ("PUT", FIRMWARE_SETTINGS))


def settings_by_token(scopes: set[str], path: str) -> bool:
    """A whole-API token (`*`) may use everything under /api/settings/ (D137), as the Settings page does. A scoped
    token never can."""
    return "*" in scopes and path.startswith(SETTINGS)


def split_token_scope(raw: str) -> tuple[str, set[str]]:
    """`name=<64 hex>` is the whole API. `name=<64 hex>:screens+agents` is only those parts.

    The hash stays 64 hex characters, so an existing token with no colon keeps working. A trailing
    colon or an unknown name fails closed (the token matches and can call nothing).
    """
    text = (raw or "").strip().lower()
    if len(text) > 64 and text[64] == ":":
        raw_parts = [part.strip() for part in text[65:].split("+")]
        if not raw_parts or any(not part for part in raw_parts):
            return text[:64], set()
        names = set(raw_parts)
        if not names <= _SCOPES:
            return text[:64], set()
        return text[:64], names
    return text, {"*"}


async def _json_object(req: web.Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except (ValueError, aiohttp.ContentTypeError, UnicodeError):
        raise web.HTTPBadRequest(text="body must be a JSON object") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="body must be a JSON object")
    return body


def _is_token(req: web.Request) -> bool:
    """A caller with an API token (an agent or a script), not a signed-in person."""
    return str(req.get("user") or "").startswith("api:")


def _scoped_token(req: web.Request) -> bool:
    """An API token with a `:scope`: not the whole API, which may do what the Settings page does (D137)."""
    return _is_token(req) and "*" not in (req.get("scopes") or set())


def scope_allows(scopes: set[str], method: str, path: str) -> bool:
    """A token with no scope (`*`) can call anything except the paths in TOKEN_DENIED, which the guard checks
    first. `screens` is the screen API, screen history and reading devices. `agents` is the voice-agent API and
    voice access (which HA entities voice can use). `events` is /api/events (alerts on the screens)."""
    if "*" in scopes:
        return True
    allowed = False
    if "screens" in scopes:
        if path.startswith("/api/screens") or path == "/api/photos" or path == "/api/photos/albums":
            allowed = True
        elif (path == "/api/devices" or path.startswith("/api/devices/")) and method in ("GET", "HEAD"):
            allowed = True
        elif path.startswith("/api/ha/") and method in ("GET", "HEAD"):
            allowed = True
        elif path == "/api/history" and method in ("GET", "HEAD"):
            allowed = True
        elif path.startswith("/api/history/") and path.endswith("/restore") and method == "POST":
            allowed = True
    if "events" in scopes and (path == "/api/events" or path.startswith("/api/events/")):
        allowed = True    # alerts for the screens (D54; Home Assistant uses MQTT since D141): post, list and take them down
    if "timers" in scopes and (path == "/api/timers" or path.startswith("/api/timers/")):
        allowed = True    # the house's timers and rings, Stop, Snooze, +1 min (a screen we don't draw, #97)
    if "agents" in scopes:
        if path.startswith("/api/agents") or path == "/api/default-agent" or path.startswith("/api/devices") or path == "/api/tts-voices":
            allowed = True
        elif path.startswith("/api/ha/") and method in ("GET", "HEAD"):
            allowed = True
        elif path == "/api/history" or (path.startswith("/api/history/") and path.endswith("/restore")):
            allowed = True
        elif path == "/api/voice-access" or path == "/api/voice-access/import":
            allowed = True        # voice access, as the page changes it (D69); never a script (voice_access.py)
    return allowed


def _caps(name: str, dev: Any) -> list[str]:
    from ..voice.config import ConfigError, device_capabilities
    try:
        return device_capabilities(name, dev)
    except ConfigError:
        return []


def _safe_caps(device: Any, **kw: Any) -> dict[str, Any]:
    """core/capabilities.py's answer for one device; {} (the page then hides nothing) when what it said can't be
    read, so one odd hello never breaks the Devices page for the others."""
    try:
        return resolve_caps(**kw)
    except Exception:  # noqa: BLE001 - a device's own words: log them, never fail the page
        log.exception("capabilities: could not resolve %s", device)
        return {}


def web_port() -> int:
    return int(os.environ.get("HOMESPEAK_WEB_PORT") or 8780)


class Core:
    def __init__(self, store: Store, secrets: Secrets, sessions: Sessions, control_url: str | None = None,
                 screens_url: str | None = None, oidc: OIDCClient | None = None,
                 tts_voices: TTSVoiceCatalog | None = None, firmware: FirmwareFeed | None = None):
        self.store = store
        # in memory and never polling unless given one (make_core gives the real one, in data/firmware)
        self.firmware = firmware if firmware is not None else FirmwareFeed(None)
        # what each device last said it can do (data/devices/caps.json), next to data/firmware
        self.caps_seen = CapsSeen(self.firmware.root.parent / "devices" if self.firmware.root else None)
        self.updates = FirmwareUpdates(self.firmware.root, self.firmware, self._control_for_updates,
                                       self.voice_status, self.screens_status)
        self.secrets = secrets
        self.sessions = sessions
        self.oidc = oidc if oidc is not None else OIDCClient(OIDCConfig())
        self.tts_voices = tts_voices if tts_voices is not None else TTSVoiceCatalog(secrets)
        self.control_url = control_url or f"http://127.0.0.1:{control_port()}"
        self.screens_url = (screens_url or f"http://127.0.0.1:{screens_port()}").rstrip("/")
        self.started = time.time()
        self._pending: set[asyncio.Task] = set()
        self.previews = PreviewCache()
        self.preview_limit = PreviewLimit()
        from .evals_api import AgentEvals
        self.evals = AgentEvals(self)          # Run evals on the agent page (#2)

    # ------------------------------------------------------------------ the voice engine
    async def _control(self, method: str, path: str, timeout: float) -> dict[str, Any]:
        tok = read_token()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
            async with s.request(method, self.control_url + path, headers={"Authorization": f"Bearer {tok}"}) as r:
                body = await r.json(content_type=None)
                if r.status >= 400 and isinstance(body, dict):
                    body.setdefault("ok", False)
                return body

    async def voice_status(self) -> dict[str, Any] | None:
        try:
            return await self._control("GET", "/status", 3)
        except Exception as e:  # noqa: BLE001
            log.debug("voice status: %s", e)
            return None

    async def reload_voice(self) -> dict[str, Any]:
        """Ask the voice engine to reload; it waits for any turn under way. If that takes longer than a few
        seconds the page is told it will apply when the conversation ends (the request carries on)."""
        task = asyncio.ensure_future(self._control("POST", "/reload", 600))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        try:
            return await asyncio.wait_for(asyncio.shield(task), RELOAD_WAIT_S)
        except asyncio.TimeoutError:
            return {"ok": True, "pending": True, "note": "applies when the conversation under way ends"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"voice engine not reachable: {e}"}

    async def _control_json(self, method: str, path: str, body: dict[str, Any] | None,
                            timeout: float) -> tuple[int, dict[str, Any]]:
        """A control API call with a JSON body: (status, body). 503 when the voice engine doesn't answer."""
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
                kw: dict[str, Any] = {"json": body} if body is not None else {}
                async with s.request(method, self.control_url + path,
                                     headers={"Authorization": f"Bearer {read_token()}"}, **kw) as r:
                    try:
                        data = await r.json(content_type=None)
                    except ValueError:
                        data = None
                    if not isinstance(data, dict):
                        data = {"ok": r.status < 400, "error": r.reason}
                    if r.status >= 400:
                        data.setdefault("ok", False)
                    return r.status, data
        except Exception as e:  # noqa: BLE001
            return 503, {"ok": False, "error": f"voice engine not reachable: {e}"}

    # ------------------------------------------------------------------ chat with the agents (voice/webchat.py)
    async def _relay(self, req: web.Request, path: str, body: bytes, ctype: str) -> web.StreamResponse:
        """Pass a chat message to the voice engine and its NDJSON events back to the page as they come."""
        headers = {"Authorization": f"Bearer {read_token()}", "Content-Type": ctype}
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300, sock_read=120))
        try:
            r = await session.post(self.control_url + path, data=body, headers=headers)
        except Exception as e:  # noqa: BLE001
            await session.close()
            return web.json_response({"ok": False, "error": f"voice engine not reachable: {e}"}, status=503)
        try:
            if r.status >= 400:
                return web.json_response({"ok": False, "error": (await r.text())[:300] or r.reason}, status=502)
            resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson", "Cache-Control": "no-store",
                                               "X-Accel-Buffering": "no", **SECURITY_HEADERS})
            await resp.prepare(req)
            async for chunk in r.content.iter_any():
                await resp.write(chunk)
            await resp.write_eof()
            return resp
        finally:
            r.release()
            await session.close()

    async def chat(self, req: web.Request) -> web.StreamResponse:
        b = await req.json()
        text = str((b or {}).get("text") or "")
        if not text.strip() or len(text) > CHAT_MAX_TEXT:
            raise web.HTTPBadRequest(text=f"a message is 1 to {CHAT_MAX_TEXT} characters")
        body = json.dumps({"user": req["user"], "agent": b.get("agent") or None, "text": text,
                           "conversation": str(b.get("conversation") or "web")[:64],
                           **({"local_speech": True} if b.get("local_speech") is True else {})}).encode()
        log.info("chat from %s to %s", req["user"], b.get("agent") or "the default agent")
        return await self._relay(req, "/chat", body, "application/json")

    async def chat_audio(self, req: web.Request) -> web.StreamResponse:
        """Push to talk: the page's recording as 16 kHz mono 16-bit PCM, transcribed by the agent's own speech to
        text, as a device's would be."""
        pcm = await req.read()
        if not pcm or len(pcm) > CHAT_MAX_AUDIO or len(pcm) % 2:
            raise web.HTTPBadRequest(text="a recording is 16 kHz mono 16-bit PCM, at most 30 seconds")
        q = urlencode({"user": req["user"], "agent": req.query.get("agent") or "",
                       "conversation": (req.query.get("conversation") or "web")[:64],
                       **({"local_speech": "1"} if req.query.get("local_speech") in ("1", "true") else {})})
        return await self._relay(req, f"/chat/audio?{q}", pcm, "application/octet-stream")

    async def chat_stream(self, req: web.Request) -> web.StreamResponse:
        """Tap to talk (websocket): the page's first message is {"t": "start", "csrf", "agent", "conversation"}, sent
        once the mic is on; then its mic (16 kHz mono 16-bit PCM, binary) and "stop" / "cancel" go to the voice
        engine's /chat/stream, and the turn's events (partial words, heard, listened, reply, done) come back as they
        happen. Signed-in people only (the guard: an API token can't reach /api/chat); a websocket can't carry
        headers, so the CSRF token comes in the first message."""
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 16)
        await ws.prepare(req)

        async def fail(message: str) -> web.WebSocketResponse:
            if not ws.closed:
                await ws.send_str(json.dumps({"t": "error", "message": message}))
                await ws.close()
            return ws
        try:
            first = await ws.receive(timeout=60)
            start = json.loads(first.data) if first.type == web.WSMsgType.TEXT else {}
        except (asyncio.TimeoutError, ValueError, TypeError):
            start = {}
        if not isinstance(start, dict) or start.get("t") != "start":
            return await fail("the page didn't start the turn; reload it")
        if not self.sessions.check_csrf(req.cookies.get(COOKIE), start.get("csrf")):
            return await fail("bad or missing CSRF token; reload the page")
        q = urlencode({"user": req["user"], "agent": str(start.get("agent") or ""),
                       "conversation": str(start.get("conversation") or "web")[:64],
                       **({"local_speech": "1"} if start.get("local_speech") is True else {})})
        log.info("voice chat from %s to %s", req["user"], start.get("agent") or "the default agent")
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=10))
        try:
            try:
                up = await session.ws_connect(f"{self.control_url}/chat/stream?{q}", heartbeat=20,
                                              headers={"Authorization": f"Bearer {read_token()}"},
                                              max_msg_size=1 << 20)
            except Exception as e:  # noqa: BLE001
                return await fail(f"voice engine not reachable ({type(e).__name__})")

            async def page_to_engine() -> None:
                taken = 0
                async for m in ws:
                    if m.type == web.WSMsgType.BINARY:
                        taken += len(m.data)
                        if taken <= CHAT_MAX_AUDIO + 64000:     # the engine ends the turn at its own cap
                            await up.send_bytes(m.data)
                    elif m.type == web.WSMsgType.TEXT:
                        try:
                            t = (json.loads(m.data) or {}).get("t")
                        except (ValueError, AttributeError):
                            continue
                        if t in ("stop", "cancel"):
                            await up.send_str(json.dumps({"t": t}))
                        if t == "cancel":
                            return

            async def engine_to_page() -> None:
                async for m in up:
                    if m.type == aiohttp.WSMsgType.TEXT:
                        await ws.send_str(m.data)
                    elif m.type == aiohttp.WSMsgType.ERROR:
                        return
            tasks = [asyncio.create_task(page_to_engine()), asyncio.create_task(engine_to_page())]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await up.close()
        finally:
            await session.close()
        await ws.close()
        return ws

    async def chat_me(self, req: web.Request) -> web.Response:
        """Who the signed-in account is to the agents (a person in voice.yaml, D56), for "Signed in as" on Talk."""
        q = urlencode({"user": req["user"]})
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
                async with s.get(f"{self.control_url}/chat/me?{q}",
                                 headers={"Authorization": f"Bearer {read_token()}"}) as r:
                    body = await r.json(content_type=None)
                    if r.status >= 400 or not isinstance(body, dict):
                        raise ValueError((body or {}).get("error") if isinstance(body, dict) else r.reason)
        except Exception as e:  # noqa: BLE001 - the page still works; it just can't say who
            return web.json_response({"ok": False, "user": req["user"], "person": None, "say": None,
                                      "error": f"voice engine not reachable ({type(e).__name__})"})
        return web.json_response({"ok": True, "user": req["user"], "person": body.get("person"),
                                  "say": body.get("say")})

    async def chat_speak(self, req: web.Request) -> web.Response:
        """A reply in the agent's voice (WAV)."""
        b = await req.json()
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as s:
                async with s.post(self.control_url + "/speak", json={"agent": b.get("agent"), "text": b.get("text"),
                                                                    "user": req["user"],
                                                                    "local_speech": b.get("local_speech") is True},
                                  headers={"Authorization": f"Bearer {read_token()}"}) as r:
                    if r.status >= 400:
                        body = await r.json(content_type=None)
                        return web.json_response({"ok": False, "error": (body or {}).get("error") or r.reason},
                                                 status=r.status)
                    return web.Response(body=await r.read(), content_type="audio/wav",
                                        headers={"Cache-Control": "no-store"})
        except aiohttp.ClientError as e:
            return web.json_response({"ok": False, "error": f"voice engine not reachable: {e}"}, status=503)

    async def voice_preview(self, req: web.Request) -> web.Response:
        """The agent editor's voice preview (D66): {agent, tts, text} -> a WAV of `text` in the form's voice, saved
        or not. Under /api/chat, so signed-in people only (an API token gets 403). The same voice, settings and
        text within PreviewCache.TTL_S are served from memory, so clicking again doesn't pay the provider again;
        PreviewLimit caps what each person can ask the provider for."""
        from ..voice.agents import AgentError, preview_tts
        b = await _json_object(req)
        text = " ".join(str(b.get("text") or "").split())
        if not text:
            raise web.HTTPBadRequest(text="type something for the voice to say")
        if len(text) > PREVIEW_MAX_TEXT:
            raise web.HTTPBadRequest(text=f"a preview is at most {PREVIEW_MAX_TEXT} characters")
        agent = str(b.get("agent") or "")
        try:
            tts = preview_tts(b.get("tts"))
        except AgentError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=422)
        # {} speaks with the agent's brain's own voice, which depends on the agent: the agent is in the key then
        key = PreviewCache.key(tts, text, agent if not tts else "")
        wav = self.previews.get(key)
        if wav is not None:
            return web.Response(body=wav, content_type="audio/wav",
                                headers={"Cache-Control": "no-store", "X-Preview-Cache": "hit"})
        wait = self.preview_limit.take(req["user"])
        if wait:
            return web.json_response({"ok": False, "error": f"That's a lot of previews; try again in {wait} s."},
                                     status=429, headers={"Retry-After": str(wait)})
        log.info("voice preview by %s: %s %s", req["user"], tts.get("vendor") or f"{agent or 'default'}'s brain",
                 tts.get("voice") or "")
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
                async with s.post(self.control_url + "/speak/preview",
                                  json={"agent": agent or None, "tts": tts, "text": text, "user": req["user"]},
                                  headers={"Authorization": f"Bearer {read_token()}"}) as r:
                    if r.status >= 400:
                        body = await r.json(content_type=None)
                        err = (body or {}).get("error") if isinstance(body, dict) else None
                        return web.json_response({"ok": False, "error": err or r.reason}, status=r.status)
                    wav = await r.read()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            return web.json_response({"ok": False, "error": f"voice engine not reachable ({type(e).__name__})"},
                                     status=503)
        self.previews.put(key, wav)
        return web.Response(body=wav, content_type="audio/wav",
                            headers={"Cache-Control": "no-store", "X-Preview-Cache": "miss"})

    # ------------------------------------------------------------------ voices (speaker recognition, #14)
    # Voiceprints are about people: the signed-in page, or a whole-API token (under /api/settings/, D137).
    async def _voices_call(self, method: str, path: str, body: bytes | None = None) -> web.Response:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
                async with s.request(method, self.control_url + path, data=body,
                                     headers={"Authorization": f"Bearer {read_token()}",
                                              "Content-Type": "application/octet-stream"}) as r:
                    try:
                        data = await r.json(content_type=None)
                    except ValueError:
                        data = {"ok": False, "error": (await r.text())[:300] or r.reason}
                    return web.json_response(data, status=r.status, headers={"Cache-Control": "no-store"})
        except aiohttp.ClientError as e:
            return web.json_response({"ok": False, "error": f"voice engine not reachable: {e}"}, status=503)

    async def voices(self, req: web.Request) -> web.Response:
        return await self._voices_call("GET", "/voices")

    async def voice_enroll(self, req: web.Request) -> web.Response:
        """The page's enrollment recordings, 16 kHz mono 16-bit PCM one after another; `clips` gives their sizes."""
        person = req.match_info["person"]
        body = await req.read()
        if not body or len(body) > VOICE_MAX_AUDIO or len(body) % 2:
            raise web.HTTPBadRequest(text="recordings are 16 kHz mono 16-bit PCM, at most 30 seconds in all")
        q = urlencode({"clips": req.query.get("clips") or "", "user": req["user"]})
        log.info("voices: %s enrolls %s", req["user"], person)
        return await self._voices_call("POST", f"/voices/{quote(person, safe='')}/enroll?{q}", body)

    async def voice_delete(self, req: web.Request) -> web.Response:
        person = req.match_info["person"]
        log.info("voices: %s deletes %s's voiceprints", req["user"], person)
        return await self._voices_call("DELETE", f"/voices/{quote(person, safe='')}")

    # ------------------------------------------------------------------ people (people.yaml, D55)
    # Who is who decides whose mail and calendars a sign-in reaches (D61), so: the signed-in page or a whole-API
    # token (under /api/settings/, D137), never a scoped token, and never by voice.
    async def people(self, req: web.Request) -> web.Response:
        return web.json_response(self.store.people(), headers={"Cache-Control": "no-store"})

    async def save_person(self, req: web.Request) -> web.Response:
        b = await req.json()
        if not isinstance(b, dict):
            raise web.HTTPBadRequest(text="a person is a JSON object")
        entry = self.store.save_person(req.match_info["key"], b, req["user"])
        log.info("people: %s saved %s", req["user"], req.match_info["key"])
        return web.json_response(await self._after_save(entry))

    async def delete_person(self, req: web.Request) -> web.Response:
        entry = self.store.delete_person(req.match_info["key"], req["user"])
        log.info("people: %s removed %s", req["user"], req.match_info["key"])
        return web.json_response(await self._after_save(entry))

    # ------------------------------------------------------------------ middleware
    def token_access(self, authorization: str) -> tuple[str | None, set[str]]:
        """`Authorization: Bearer <token>`: `(api:<name>, scopes)`, or `(None, empty)`. Hashes only, compared in
        constant time. A hash with no `:scope` is the whole API except TOKEN_DENIED (bar /api/settings/, D137)."""
        if not authorization.startswith("Bearer "):
            return None, set()
        got = hash_token(authorization[7:].strip())
        found = None
        scopes: set[str] = set()
        for name, raw in parse_tokens(self.secrets.get("API_TOKENS") or "").items():
            digest, scope = split_token_scope(raw)
            if len(digest) != len(got) or not hmac.compare_digest(got, digest) or found is not None:
                continue
            found = name
            scopes = scope
        return (f"api:{found}", scopes) if found else (None, set())

    def token_user(self, authorization: str) -> str | None:
        return self.token_access(authorization)[0]

    @web.middleware
    async def guard(self, req: web.Request, handler):
        auth = req.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            # A caller with a token is an agent or a script, never a browser: no cookie, and no X-Homespeak header
            # (a form or a page on another site can't send an Authorization header here: there is no CORS).
            req["user"], req["scopes"] = self.token_access(auth)
            if not req["user"]:
                raise web.HTTPUnauthorized(text="bad API token")
            if conversations_read(req["scopes"], req.method, req.path):
                return await handler(req)
            if firmware_by_token(req["scopes"], req.method, req.path):
                return await handler(req)
            if settings_by_token(req["scopes"], req.path):
                return await handler(req)
            if req.path.startswith(SETTINGS):
                raise web.HTTPForbidden(text="only a whole-API token can use the settings")
            if req.path.startswith(TOKEN_DENIED):
                raise web.HTTPForbidden(text="API tokens can't use that; it is for a person signed in on the page")
            if is_device_say(req) and "*" not in req["scopes"]:
                raise web.HTTPForbidden(text="only a whole-API token can talk to a device")
            if not scope_allows(req["scopes"], req.method, req.path):
                raise web.HTTPForbidden(text="this token's scope doesn't include that")
            return await handler(req)
        cookie = req.cookies.get(COOKIE)
        req["user"] = self.sessions.user(cookie)
        req["scopes"] = {"*"}
        if req.method not in ("GET", "HEAD") and req.headers.get("X-Homespeak") != "1":
            # a form on another site can't send a custom header (no CORS here): this covers the sign-in too
            raise web.HTTPForbidden(text="missing X-Homespeak header")
        if req.path in OPEN or req.path.startswith("/ui/") or req.path == "/":
            return await handler(req)
        if not req["user"]:
            raise web.HTTPUnauthorized(text="sign in")
        if req.method not in ("GET", "HEAD") and not self.sessions.check_csrf(cookie, req.headers.get("X-CSRF-Token")):
            raise web.HTTPForbidden(text="bad or missing CSRF token; reload the page")
        return await handler(req)

    @web.middleware
    async def headers(self, req: web.Request, handler):
        resp = await handler(req)
        if isinstance(resp, web.StreamResponse) and not resp.prepared:
            for k, v in SECURITY_HEADERS.items():
                resp.headers.setdefault(k, v)
        return resp

    @web.middleware
    async def errors(self, req: web.Request, handler):
        try:
            return await handler(req)
        except StoreError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=422)

    # ------------------------------------------------------------------ pages and auth
    async def index(self, req: web.Request) -> web.StreamResponse:
        if not req["user"]:
            # relative, so it works under a path prefix (a reverse proxy, ingress later)
            raise web.HTTPSeeOther("signin")
        return web.FileResponse(UI / "index.html", headers={"Cache-Control": "no-cache"})

    def _oidc_error_redirect(self, req: web.Request, code: str) -> web.StreamResponse:
        prefix = (req.headers.get("X-Forwarded-Prefix") or "").split(",")[0].strip()
        if not prefix.startswith("/") or "//" in prefix or ".." in prefix or any(ord(c) <= 0x20 for c in prefix):
            prefix = ""
        else:
            prefix = prefix.rstrip("/")
        resp = web.Response(
            status=303,
            headers={"Location": f"{prefix}/signin?{urlencode({'error': code})}", "Cache-Control": "no-store"},
        )
        clear_txn_cookie(resp)
        return resp

    async def signin_page(self, req: web.Request) -> web.StreamResponse:
        if req["user"]:
            target = safe_next(req.query.get("next")) if req.query.get("next") else "./"
            raise web.HTTPSeeOther(target)

        page = (UI / "signin.html").read_text(encoding="utf-8")
        err_code = (req.query.get("error") or "").strip()
        err_msg = ERROR_MESSAGES.get(err_code, "")
        oidc_on = self.oidc.enabled
        password_set = bool(self.secrets.get("ADMIN_PASSWORD"))
        local_on = not (oidc_on and self.oidc.cfg.disable_local_login)
        if oidc_on and not password_set:
            local_on = False

        if oidc_on:
            nxt = safe_next(req.query.get("next"))
            href = "auth/oidc/login" + (f"?{urlencode({'next': nxt})}" if nxt != "/" else "")
            label = html.escape(f"Sign in with {self.oidc.cfg.display_name}")
            oidc_slot = (
                f'<div id="oidc-box" class="signin-oidc">'
                f'<a id="oidc-go" class="btn primary" href="{html.escape(href, quote=True)}">{label}</a>'
                f'</div>'
            )
            if local_on:
                oidc_slot += '\n    <div class="signin-divider"><span>or</span></div>'
        else:
            oidc_slot = ""

        if err_msg:
            err_slot = f'<p id="err" class="signin-err" role="alert">{html.escape(err_msg, quote=False)}</p>'
        else:
            err_slot = '<p id="err" class="signin-err" role="alert" hidden></p>'

        page = page.replace("<!--OIDC_SLOT-->", oidc_slot).replace("<!--ERROR_SLOT-->", err_slot)
        start_tag, end_tag = "<!--LOCAL_FORM_START-->", "<!--LOCAL_FORM_END-->"
        if not local_on and start_tag in page and end_tag in page:
            s_idx = page.index(start_tag)
            e_idx = page.index(end_tag) + len(end_tag)
            page = page[:s_idx] + page[e_idx:]
        else:
            page = page.replace(start_tag, "").replace(end_tag, "")
            if oidc_on:
                page = page.replace('<button class="primary" id="go">Sign in</button>',
                                    '<button class="secondary" id="go">Sign in</button>')
                page = page.replace(" required autofocus>", " required>")

        return web.Response(
            text=page,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-store" if err_msg else "no-cache"},
        )

    async def oidc_login(self, req: web.Request) -> web.StreamResponse:
        if not self.oidc.enabled:
            raise web.HTTPNotFound(text="OIDC is not configured")
        try:
            auth_url, txn_id = await self.oidc.start_login(req)
        except OIDCError as e:
            log.warning("OIDC sign-in start failed (%s): %s", e.code, e.detail)
            return self._oidc_error_redirect(req, e.code)
        resp = web.Response(status=302, headers={"Location": auth_url, "Cache-Control": "no-store"})
        set_txn_cookie(resp, req, txn_id)
        return resp

    async def oidc_callback(self, req: web.Request) -> web.StreamResponse:
        if not self.oidc.enabled:
            raise web.HTTPNotFound(text="OIDC is not configured")
        client = client_of(req)
        try:
            user, next_path = await self.oidc.complete_callback(req)
        except OIDCError as e:
            log.warning("OIDC callback failed (%s) from %s: %s", e.code, client, e.detail)
            return self._oidc_error_redirect(req, e.code)
        cookie = self.sessions.issue(user)
        resp = web.Response(status=303, headers={"Location": next_path, "Cache-Control": "no-store"})
        set_session_cookie(resp, req, cookie)
        clear_txn_cookie(resp)
        log.info("signed in via OIDC as %s from %s", user, client)
        return resp

    async def manifest(self, req: web.Request) -> web.StreamResponse:
        return web.FileResponse(UI / "manifest.webmanifest", headers={"Content-Type": "application/manifest+json"})

    async def favicon(self, req: web.Request) -> web.StreamResponse:
        return web.FileResponse(UI / "favicon.ico", headers={"Cache-Control": "max-age=86400"})

    async def healthz(self, req: web.Request) -> web.Response:
        v = await self.voice_status()
        out: dict[str, Any] = {
            "ok": True,
            "version": __version__,
            "uptime_s": round(time.time() - self.started),
            "voice": bool(v),
            "login": bool(self.secrets.get("ADMIN_PASSWORD") or self.oidc.enabled),
        }
        if self.oidc.enabled:
            out["oidc"] = True
        return web.json_response(out)

    async def me(self, req: web.Request) -> web.Response:
        out: dict[str, Any] = {
            "user": req["user"],
            "password_set": bool(self.secrets.get("ADMIN_PASSWORD")),
            "version": __version__,
        }
        if self.oidc.enabled:
            out["oidc"] = {
                "enabled": True,
                "display_name": self.oidc.cfg.display_name,
                "local_login": not self.oidc.cfg.disable_local_login,
            }
        if req["user"] and not req["user"].startswith("api:"):
            out["csrf"] = self.sessions.csrf(req.cookies.get(COOKIE))
        return web.json_response(out, headers={"Cache-Control": "no-store"})

    async def login(self, req: web.Request) -> web.Response:
        if self.oidc.enabled and self.oidc.cfg.disable_local_login:
            raise web.HTTPForbidden(text="Local password sign-in is disabled; use SSO.")
        try:
            body = await req.json()
        except ValueError:
            raise web.HTTPBadRequest(text="json") from None
        if not self.secrets.get("ADMIN_PASSWORD"):
            raise web.HTTPUnauthorized(text="no admin password is set (ADMIN_PASSWORD)")
        client = client_of(req)
        ok = self.sessions.try_password(str((body or {}).get("password") or ""), client)
        if ok is None:
            log.warning("sign-in refused (too many tries) from %s", client)
            raise web.HTTPTooManyRequests(text="Too many tries. Wait a few minutes and try again.")
        if not ok:
            log.info("wrong password from %s", client)
            await asyncio.sleep(1)
            raise web.HTTPUnauthorized(text="That password isn't right.")
        cookie = self.sessions.issue()
        r = web.json_response({"ok": True, "user": "admin", "csrf": self.sessions.csrf(cookie)})
        set_session_cookie(r, req, cookie)
        log.info("signed in from %s", client)
        return r

    async def logout(self, req: web.Request) -> web.Response:
        self.sessions.revoke(req.cookies.get(COOKIE))
        r = web.json_response({"ok": True})
        r.del_cookie(COOKIE, path="/")
        clear_txn_cookie(r)
        log.info("signed out from %s", client_of(req))
        return r

    # ------------------------------------------------------------------ agents
    def _agents(self) -> list[dict[str, Any]]:
        d = self.store.devices_doc()
        default = d.get("default_agent") or "default"
        devs = d.get("devices") or {}
        out = []
        for n in self.store.agent_names():
            a = self.store.agent(n)
            used = [k for k, v in devs.items() if "voice" in _caps(k, v) and ((v or {}).get("agent") or default) == n]
            out.append({**a, "default": n == default, "used_by": used})
        return out

    def _agent_options(self) -> dict[str, Any]:
        opts = self.store.voice_options()
        opts["tts"] = self.tts_voices.cached_options(self.store.configured_tts_voices())
        # the agent form offers only the voice providers set up under Integrations (a vendor an agent already uses
        # stays, so its form still shows what it has)
        present = IntegrationsAPI(self)._present()
        used = {str(((a.get("settings") or {}).get("tts") or {}).get("vendor") or "") for a in
                (self.store.agent(n) for n in self.store.agent_names())}
        opts["tts_vendors"] = [v for v in opts.get("tts_vendors") or [] if v in present or v in used]
        opts["integrations"] = sorted(present)
        return opts

    async def agents(self, req: web.Request) -> web.Response:
        return web.json_response({"agents": self._agents(), "options": self._agent_options()})

    async def agent(self, req: web.Request) -> web.Response:
        name = req.match_info["name"]
        for a in self._agents():
            if a["name"] == name:
                return web.json_response({"agent": a, "options": self._agent_options()})
        raise web.HTTPNotFound(text=f"no agent {name!r}")

    async def tts_voice_options(self, req: web.Request) -> web.Response:
        refresh = req.query.get("refresh") in ("1", "true", "yes")
        data = await self.tts_voices.options(self.store.configured_tts_voices(), refresh=refresh)
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    async def validate_agent(self, req: web.Request) -> web.Response:
        """The checks a save runs (the voice engine's loader on a copy of the config), without saving."""
        b = await req.json()
        self.store.validate_agent(req.match_info["name"], b.get("settings") or {}, str(b.get("persona") or ""))
        return web.json_response({"ok": True})

    async def save_agent(self, req: web.Request) -> web.Response:
        name = req.match_info["name"]
        b = await req.json()
        entry = self.store.save_agent(name, b.get("settings") or {}, str(b.get("persona") or ""), req["user"])
        return web.json_response({"ok": True, "saved": entry, "reload": await self.reload_voice()})

    async def create_agent(self, req: web.Request) -> web.Response:
        b = await req.json()
        entry = self.store.create_agent(str(b.get("name") or ""), str(b.get("copy_from") or "default"), req["user"])
        return web.json_response({"ok": True, "saved": entry, "reload": await self.reload_voice()})

    async def delete_agent(self, req: web.Request) -> web.Response:
        entry = self.store.delete_agent(req.match_info["name"], req["user"])
        return web.json_response({"ok": True, "saved": entry, "reload": await self.reload_voice()})

    def _history_scope(self, scopes: set[str]) -> tuple[str | None, str | None]:
        """(only_prefix, deny_prefix) for a token that is not `*`."""
        screens = "screens" in scopes
        agents = "agents" in scopes
        if screens and not agents:
            return "screens/", None
        if agents and not screens:
            return None, "screens/"
        return None, None

    async def history(self, req: web.Request) -> web.Response:
        prefix = req.query.get("path", "")
        scopes = req.get("scopes", {"*"})
        only: str | None = None
        deny: str | None = None
        if "*" not in scopes:
            only, deny = self._history_scope(scopes)
            if only:
                if prefix and not prefix.startswith(only):
                    raise web.HTTPForbidden(text="this token only reads screen history")
                prefix = prefix or only
            if deny and (prefix.startswith(deny) or prefix.rstrip("/") == deny.rstrip("/")):
                raise web.HTTPForbidden(text="this token cannot read screen history")
        rows = self.store.history(prefix, deny_prefix=deny or "")
        return web.json_response({"history": rows})

    async def restore(self, req: web.Request) -> web.Response:
        scopes = req.get("scopes", {"*"})
        only, deny = (None, None) if "*" in scopes else self._history_scope(scopes)
        entry = self.store.restore(req.match_info["id"], req["user"], only_prefix=only, deny_prefix=deny,
                                   people="*" in scopes,    # people.yaml: a person or a whole-API token (D137)
                                   signed_in=not _is_token(req))
        return web.json_response(await self._after_save(entry))

    # ------------------------------------------------------------------ devices
    @staticmethod
    def _enrich_device(row: dict[str, Any], voice_status: dict[str, Any] | None,
                       screens_status: dict[str, Any] | None) -> dict[str, Any]:
        voice_live = (voice_status or {}).get("devices") or {}
        screens_live = {s["name"]: s for s in ((screens_status or {}).get("screens") or []) if isinstance(s, dict) and s.get("name")}
        voice = dict(row["voice"])
        display = dict(row["display"])

        if voice["enabled"]:
            st = voice_live.get(voice["id"]) or {}
            voice["connected"] = bool(st.get("connected"))
            voice["secure"] = bool(st.get("secure"))
            voice["fw"] = str(st.get("fw") or "")
            voice["board"] = str(st.get("board") or "")
            voice["variant"] = str(st.get("variant") or "")
            voice["busy"] = bool(st.get("busy"))
            voice["diag"] = dict(st.get("diag") or {}) if isinstance(st.get("diag"), dict) else {}
            voice["links"] = dict(st.get("links") or {}) if isinstance(st.get("links"), dict) else {}
            voice["proto"] = str(st.get("proto") or "")
            voice["caps"] = dict(st.get("caps") or {}) if isinstance(st.get("caps"), dict) else {}
            tm = st.get("test_mode_until")
            voice["test_mode_until"] = float(tm) if isinstance(tm, (int, float)) and not isinstance(tm, bool) else 0.0
        else:
            voice["connected"] = False
            voice["secure"] = False
            voice["fw"] = ""
            voice["board"] = ""
            voice["variant"] = ""
            voice["busy"] = False
            voice["diag"] = {}
            voice["links"] = {}
            voice["proto"] = ""
            voice["caps"] = {}
            voice["test_mode_until"] = 0.0

        if display["enabled"]:
            sl = screens_live.get(display["screen_id"]) or {}
            display["online"] = bool(sl.get("online"))
            display["page"] = str(sl.get("page") or "")
            display["firmware"] = str(sl.get("firmware") or "")
            display["live_protocol"] = str(sl.get("protocol") or display.get("protocol") or "1.0")
            display["reported_board"] = str(sl.get("reported_board") or "")
            display["note"] = str(sl.get("note") or "")
            display["reported"] = dict(sl.get("reported") or {}) if isinstance(sl.get("reported"), dict) else {}
        else:
            display["online"] = False
            display["page"] = ""
            display["firmware"] = ""
            display["live_protocol"] = ""
            display["reported_board"] = ""
            display["note"] = ""
            display["reported"] = {}

        caps = _safe_caps(row.get("id"), voice_role=bool(voice["enabled"]), display_role=bool(display["enabled"]),
                          voice=voice, screen=display["reported"], screen_board=str(display.get("board") or ""))
        return {**row, "voice": voice, "display": display, "caps": caps}

    def _with_caps(self, dev: dict[str, Any]) -> dict[str, Any]:
        """The device's capabilities from what it says now, or (for a part that isn't connected) what it said last,
        remembered; `caps_seen_at` is when that was, or None when it is all live."""
        voice, display = dev["voice"], dev["display"]
        live_voice = voice if voice.get("enabled") and voice.get("connected") and voice.get("proto") else None
        live_screen = display.get("reported") if display.get("enabled") else None
        rec = self.caps_seen.note(dev["id"], live_voice, live_screen or None)
        old_voice = None if live_voice or not voice.get("enabled") else rec.get("voice")
        old_screen = None if live_screen or not display.get("enabled") else rec.get("screen")
        caps = _safe_caps(dev.get("id"), voice_role=bool(voice.get("enabled")),
                          display_role=bool(display.get("enabled")),
                          voice=live_voice or ({**old_voice, "connected": True} if old_voice else voice),
                          screen=live_screen or old_screen or {}, screen_board=str(display.get("board") or ""),
                          off=list(dev.get("off") or []))
        return {**dev, "caps": caps, "caps_seen_at": rec.get("at") if (old_voice or old_screen) else None}

    async def _with_firmware(self, dev: dict[str, Any]) -> dict[str, Any]:
        """The device's firmware against the newest release for its board (core/firmware.py), read-only. A screen's
        own firmware wins (it says its board); else the voice link's. Remembered per device, so an offline device
        still shows what it last ran."""
        fw, board, variant = self._note_firmware(dev)
        seen_at = None
        if not fw and (rec := self.firmware.last_seen(dev["id"])):
            fw, board, variant, seen_at = rec.get("fw") or "", rec.get("board") or "", rec.get("variant") or "", rec.get("at")
        info = await self.firmware.describe(board, fw, variant)
        voice, display = dev["voice"], dev["display"]
        # the link an update goes over: the screen's own (its firmware has the board) or the voice device's
        if display.get("enabled") and display.get("screen_id") and (display.get("firmware") or not voice.get("fw")):
            link = {"kind": "screen", "name": display["screen_id"]}
        elif voice.get("enabled") and voice.get("id"):
            link = {"kind": "voice", "name": voice["id"]}
        else:
            link = {}
        settings = dev.get("firmware_settings") or {"updates": False}
        return {**dev, "firmware": {**info, "live": seen_at is None and bool(fw), "seen_at": seen_at, "link": link,
                                    "updates": "on" if settings.get("updates") else "off",
                                    "job": self.updates.public(self.updates.for_device(dev["id"]))}}

    async def _control_for_updates(self, method: str, path: str, body: dict[str, Any] | None) -> dict[str, Any] | None:
        status, res = await self._control_json(method, path, body, 30)
        return res if status != 503 else None

    def _people_only(self, req: web.Request) -> str:
        """Stopping an update and checking the feed: a person signed in on the page, never an API token (TOKEN_DENIED
        covers the paths too)."""
        who = str(req.get("user") or "")
        if not who or who.startswith("api:"):
            raise web.HTTPForbidden(text="only someone signed in on the page can do that")
        return who

    async def firmware_settings(self, req: web.Request) -> web.Response:
        """PUT {device, updates}: turn updates from Homespeak on or off for a device, by a person signed in on the page
        or a whole-API token (D133); the guard has already refused anyone else. The token's name is on the save."""
        who = str(req.get("user") or "")
        if not who:
            raise web.HTTPUnauthorized(text="sign in")
        if who.startswith("api:") and "*" not in (req.get("scopes") or set()):
            raise web.HTTPForbidden(text="only a whole-API token can change firmware settings")   # the guard's too
        b = await _json_object(req)
        device = str(b.get("device") or "")
        self._device_or_404(device)
        updates = b.get("updates")
        if not isinstance(updates, bool):
            raise web.HTTPBadRequest(text='"updates" must be true or false')
        entry = self.store.set_device_firmware(device, who, updates=updates)
        log.info("firmware settings for %s by %s: updates %s", device, who, updates)
        return web.json_response({"ok": True, "saved": entry})

    async def firmware_update(self, req: web.Request) -> web.Response:
        """POST {device, version}: an approval of one update, now (core/firmware_updates.py), by a person signed in
        on the page or a whole-API token (D133); the guard has already refused anyone else."""
        who = str(req.get("user") or "")
        if not who:
            raise web.HTTPUnauthorized(text="sign in")
        b = await _json_object(req)
        row = self._device_or_404(str(b.get("device") or ""))
        voice_st, screens_st = await asyncio.gather(self.voice_status(), self.screens_status())
        dev = await self._with_firmware(self._with_caps(self._enrich_device(row, voice_st, screens_st)))
        try:
            job = await self.updates.approve(dev, str(b.get("version") or ""), who)
        except UpdateRefused as e:
            return web.json_response({"ok": False, "error": str(e)}, status=409)
        return web.json_response({"ok": True, "job": self.updates.public(job)})

    async def firmware_cancel(self, req: web.Request) -> web.Response:
        who = self._people_only(req)
        try:
            job = await self.updates.cancel(req.match_info["jid"], who)
        except UpdateRefused as e:
            return web.json_response({"ok": False, "error": str(e)}, status=409)
        return web.json_response({"ok": True, "job": self.updates.public(job)})

    def _note_firmware(self, dev: dict[str, Any]) -> tuple[str, str, str]:
        """The firmware a live device reports (fw, board, variant), remembered; ("", "", "") when it says none."""
        voice, display = dev["voice"], dev["display"]
        fw = board = variant = ""
        if display.get("enabled") and display.get("firmware"):
            fw = display["firmware"]
            board = display.get("reported_board") or display.get("board") or ""
        elif voice.get("enabled") and voice.get("fw"):
            fw, board, variant = voice["fw"], voice.get("board") or "", voice.get("variant") or ""
        if fw:
            variant = variant or parse_fw(fw, board).variant
            self.firmware.note_seen(dev["id"], fw, board, variant)
        return fw, board, variant

    async def note_firmware(self) -> None:
        """Remember what every connected device runs, whether or not anyone has the Devices page open."""
        voice_st, screens_st = await asyncio.gather(self.voice_status(), self.screens_status())
        for row in self.store.logical_devices():
            dev = self._enrich_device(row, voice_st, screens_st)
            self._note_firmware(dev)
            self._with_caps(dev)

    async def track_firmware(self, stop: asyncio.Event, every_s: float = 60.0) -> None:
        while not stop.is_set():
            try:
                await self.note_firmware()
            except Exception as e:  # noqa: BLE001 - an engine down or a bad file: try again next minute
                log.debug("firmware: tracking devices failed: %s", e)
            try:
                await asyncio.wait_for(stop.wait(), every_s)
            except asyncio.TimeoutError:
                pass

    async def firmware_status(self, req: web.Request) -> web.Response:
        return web.json_response({"ok": True, **self.firmware.status(),
                                  "job": self.updates.public(self.updates.active())})

    async def firmware_check(self, req: web.Request) -> web.Response:
        """Check now: poll the releases (at most once a minute; the poller does it hourly anyway)."""
        self._people_only(req)
        if time.time() - (self.firmware.checked_at or 0) >= 60:
            await self.firmware.refresh()
        return web.json_response({"ok": not self.firmware.error, **self.firmware.status()})

    def _device_or_404(self, name: str, *, allow_screen_alias: bool = False) -> dict[str, Any]:
        try:
            return self.store.logical_device(name, allow_screen_alias=allow_screen_alias)
        except StoreError as e:
            if str(e).startswith("no device"):
                raise web.HTTPNotFound(text=str(e)) from None
            raise

    @staticmethod
    def _strip_screen_doc(device: dict[str, Any]) -> dict[str, Any]:
        display = dict(device.get("display") or {})
        display.pop("doc", None)
        return {**device, "display": display}

    async def devices(self, req: web.Request) -> web.Response:
        d = self.store.devices_doc()
        voice_st, screens_st = await asyncio.gather(self.voice_status(), self.screens_status())
        logical = [await self._with_firmware(self._with_caps(self._enrich_device(r, voice_st, screens_st)))
                   for r in self.store.logical_devices()]
        return web.json_response({
            "default_agent": d.get("default_agent") or "default",
            "devices": d.get("devices") or {},
            "logical_devices": logical,
            "agents": self.store.agent_names(),
            "voice": voice_st,
            "screens_engine": bool(screens_st),
            "firmware": self.firmware.status(),
        })

    async def device_detail(self, req: web.Request) -> web.Response:
        row = self._device_or_404(req.match_info["name"], allow_screen_alias=True)
        scopes = req.get("scopes", {"*"})
        allow_screens = "*" in scopes or "screens" in scopes
        d = self.store.devices_doc()
        voice_st, screens_st = await asyncio.gather(self.voice_status(), self.screens_status())
        enriched = await self._with_firmware(self._with_caps(self._enrich_device(row, voice_st, screens_st)))
        if not allow_screens:
            enriched = self._strip_screen_doc(enriched)
        return web.json_response({
            "device": enriched,
            "default_agent": d.get("default_agent") or "default",
            "agents": self.store.agent_names(),
            "wake_sounds": self.store.wake_sound_options(),
            "voice_engine": bool(voice_st),
            "screens_engine": bool(screens_st),
        })

    async def create_device(self, req: web.Request) -> web.Response:
        body = await _json_object(req)
        scopes = req.get("scopes", {"*"})
        allow_screens = "*" in scopes or "screens" in scopes
        if not allow_screens and isinstance(body.get("display"), dict) and (
            body["display"].get("enabled") or body["display"].get("doc") or body["display"].get("screen_id")
        ):
            raise web.HTTPForbidden(text="this token's scope cannot create display configs")
        dry = self._dry(req, body)
        dev_id, entry = self.store.create_device(body, req["user"], dry_run=dry)
        if entry.get("dry_run"):
            return web.json_response({"ok": True, "id": dev_id, "dry_run": True})
        after = await self._after_save(entry)
        device = self.store.logical_device(dev_id)
        if not allow_screens:
            device = self._strip_screen_doc(device)
        return web.json_response({**after, "id": dev_id, "device": device}, status=201)

    async def save_device(self, req: web.Request) -> web.Response:
        name = req.match_info["name"]
        self._device_or_404(name)
        body = await _json_object(req)
        scopes = req.get("scopes", {"*"})
        allow_screens = "*" in scopes or "screens" in scopes
        if not allow_screens and "display" in body and body.get("display") is not None:
            raise web.HTTPForbidden(text="this token's scope cannot modify display configs")
        dry = self._dry(req, body)
        entry = self.store.save_device(name, body, req["user"], dry_run=dry, allow_screens=allow_screens)
        if entry.get("dry_run"):
            return web.json_response({"ok": True, "id": name, "dry_run": True})
        after = await self._after_save(entry)
        device = self.store.logical_device(name)
        if not allow_screens:
            device = self._strip_screen_doc(device)
        return web.json_response({**after, "id": name, "device": device})

    async def delete_device(self, req: web.Request) -> web.Response:
        name = req.match_info["name"]
        target = self._device_or_404(name)
        scopes = req.get("scopes", {"*"})
        allow_screens = "*" in scopes or "screens" in scopes
        if not allow_screens and (
            target["display"]["enabled"] or target["display"]["screen_id"] or target["display"]["disabled_screen"]
        ):
            raise web.HTTPForbidden(text="this token's scope cannot delete a device with a display")
        keep_screen = str(req.query.get("keep_screen") or "").lower() in ("1", "true", "yes")
        entry = self.store.delete_device(name, req["user"], keep_screen=keep_screen)
        after = await self._after_save(entry)
        # a removed device's paired tokens go with it (and their links close)
        status, data = await self._control_json("DELETE", f"/pair/tokens?{urlencode({'device': name})}", None, 5)
        if status < 400 and data.get("revoked"):
            after["revoked_tokens"] = data["revoked"]
        elif status >= 400 and status != 503:
            log.warning("delete %s: couldn't revoke its device tokens: %s", name, data.get("error"))
        return web.json_response(after)

    # ------------------------------------------------------------------ pairing (voice/pairing.py)
    # Under /api/pairing, which no API token can reach (TOKEN_DENIED): only a signed-in person (password or OIDC)
    # lets a device in. The voice engine holds the requests and the tokens; this side saves the device.
    @staticmethod
    def _person(req: web.Request) -> str:
        user = req.get("user")
        if not user or str(user).startswith("api:"):
            raise web.HTTPForbidden(text="pairing needs someone signed in to the page")
        return str(user)

    async def pairing(self, req: web.Request) -> web.Response:
        self._person(req)
        status, data = await self._control_json("GET", "/pair/pending", None, 5)
        if status >= 400:
            return web.json_response({"ok": True, "engine": False, "pending": [], "error": data.get("error")})
        return web.json_response({"ok": True, "engine": True, "pending": data.get("pending") or [],
                                  "pin": data.get("pin") or ""}, headers={"Cache-Control": "no-store"})

    async def pairing_approve(self, req: web.Request) -> web.Response:
        """Approve a device: pick an existing logical device or make one, turn on the voice and/or display slot it
        pairs for and set it to the device's hardware id (its permanent ID, never typed: D46), set the friendly name
        and the area, then have the voice engine send the device its token.

        A new device is the hardware id, with the friendly name as its label. On an existing device, a slot that had
        another name moves to the hardware id; a display slot keeps its pages (copied to screens/<hw>.yaml unless
        that file already exists), and whoever held the old name is displaced like a holder of the new one.

        Everything that can refuse is checked before anything is written (the code, the device change as a dry
        run, whether another device already holds the names). If the voice engine can't approve after the save
        (the device left or the request expired meanwhile), the save is undone, so no orphan device is left."""
        from ..voice.pairing import HW_RE
        user = self._person(req)
        rid = req.match_info["rid"]
        b = await _json_object(req)
        code = str(b.get("code") or "")
        replace = bool(b.get("replace"))
        want_voice, want_display = bool(b.get("voice")), bool(b.get("display"))
        if not (want_voice or want_display):
            raise StoreError("pair the voice slot, the display slot, or both")
        status, data = await self._control_json("GET", "/pair/pending", None, 5)
        if status >= 400:
            return web.json_response({"ok": False, "error": data.get("error") or "voice engine not reachable"},
                                     status=503)
        pending = next((r for r in data.get("pending") or [] if r.get("id") == rid), None)
        if pending is None:
            raise web.HTTPNotFound(text="that pairing request is gone (expired, or the device left)")
        if not hmac.compare_digest(code.encode(), str(pending.get("code") or "").encode()):
            raise StoreError("the code doesn't match this request")
        hw = str(pending.get("hw") or "")
        if not HW_RE.match(hw):
            raise StoreError(f"the device's hardware id {hw!r} can't be a device ID")

        # the change, and the names the device will use (its hardware id), before writing anything
        area = b.get("area")
        new = b.get("new") if isinstance(b.get("new"), dict) else {}
        name = str(new.get("name") or "").strip()
        existing = str(b.get("device") or "").strip()
        if not existing:                    # pairing again, or a slot already set to it: that device, not a new one
            rows = self.store.logical_devices()
            mine = [r for r in rows if r["voice"]["id"] == hw or hw in (r["display"]["screen_id"],
                                                                         r["display"]["disabled_screen"])]
            mine = [r for r in mine if not r["from_screen_only"]] or mine or [r for r in rows if r["id"] == hw]
            existing = mine[0]["id"] if mine else ""
        voice, screen = (hw if want_voice else ""), (hw if want_display else "")
        also: list[str] = []                # the slot names this moves away from (their holders are displaced)
        if existing:
            row = self._device_or_404(existing)
            dev_id = existing
            payload: dict[str, Any] = {}
            if want_voice and (not row["voice"]["enabled"] or row["voice"]["id"] != hw):
                payload["voice"] = {"enabled": True, "id": hw}
                if row["voice"]["enabled"] and row["voice"]["id"]:
                    also.append(row["voice"]["id"])
            if want_display and (not row["display"]["enabled"] or row["display"]["screen_id"] != hw):
                display: dict[str, Any] = {"enabled": True, "screen_id": hw}
                old = row["display"]["screen_id"] if row["display"]["enabled"] else row["display"]["disabled_screen"]
                if row["display"]["enabled"] and old:
                    also.append(old)
                if old and hw not in self.store.screen_names() and old in self.store.screen_names():
                    doc = self.store.screen(old)        # the slot keeps its pages under the new name
                    doc["topic"] = hw
                    display["doc"] = doc
                payload["display"] = display
            if name and name != row["name"]:
                payload["name"] = name
            if isinstance(area, str) and area.strip():
                payload["area"] = area.strip()
            if row["from_screen_only"]:     # a screens/*.yaml no device lists: write the device even with nothing
                payload.setdefault("name", name or str(pending.get("name") or "") or hw)  # to change, or the
                # voice engine never knows the screen (it builds its screens from devices.yaml only)
            if payload:
                self.store.save_device(existing, payload, user, dry_run=True)
        else:
            dev_id = hw
            payload = {"id": dev_id, "name": name or str(pending.get("name") or "") or hw,
                       "area": area.strip() if isinstance(area, str) else "",
                       "voice": {"enabled": want_voice}, "display": {"enabled": want_display}}
            self.store.create_device(payload, user, dry_run=True)

        q = urlencode({"voice": voice, "screen": screen, "hw": hw, "also": ",".join(also)})
        status, users = await self._control_json("GET", f"/pair/slots?{q}", None, 5)
        if status >= 400:
            return web.json_response({"ok": False, "error": users.get("error") or "voice engine not reachable"},
                                     status=503)
        in_use = {"env": users.get("env") or [], "paired": users.get("paired") or []}
        if in_use["env"]:
            return web.json_response({"ok": False, "in_use": in_use, "error": (
                f"{', '.join(in_use['env'])} uses a DEVICE_TOKENS token; take it out of DEVICE_TOKENS before "
                "pairing another device under that name")}, status=409)
        if in_use["paired"] and not replace:
            return web.json_response({"ok": False, "in_use": in_use, "error": (
                "another paired device already uses this slot; approve with Replace to revoke its token first")},
                status=409)

        if existing:
            entry = self.store.save_device(existing, payload, user) if payload else {"unchanged": True}
        else:
            dev_id, entry = self.store.create_device(payload, user)
        after = await self._after_save(entry)
        status, res = await self._control_json("POST", f"/pair/{quote(rid, safe='')}/approve",
                                               {"code": code, "device": dev_id, "voice": voice, "screen": screen,
                                                "by": user, "replace": replace, "also": also}, 10)
        if status >= 400:
            if entry.get("id") and not entry.get("unchanged"):
                undone = self.store.undo(entry["id"], user, f"undo pairing of {pending.get('name')}: not approved")
                await self._after_save(undone)
            log.info("pairing: %s's approval of %s failed (%s); the device change was undone", user,
                     pending.get("name"), res.get("error"))
            body = {"ok": False, "error": res.get("error") or "the voice engine refused the approval"}
            if res.get("in_use"):
                body["in_use"] = res["in_use"]
            return web.json_response(body, status=status if status in (404, 409, 422) else 502)
        log.info("pairing: %s approved %s (hw %s) as %s (voice %s, screen %s)%s", user, pending.get("name"),
                 pending.get("hw"), dev_id, voice or "-", screen or "-", " replacing a paired device" if replace else "")
        return web.json_response({**after, "ok": True, "id": dev_id, "token": res.get("token")})

    async def pairing_reject(self, req: web.Request) -> web.Response:
        user = self._person(req)
        status, data = await self._control_json("POST", f"/pair/{quote(req.match_info['rid'], safe='')}/reject",
                                                {}, 5)
        if status < 400:
            log.info("pairing: %s rejected request %s", user, req.match_info["rid"])
        return web.json_response(data, status=status)

    async def pairing_tokens(self, req: web.Request) -> web.Response:
        self._person(req)
        q = f"?{urlencode({'device': req.query['device']})}" if req.query.get("device") else ""
        status, data = await self._control_json("GET", f"/pair/tokens{q}", None, 5)
        if status >= 400:
            return web.json_response({"ok": True, "engine": False, "tokens": [], "error": data.get("error")})
        return web.json_response({"ok": True, "engine": True, "tokens": data.get("tokens") or []},
                                 headers={"Cache-Control": "no-store"})

    async def pairing_revoke(self, req: web.Request) -> web.Response:
        user = self._person(req)
        tid = req.match_info["tid"]
        status, data = await self._control_json("DELETE", f"/pair/tokens/{quote(tid, safe='')}", None, 5)
        if status < 400:
            log.info("pairing: %s revoked device token %s", user, tid)
        return web.json_response(data, status=status)

    async def device_say(self, req: web.Request) -> web.Response:
        """POST {text}: a typed command into the device's voice session, as if said there, the reply spoken on the
        device (D134). A person on the page or a whole-API token; the guard refused a scoped one. Answers when the
        turn is over (what was heard, said and done), 409 when the device is offline, muted or in a conversation."""
        who = str(req.get("user") or "")
        if not who:
            raise web.HTTPUnauthorized(text="sign in")
        if who.startswith("api:") and "*" not in (req.get("scopes") or set()):
            raise web.HTTPForbidden(text="only a whole-API token can talk to a device")     # the guard's check too
        b = await _json_object(req)
        text = str(b.get("text") or "").strip()
        if not text or len(text) > CHAT_MAX_TEXT:
            raise web.HTTPBadRequest(text=f"text is 1 to {CHAT_MAX_TEXT} characters")
        row = self._device_or_404(req.match_info["name"])
        voice = row.get("voice") or {}
        if not voice.get("enabled") or not voice.get("id"):
            return web.json_response({"ok": False, "error": f"{row['id']} has no voice"}, status=409)
        log.info("typed command from %s to %s", who, row["id"])
        # `local_speech: true` (D155): test traffic, spoken by Supertonic, never ElevenLabs
        body = {"text": text, "by": who, **({"local_speech": True} if b.get("local_speech") is True else {})}
        status, data = await self._control_json("POST", f"/devices/{quote(voice['id'], safe='')}/say",
                                                body, DEVICE_SAY_TIMEOUT_S)
        return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})

    async def device_test_mode(self, req: web.Request) -> web.Response:
        """POST {minutes}: the device's test mode (D155). For that long (at most 2 hours; 0 turns it off) every turn
        on it, spoken or typed, and every announcement it plays, is heard by Parakeet and spoken by Supertonic on
        the server, never by ElevenLabs. It ends by itself, and a voice engine restart ends it. A person on the page
        or a whole-API token, as for a typed command."""
        who = str(req.get("user") or "")
        if not who:
            raise web.HTTPUnauthorized(text="sign in")
        if who.startswith("api:") and "*" not in (req.get("scopes") or set()):
            raise web.HTTPForbidden(text="only a whole-API token can set a device's test mode")
        b = await _json_object(req)
        row = self._device_or_404(req.match_info["name"])
        voice = row.get("voice") or {}
        if not voice.get("enabled") or not voice.get("id"):
            return web.json_response({"ok": False, "error": f"{row['id']} has no voice"}, status=409)
        log.info("test mode on %s: %s minutes, from %s", row["id"], b.get("minutes"), who)
        status, data = await self._control_json("POST", f"/devices/{quote(voice['id'], safe='')}/test-mode",
                                                {"minutes": b.get("minutes"), "by": who}, 10.0)
        return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})

    async def device_agent(self, req: web.Request) -> web.Response:
        b = await _json_object(req)
        entry = self.store.set_device_agent(req.match_info["name"], b.get("agent") or None, req["user"])
        return web.json_response({"ok": True, "saved": entry, "reload": await self.reload_voice()})

    async def default_agent(self, req: web.Request) -> web.Response:
        b = await _json_object(req)
        entry = self.store.set_default_agent(str(b.get("agent") or ""), req["user"])
        return web.json_response({"ok": True, "saved": entry, "reload": await self.reload_voice()})

    # ------------------------------------------------------------------ Home Assistant registries (Areas & Entities)
    def _ha_snapshot(self):
        from ..voice.ha.snapshot import Snapshot
        p = data_dir() / "voice" / "ha_snapshot.json"
        if not p.exists():
            return None
        try:
            return Snapshot.load(p)
        except Exception as e:  # noqa: BLE001
            log.debug("core ha snapshot read: %s", e)
            return None

    async def ha_areas(self, req: web.Request) -> web.Response:
        try:
            res = await self._control("GET", "/ha/areas", 5)
            if isinstance(res, dict) and res.get("ok") and isinstance(res.get("areas"), list):
                return web.json_response(res)
        except Exception as e:  # noqa: BLE001
            log.debug("voice /ha/areas: %s", e)
        snap = self._ha_snapshot()
        if snap is not None and snap.areas:
            areas = sorted(
                ({"area_id": str(aid), "name": str(name or aid)} for aid, name in snap.areas.items()),
                key=lambda x: x["name"].lower(),
            )
            return web.json_response({"ok": True, "online": False, "source": "snapshot", "areas": areas})
        return web.json_response({"ok": True, "online": False, "source": "none", "areas": []})

    async def ha_entities(self, req: web.Request) -> web.Response:
        domain_filter = {d.strip().lower() for d in (req.query.get("domain") or "").split(",") if d.strip()}
        data: dict[str, Any] | None = None
        try:
            res = await self._control("GET", "/ha/entities", 8)
            if isinstance(res, dict) and res.get("ok") and isinstance(res.get("entities"), list):
                data = res
        except Exception as e:  # noqa: BLE001
            log.debug("voice /ha/entities: %s", e)
        if data is None:
            snap = self._ha_snapshot()
            entities: list[dict[str, Any]] = []
            if snap is not None and (snap.states or snap.entities):
                for eid in sorted(snap.all_entity_ids()):
                    if "." not in eid or not snap.enabled(eid):
                        continue
                    st = snap.states.get(eid) or {}
                    attrs = st.get("attributes") if isinstance(st.get("attributes"), dict) else {}
                    entities.append({
                        "entity_id": eid,
                        "domain": eid.split(".", 1)[0],
                        "name": snap.friendly_name(eid),
                        "device_class": str(attrs.get("device_class") or ""),
                        "unit": str(attrs.get("unit_of_measurement") or ""),
                    })
                data = {"ok": True, "online": False, "source": "snapshot", "entities": entities}
            else:
                data = {"ok": True, "online": False, "source": "none", "entities": []}
        if domain_filter:
            data = {**data, "entities": [e for e in data["entities"] if e.get("domain") in domain_filter]}
        return web.json_response(data)

    # ------------------------------------------------------------------ voice access (D69)
    async def _catalog(self):
        """HA's registries for the Voice access page: from the voice engine (read from HA now, at most every
        30 s), else the snapshot it saved at its last start. (snapshot, source)."""
        from ..voice.ha.snapshot import Snapshot
        status, res = await self._control_json("GET", "/ha/catalog", None, 40)
        if status < 400 and res.get("ok") and isinstance(res.get("snapshot"), dict):
            return Snapshot.from_json(res["snapshot"]), str(res.get("source") or "ha")
        snap = self._ha_snapshot()
        return (snap, "saved") if snap is not None else (Snapshot(), "none")

    async def voice_access(self, req: web.Request) -> web.Response:
        from .voice_access import VoiceAccessError, view
        snap, source = await self._catalog()
        try:
            v = view(self.store.entities_text(), snap)
        except VoiceAccessError as e:
            raise StoreError(str(e)) from None
        return web.json_response({"ok": True, "source": source, **v.to_json()})

    async def save_voice_access(self, req: web.Request) -> web.Response:
        b = await _json_object(req)
        snap, _ = await self._catalog()
        person = not str(req["user"] or "").startswith("api:")
        dry = self._dry(req, b)
        entry = self.store.save_voice_access(b.get("changes"), snap, req["user"], person=person, dry_run=dry)
        if dry:
            return web.json_response({"ok": True, "valid": True, "saved": entry})
        log.info("voice access: %s by %s", entry.get("what"), req["user"])
        return web.json_response(await self._after_save(entry))

    async def voice_access_import(self, req: web.Request) -> web.Response:
        """HA's "Exposed to Assist" list as a starting point to review; nothing is applied."""
        from .voice_access import VoiceAccessError, assist_import, view
        status, res = await self._control_json("GET", "/ha/assist", None, 15)
        if status >= 400 or not res.get("ok"):
            return web.json_response({"ok": False, "error": res.get("error") or "Home Assistant not reachable"})
        snap, _ = await self._catalog()
        try:
            v = view(self.store.entities_text(), snap)
        except VoiceAccessError as e:
            raise StoreError(str(e)) from None
        return web.json_response({"ok": True, **assist_import(v, set(res.get("exposed") or []))})

    async def ha_settings(self, req: web.Request) -> web.Response:
        """Settings > Services > Home Assistant: the link's state from the voice engine and whether the token is
        set (never the token)."""
        status, res = await self._control_json("GET", "/ha/status", None, 5)
        tok = self.secrets.status().get("HA_TOKEN") or {}
        out = {"ok": True, "engine": status < 400, "connected": bool(res.get("connected")),
               "version": res.get("version") or "", "url": res.get("url") or "",
               "ha_entities": res.get("ha_entities"), "voice_entities": res.get("voice_entities"),
               "entity_error": res.get("entity_error") or "", "token": tok.get("from") or "missing"}
        if status >= 400:
            out["error"] = res.get("error") or "voice engine not reachable"
        return web.json_response(out)

    async def ha_test(self, req: web.Request) -> web.Response:
        status, res = await self._control_json("POST", "/ha/test", {}, 25)
        return web.json_response(res if status < 400 else {"ok": False, "error": res.get("error")})

    # ------------------------------------------------------------------ settings
    async def household(self, req: web.Request) -> web.Response:
        """Settings > Household: night hours (voice.yaml) and which assistant is the default (set on Agents)."""
        d = self.store.devices_doc()
        return web.json_response({"night": self.store.wake_sound_options()["night"],
                                  "default_agent": d.get("default_agent") or "default"})

    async def set_night(self, req: web.Request) -> web.Response:
        b = await _json_object(req)
        entry = self.store.set_night(str(b.get("start") or ""), str(b.get("end") or ""), req["user"])
        return web.json_response({"ok": True, "saved": entry, "reload": await self.reload_voice()})

    async def secrets_status(self, req: web.Request) -> web.Response:
        return web.json_response({"secrets": self.secrets.status()})

    # ------------------------------------------------------------------ screens
    async def _screens_call(self, method: str, path: str, body: dict[str, Any] | None, timeout: float) -> tuple[int, dict[str, Any]]:
        tok = read_token()
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                kwargs: dict[str, Any] = {}
                if body is not None:
                    kwargs["json"] = body
                async with session.request(method, self.screens_url + path,
                                           headers={"Authorization": f"Bearer {tok}"}, **kwargs) as resp:
                    data = await resp.json(content_type=None)
                    if not isinstance(data, dict):
                        data = {"ok": False, "error": "bad response from the screen engine"}
                    if resp.status >= 400:
                        data.setdefault("ok", False)
                    return resp.status, data
        except Exception as e:  # noqa: BLE001 - the page still edits config while the screen process is down
            return 503, {"ok": False, "error": f"screen engine not reachable: {e}"}

    async def screens_status(self) -> dict[str, Any] | None:
        status, body = await self._screens_call("GET", "/status", None, 3)
        return body if status < 400 else None

    async def reload_screens(self) -> dict[str, Any]:
        """Ask the screen engine to reload. The voice engine is left alone."""
        status, body = await self._screens_call("POST", "/reload", {}, 8)
        if status >= 400 and body.get("ok") is not False:
            body["ok"] = False
        return body

    async def _after_save(self, entry: dict[str, Any]) -> dict[str, Any]:
        if entry.get("unchanged"):
            return {"ok": True, "saved": entry}
        files = [str(path) for path in (entry.get("files") or [])]
        screen_files = [path for path in files if path.startswith("screens/") or path == "photos.yaml"]
        other = [path for path in files if path not in screen_files]
        body: dict[str, Any] = {"ok": True, "saved": entry}
        if other or not files:
            body["reload"] = await self.reload_voice()
        if screen_files:
            body["screens"] = await self.reload_screens()
        return body

    def _dry(self, req: web.Request, body: dict[str, Any]) -> bool:
        flag = str(req.query.get("dry_run") or "").lower()
        return flag in ("1", "true", "yes") or bool(body.get("dry_run"))

    # ------------------------------------------------------------------ events (alerts on screens, events/)
    async def post_event(self, req: web.Request) -> web.Response:
        """An alert from an automation or a script. The voice engine checks and delivers it; `via` (who sent it,
        from the token or the person, never the payload) makes the alert's source line."""
        body = await _json_object(req)
        status, data = await self._control_json("POST", "/events", {"via": str(req["user"] or ""), "event": body}, 10)
        if status < 300:
            log.info("event %s from %s", data.get("id"), req["user"])
        return web.json_response(data, status=status)

    async def list_events(self, req: web.Request) -> web.Response:
        q = "?active=1" if req.query.get("active") in ("1", "true", "yes") else ""
        status, data = await self._control_json("GET", "/events" + q, None, 10)
        return web.json_response(data, status=status)

    async def ack_event(self, req: web.Request) -> web.Response:
        """Got it, from a screen Homespeak doesn't draw (#97): taken down everywhere, acked by the caller."""
        path = "/events/" + quote(req.match_info["eid"], safe="") + "/ack"
        status, data = await self._control_json("POST", path, {"by": str(req["user"] or "")}, 10)
        return web.json_response(data, status=status)

    # ------------------------------------------------------------------ the voice engine: restart (#3)
    async def restart_voice(self, req: web.Request) -> web.Response:
        """Settings > Advanced > System's Restart: the voice engine stops once no device has a turn under way or a
        timer or alarm ringing, and the supervisor starts it again. `busy` lists the devices it waits for."""
        status, data = await self._control_json("POST", "/restart", {}, 5)
        if status < 300:
            log.info("voice engine restart asked by %s (waiting for: %s)", req["user"],
                     ", ".join(data.get("busy") or []) or "nothing")
        return web.json_response(data, status=status)

    # ------------------------------------------------------------------ conversations (the turn log, turnlog/api.py)
    async def conversations(self, req: web.Request) -> web.Response:
        """The conversations, latest first, with the filters of the page (device, room, status, q, since, until)."""
        status, data = await self._control_json("GET", "/conversations?" + urlencode(req.query), None, 15)
        return web.json_response(data, status=status)

    async def conversation(self, req: web.Request) -> web.Response:
        """One conversation's turns in order, with the timer events on its device around it."""
        path = "/conversations/" + quote(req.match_info["sid"], safe="")
        status, data = await self._control_json("GET", path, None, 15)
        return web.json_response(data, status=status)

    async def conversation_turns(self, req: web.Request) -> web.Response:
        status, data = await self._control_json("GET", "/turns?" + urlencode(req.query), None, 15)
        return web.json_response(data, status=status)

    async def timer_history(self, req: web.Request) -> web.Response:
        status, data = await self._control_json("GET", "/timer-history?" + urlencode(req.query), None, 15)
        return web.json_response(data, status=status)

    # ------------------------------------------------------------------ reports (what the turns cost, #141)
    async def report_cost(self, req: web.Request) -> web.Response:
        """The range's cost in all, per user, part, model and month (turnlog/cost.py)."""
        status, data = await self._control_json("GET", "/costs?" + urlencode(req.query), None, 30)
        return web.json_response(data, status=status)

    async def report_cost_sessions(self, req: web.Request) -> web.Response:
        status, data = await self._control_json("GET", "/costs/sessions?" + urlencode(req.query), None, 30)
        return web.json_response(data, status=status)

    async def _control_stream(self, req: web.Request, path: str, ctype: str,
                              extra: dict[str, str] | None = None) -> web.StreamResponse:
        """A control API GET passed through as it comes (the export, a turn's audio)."""
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=600, sock_read=60))
        try:
            r = await session.get(self.control_url + path, headers={"Authorization": f"Bearer {read_token()}"})
        except Exception as e:  # noqa: BLE001
            await session.close()
            return web.json_response({"ok": False, "error": f"voice engine not reachable: {e}"}, status=503)
        try:
            if r.status >= 400:
                return web.json_response({"ok": False, "error": (await r.text())[:300] or r.reason}, status=r.status)
            resp = web.StreamResponse(headers={"Content-Type": ctype, **(extra or {}), **SECURITY_HEADERS})
            await resp.prepare(req)
            async for chunk in r.content.iter_chunked(64 * 1024):
                await resp.write(chunk)
            await resp.write_eof()
            return resp
        finally:
            r.release()
            await session.close()

    async def conversations_export(self, req: web.Request) -> web.StreamResponse:
        """The matching turns as JSON lines (turns.jsonl), oldest first."""
        log.info("turn log exported by %s", req["user"])
        return await self._control_stream(req, "/turns/export?" + urlencode(req.query), "application/x-ndjson",
                                          {"Content-Disposition": 'attachment; filename="turns.jsonl"',
                                           "Cache-Control": "no-store"})

    async def conversation_audio(self, req: web.Request) -> web.StreamResponse:
        name = req.match_info["name"]
        if "/" in name or ".." in name or not name.endswith(".wav"):
            raise web.HTTPNotFound()
        return await self._control_stream(req, "/turns/audio/" + quote(name, safe=""), "audio/wav",
                                          {"Cache-Control": "private, max-age=3600"})

    async def list_timers(self, req: web.Request) -> web.Response:
        status, data = await self._control_json("GET", "/timers", None, 10)
        return web.json_response(data, status=status)

    async def timer_action(self, req: web.Request) -> web.Response:
        """POST /api/timers/{stop|snooze|extend}: as the screen's Stop, Snooze and +1 min (#97)."""
        action = req.match_info["action"]
        if action not in ("stop", "snooze", "extend"):
            raise web.HTTPNotFound()
        body = await _json_object(req)
        status, data = await self._control_json("POST", "/timers/" + action, body, 10)
        if status < 300:
            log.info("timers %s %s by %s", action, body.get("ids") or body.get("id"), req["user"])
        return web.json_response(data, status=status)

    async def delete_event(self, req: web.Request) -> web.Response:
        eid = req.match_info.get("eid") or ""
        if eid:
            path = "/events/" + quote(eid, safe="")
        elif req.query.get("dedupe"):
            path = "/events?" + urlencode({"dedupe": req.query["dedupe"]})
        else:
            raise web.HTTPUnprocessableEntity(text="name an event id or ?dedupe=")
        status, data = await self._control_json("DELETE", path, None, 10)
        return web.json_response(data, status=status)

    async def screens(self, req: web.Request) -> web.Response:
        from ..screens.model import ScreenError, load_text
        folder = self.store.root / "screens"
        docs: dict[str, Any] = {}
        broken: list[dict[str, Any]] = []
        if folder.is_dir():
            for path in sorted(folder.glob("*.yaml")):
                try:
                    docs[path.stem] = load_text(path.stem, path.read_text())
                except (ScreenError, OSError) as e:
                    broken.append({"name": path.stem, "error": str(e)})
        live = {}
        status = await self.screens_status()
        if status:
            live = {row["name"]: row for row in status.get("screens") or []}
        out = list(broken)
        for name, doc in docs.items():
            row = {"name": name, "enabled": doc["enabled"], "topic": doc["topic"], "board": doc.get("board") or "",
                   "protocol": doc["protocol"], "paired_voice": doc.get("paired_voice") or "",
                   "pages": [{"id": page["id"], "type": page["type"], "title": page["title"]} for page in doc["pages"]],
                   "doorbell": any(page["type"] == "doorbell" for page in doc["pages"])}
            if name in live:
                row["online"] = live[name].get("online", False)
                row["page"] = live[name].get("page") or ""
                row["note"] = live[name].get("note") or ""
            out.append(row)
        return web.json_response({"screens": out, "engine": bool(status)})

    def _screen_or_404(self, name: str) -> dict[str, Any]:
        try:
            return self.store.screen(name)
        except StoreError as e:
            if str(e).startswith("no screen"):
                raise web.HTTPNotFound(text=str(e)) from None
            raise

    async def screen_icon_subset(self, req: web.Request) -> web.Response:
        """The icons a screen with the smaller icon font draws (caps `screen.icons: subset`, the CrowPanel 7.0), so
        the page editor offers only those (#159); a save naming another is still refused (screens/model.py)."""
        from ..screens.model import subset_icons
        return web.json_response({"icons": sorted(f"mdi:{n}" for n in subset_icons())})

    async def screen_doc(self, req: web.Request) -> web.Response:
        return web.json_response({"screen": self._screen_or_404(req.match_info["name"])})

    async def save_screen_doc(self, req: web.Request) -> web.Response:
        body = await _json_object(req)
        doc = body.get("doc") if isinstance(body.get("doc"), dict) else body.get("screen")
        if not isinstance(doc, dict):
            raise web.HTTPBadRequest(text="doc must be the screen mapping")
        name = req.match_info["name"]
        if self._dry(req, body):
            self.store.validate_screen(name, doc)
            return web.json_response({"ok": True, "dry_run": True})
        entry = self.store.save_screen(name, doc, req["user"])
        return web.json_response(await self._after_save(entry))

    async def validate_screen(self, req: web.Request) -> web.Response:
        body = await _json_object(req)
        name = req.match_info["name"]
        doc = body.get("doc") if isinstance(body.get("doc"), dict) else None
        if doc is None and isinstance(body.get("pages"), list):
            doc = self.store.screen(name)
            doc["pages"] = body["pages"]
        if not isinstance(doc, dict):
            raise web.HTTPBadRequest(text="doc must be the screen mapping")
        self.store.validate_screen(name, doc)
        return web.json_response({"ok": True})

    async def screen_pages(self, req: web.Request) -> web.Response:
        doc = self._screen_or_404(req.match_info["name"])
        return web.json_response({"pages": doc["pages"], "default_page": doc["default_page"]})

    async def save_screen_pages(self, req: web.Request) -> web.Response:
        body = await _json_object(req)
        pages = body.get("pages")
        if not isinstance(pages, list):
            raise web.HTTPBadRequest(text="pages must be a list")
        name = req.match_info["name"]
        self._screen_or_404(name)
        entry = self.store.save_screen_pages(name, pages, req["user"], dry_run=self._dry(req, body))
        if entry.get("dry_run"):
            return web.json_response({"ok": True, "dry_run": True})
        return web.json_response(await self._after_save(entry))

    async def save_screen_settings(self, req: web.Request) -> web.Response:
        body = await _json_object(req)
        settings = body.get("settings") if isinstance(body.get("settings"), dict) else {
            key: value for key, value in body.items() if key != "dry_run"}
        name = req.match_info["name"]
        self._screen_or_404(name)
        entry = self.store.save_screen_settings(name, settings, req["user"], dry_run=self._dry(req, body))
        if entry.get("dry_run"):
            return web.json_response({"ok": True, "dry_run": True})
        return web.json_response(await self._after_save(entry))

    async def show_screen(self, req: web.Request) -> web.Response:
        body = await _json_object(req)
        status, data = await self._screens_call("POST", "/show",
                                                {"name": req.match_info["name"], "page": body.get("page") or ""}, 8)
        return web.json_response(data, status=200 if status < 400 else status)

    async def ring_screen(self, req: web.Request) -> web.Response:
        status, data = await self._screens_call("POST", "/ring", {"name": req.match_info["name"]}, 8)
        return web.json_response(data, status=200 if status < 400 else status)

    async def preview_screen(self, req: web.Request) -> web.Response:
        """Commands for a page, including a draft that has not been saved. Nothing is published.

        When the screen process is up it renders with live Home Assistant states. Otherwise the
        values are blank and the layout is still drawn.
        """
        from ..screens.model import ScreenError, validate
        from ..screens.render import render
        body = await _json_object(req)
        name = req.match_info["name"]
        draft = body.get("doc") if isinstance(body.get("doc"), dict) else None
        try:
            doc = validate(name, draft, strict=True) if draft is not None else self._screen_or_404(name)
        except ScreenError as e:
            raise StoreError(str(e)) from None
        page = str(body.get("page") or doc.get("default_page") or "")
        if not page and doc["pages"]:
            page = doc["pages"][0]["id"]
        status, data = await self._screens_call(
            "POST", "/preview", {"name": name, "page": page, "doc": doc}, 8)
        if status < 400 and data.get("messages"):
            return web.json_response(data)
        if status not in (0, 503) and data.get("error"):
            raise StoreError(str(data["error"]))
        try:
            frame = render(doc, page or "screensaver", lambda _entity: None)
        except KeyError:
            raise StoreError(f"no page {page!r}") from None
        return web.json_response({"ok": True, "page": frame.page_id, "messages": frame.messages, "note": frame.note,
                                  "board": doc.get("board") or "sunton-4.3", "protocol": frame.protocol})

    # ------------------------------------------------------------------ photos (the screensaver's source)
    def _photo_key(self, url: str) -> str:
        """The stored key, only for the server it was entered for (IMMICH_KEY_URL)."""
        from ..photos.config import read_key
        return read_key(self.secrets.path.parent, url)

    def _bind_photo_key(self, key: str, url: str, who: str, why: str) -> None:
        """Store (or with "" clear) the key together with the server it is for: the two always change at once."""
        from ..photos.config import KEY_NAME, URL_NAME
        self.secrets.set(KEY_NAME, key)
        self.secrets.set(URL_NAME, url if key else "")
        log.info("secret %s %s by %s (%s)", KEY_NAME, "set" if key else "cleared", who, why)

    async def photos(self, req: web.Request) -> web.Response:
        """The photo source as the page shows it: the server, whether a key is set for it (never the key), the
        albums chosen (ids; their names come from the server when the page lists them)."""
        from ..photos.config import KEY_NAME
        doc = self.store.photos()
        url = doc["immich"]["url"]
        where = self.secrets.status().get(KEY_NAME, {}).get("from", "missing")
        if where != "missing" and not (url and self._photo_key(url)):
            where = "other server" if url else "missing"
        return web.json_response({"source": doc["source"], "url": url, "albums": doc["albums"], "key": where,
                                  "season_days": doc["season_days"]})

    async def save_photos(self, req: web.Request) -> web.Response:
        """PUT {url, key?, albums, season_days?}. The key is write-only and is stored with the server it was entered for; a new
        server address without a key clears it. A scoped API token may change the albums only: the key and the
        server address are for a signed-in person or a whole-API token (as every other secret is, D137)."""
        from ..photos.base import PhotoError
        from ..photos.config import dump as dump_photos
        from ..photos.immich import check_url
        body = await _json_object(req)
        doc = self.store.photos()
        url = doc["immich"]["url"]
        if "url" in body:
            try:
                url = check_url(str(body.get("url") or "")) if body.get("url") else ""
            except PhotoError as e:
                raise StoreError(str(e)) from None
        key = body.get("key")
        if key is not None and not isinstance(key, str):
            raise web.HTTPBadRequest(text="key must be text")
        key = (key or "").strip()
        moved = url != doc["immich"]["url"]
        if _scoped_token(req) and (key or moved):
            raise web.HTTPForbidden(text="a scoped API token can change the albums only; the server and key are set "
                                         "by a signed-in person or a whole-API token")
        if key and not url:
            raise StoreError("enter the server's address with the key")
        albums = body.get("albums", doc["albums"] if not moved else [])
        new = {**doc, "immich": {"url": url}, "albums": albums}
        if "season_days" in body:
            new["season_days"] = body["season_days"]
        if self._dry(req, body):
            try:
                self.store.check({"photos.yaml": dump_photos(new)})
            except PhotoError as e:
                raise StoreError(str(e)) from None
            return web.json_response({"ok": True, "dry_run": True})
        entry = self.store.save_photos(new, req["user"])
        if key:
            self._bind_photo_key(key, url, req["user"], "photos")
        elif moved:
            self._bind_photo_key("", "", req["user"], "the photo server changed")
        out = await self._after_save(entry)
        if (key or moved) and entry.get("unchanged"):
            out["screens"] = await self.reload_screens()
        return web.json_response(out)

    async def photo_albums(self, req: web.Request) -> web.Response:
        """POST {url?, key?}: connect and list the server's albums (name, count, id), to pick from. Without a key
        it uses the stored one, and only for the server it was entered for. A scoped API token may list the saved
        server's albums only (no address or key of its own); a whole-API token may do what the page does (D137). Errors from an unsaved address say little: this is
        not a way to probe what listens where."""
        from ..photos.base import PhotoError
        from ..photos.immich import ImmichSource, check_url
        body = await _json_object(req)
        saved = self.store.photos()["immich"]["url"]
        key = str(body.get("key") or "").strip()
        if _scoped_token(req) and (key or (body.get("url") and body.get("url") != saved)):
            raise web.HTTPForbidden(text="a scoped API token can list the saved server's albums only")
        try:
            url = check_url(str(body.get("url") or saved))
        except PhotoError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=422)
        try:
            if not key:
                key = self._photo_key(url)
                if not key:
                    raise PhotoError("enter the API key for this server")
            source = ImmichSource(url, key)
            try:
                albums = await source.albums()
            finally:
                await source.close()
        except PhotoError as e:
            text = str(e) if url == saved or e.refused or "API key" in str(e) else "no Immich answered at that address"
            return web.json_response({"ok": False, "error": text}, status=422)
        return web.json_response({"ok": True, "albums": [{"id": a.id, "name": a.name, "count": a.count}
                                                         for a in albums]})

    async def set_secret(self, req: web.Request) -> web.Response:
        name = req.match_info["name"]
        if name == "HA_URL":
            # only with the token, under Integrations: the saved token never goes to an address it wasn't typed for
            raise StoreError("set Home Assistant's address under Settings, Integrations, Home Assistant")
        if name == "IMMICH_KEY_URL":
            # set only with the key (Integrations > Immich, or PUT api/photos): the saved key never goes elsewhere
            raise StoreError("set the photo server under Settings, Integrations, Immich, with its key")
        b = await req.json()
        if name == "MQTT_HOST" and _is_token(req) and self.secrets.get("MQTT_PASSWORD") and \
                str(b.get("value") or "").strip() != self.secrets.get("MQTT_HOST"):
            # the saved MQTT login only goes to the host it was set for: a token clears the password first (D137)
            raise StoreError("clear MQTT_PASSWORD before moving MQTT to another host, then set it again")
        try:
            self.secrets.set(name, str(b.get("value") or ""))
        except KeyError:
            raise web.HTTPNotFound(text="unknown secret") from None
        log.info("secret %s %s by %s", name, "set" if b.get("value") else "cleared", req["user"])
        if name == "IMMICH_API_KEY":
            # set here rather than under Photos: it is for the server photos.yaml names now
            self.secrets.set("IMMICH_KEY_URL", self.store.photos()["immich"]["url"] if b.get("value") else "")
            await self.reload_screens()
            note = "the screen engine has it now"
        elif name in ("HA_SCREENS_TOKEN", "MQTT_HOST", "MQTT_USERNAME", "MQTT_PASSWORD"):
            note = "the screen engine reads it when it next starts"
        else:
            note = "the voice engine reads it when it next starts"
        return web.json_response({"ok": True, "note": note})

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self.headers, self.errors, self.guard], client_max_size=1 << 20)
        r = app.router
        r.add_get("/", self.index)
        r.add_get("/signin", self.signin_page)
        r.add_get("/auth/oidc/login", self.oidc_login)
        r.add_get("/auth/oidc/callback", self.oidc_callback)
        r.add_get("/manifest.webmanifest", self.manifest)
        r.add_get("/favicon.ico", self.favicon)
        r.add_static("/ui/", UI, append_version=False)
        r.add_get("/healthz", self.healthz)
        r.add_get("/api/me", self.me)
        r.add_post("/api/login", self.login)
        r.add_post("/api/logout", self.logout)
        r.add_get("/api/agents", self.agents)
        r.add_post("/api/agents", self.create_agent)
        r.add_get("/api/agents/{name}", self.agent)
        r.add_put("/api/agents/{name}", self.save_agent)
        r.add_post("/api/agents/{name}/validate", self.validate_agent)
        r.add_delete("/api/agents/{name}", self.delete_agent)
        r.add_get("/api/tts-voices", self.tts_voice_options)
        r.add_get("/api/history", self.history)
        r.add_post("/api/history/{id}/restore", self.restore)
        r.add_get("/api/devices", self.devices)
        r.add_post("/api/devices", self.create_device)
        r.add_get("/api/devices/{name}", self.device_detail)
        r.add_put("/api/devices/{name}", self.save_device)
        r.add_delete("/api/devices/{name}", self.delete_device)
        r.add_put("/api/devices/{name}/agent", self.device_agent)
        r.add_post("/api/devices/{name}/say", self.device_say)
        r.add_post("/api/devices/{name}/test-mode", self.device_test_mode)
        r.add_put("/api/default-agent", self.default_agent)
        r.add_get("/api/firmware", self.firmware_status)
        r.add_post("/api/firmware/check", self.firmware_check)
        r.add_put("/api/firmware/settings", self.firmware_settings)
        r.add_post("/api/firmware/update", self.firmware_update)
        r.add_post("/api/firmware/jobs/{jid}/cancel", self.firmware_cancel)
        r.add_get("/api/pairing", self.pairing)
        r.add_post("/api/pairing/{rid}/approve", self.pairing_approve)
        r.add_post("/api/pairing/{rid}/reject", self.pairing_reject)
        r.add_get("/api/pairing/tokens", self.pairing_tokens)
        r.add_delete("/api/pairing/tokens/{tid}", self.pairing_revoke)
        r.add_get("/api/ha/areas", self.ha_areas)
        r.add_get("/api/ha/entities", self.ha_entities)
        r.add_get("/api/voice-access", self.voice_access)
        r.add_put("/api/voice-access", self.save_voice_access)
        r.add_get("/api/voice-access/import", self.voice_access_import)
        r.add_post("/api/events", self.post_event)
        r.add_get("/api/events", self.list_events)
        r.add_delete("/api/events", self.delete_event)
        r.add_delete("/api/events/{eid}", self.delete_event)
        r.add_post("/api/events/{eid}/ack", self.ack_event)
        r.add_post("/api/voice-engine/restart", self.restart_voice)
        r.add_get("/api/timers", self.list_timers)
        r.add_get("/api/conversations", self.conversations)
        r.add_get("/api/reports/cost", self.report_cost)
        r.add_get("/api/reports/cost/sessions", self.report_cost_sessions)
        r.add_get("/api/conversations/turns", self.conversation_turns)
        r.add_get("/api/conversations/timers", self.timer_history)
        r.add_get("/api/conversations/export", self.conversations_export)
        r.add_get("/api/conversations/audio/{name}", self.conversation_audio)
        r.add_get("/api/conversations/{sid}", self.conversation)
        r.add_post("/api/timers/{action}", self.timer_action)
        r.add_get("/api/screens", self.screens)
        r.add_get("/api/screen-icons/subset", self.screen_icon_subset)
        r.add_get("/api/screens/{name}", self.screen_doc)
        r.add_put("/api/screens/{name}", self.save_screen_doc)
        r.add_post("/api/screens/{name}/validate", self.validate_screen)
        r.add_get("/api/screens/{name}/pages", self.screen_pages)
        r.add_put("/api/screens/{name}/pages", self.save_screen_pages)
        r.add_post("/api/screens/{name}/pages/validate", self.validate_screen)
        r.add_put("/api/screens/{name}/settings", self.save_screen_settings)
        r.add_post("/api/screens/{name}/show", self.show_screen)
        r.add_post("/api/screens/{name}/ring", self.ring_screen)
        r.add_post("/api/screens/{name}/preview", self.preview_screen)
        r.add_get("/api/photos", self.photos)
        r.add_put("/api/photos", self.save_photos)
        r.add_post("/api/photos/albums", self.photo_albums)
        r.add_post("/api/chat", self.chat)
        r.add_post("/api/chat/audio", self.chat_audio)
        r.add_get("/api/chat/stream", self.chat_stream)
        r.add_get("/api/chat/me", self.chat_me)
        r.add_post("/api/chat/speak", self.chat_speak)
        r.add_post("/api/chat/voice-preview", self.voice_preview)
        r.add_get("/api/settings/secrets", self.secrets_status)
        r.add_get("/api/settings/household", self.household)
        r.add_put("/api/settings/night", self.set_night)
        r.add_get("/api/settings/home-assistant", self.ha_settings)
        r.add_post("/api/settings/home-assistant/test", self.ha_test)
        r.add_get("/api/settings/tts-voices", self.tts_voice_options)
        r.add_get("/api/settings/people", self.people)
        r.add_put("/api/settings/people/{key}", self.save_person)
        r.add_delete("/api/settings/people/{key}", self.delete_person)
        r.add_get("/api/settings/voices", self.voices)
        r.add_post("/api/settings/voices/{person}/enroll", self.voice_enroll)
        r.add_delete("/api/settings/voices/{person}", self.voice_delete)
        r.add_put("/api/settings/secrets/{name}", self.set_secret)
        IntegrationsAPI(self).routes(r)
        from .mcp_api import McpAPI
        McpAPI(self).routes(r)
        self.evals.routes(r, app)
        return app


def make_core() -> Core:
    secrets = Secrets(data_dir() / "secrets.yaml")
    oidc = OIDCClient(OIDCConfig.from_env(secrets=secrets))
    sessions = Sessions(
        data_dir() / "core" / "session.key",
        lambda: secrets.get("ADMIN_PASSWORD"),
        allow_without_password=lambda: oidc.enabled,
    )
    return Core(Store(config_dir()), secrets, sessions, oidc=oidc, firmware=FirmwareFeed(data_dir() / "firmware"))


async def _tls_context(wait_s: float):
    """HTTPS with the voice engine's certificate (the same pinned one: compare the browser's fingerprint with the
    pin once), so the password never crosses the LAN in the clear. On a first start the voice engine makes the
    certificate; wait for it a little, then exit so the supervisor starts core again: never plain http on its own.
    HOMESPEAK_WEB_TLS=off serves plain http (behind a reverse proxy)."""
    if (os.environ.get("HOMESPEAK_WEB_TLS") or "auto").lower() in ("off", "false", "0", "no"):
        return None
    tls = data_dir() / "voice" / "tls"
    cert, key = tls / "cert.pem", tls / "key.pem"
    deadline = time.monotonic() + wait_s
    while not (cert.exists() and key.exists()):
        if time.monotonic() > deadline:
            raise SystemExit(f"no certificate in {tls} yet; core starts again shortly (HOMESPEAK_WEB_TLS=off for http)")
        await asyncio.sleep(0.5)
    from ..voice.tls import server_context
    return server_context(cert, key)


async def serve(stop: asyncio.Event | None = None) -> None:
    import signal
    core = make_core()
    runner = web.AppRunner(core.app(), access_log=None)
    await runner.setup()
    ssl = await _tls_context(30)
    await web.TCPSite(runner, os.environ.get("HOMESPEAK_WEB_HOST", "0.0.0.0"), web_port(), ssl_context=ssl).start()
    log.info("web page on %s://<host>:%d (config %s)", "https" if ssl else "http", web_port(), core.store.root.resolve())
    if core.oidc.enabled:
        log.info("OIDC sign-in enabled (%s, issuer %s)", core.oidc.cfg.display_name, core.oidc.cfg.issuer)
    if not core.secrets.get("ADMIN_PASSWORD") and not core.oidc.enabled:
        log.warning("no ADMIN_PASSWORD or OIDC configured: the web page stays locked until one is set")
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    # the firmware releases, hourly, and what each device runs, every minute (core/firmware.py)
    pollers = [asyncio.create_task(core.firmware.run(stop)), asyncio.create_task(core.track_firmware(stop)),
               asyncio.create_task(core.updates.run(stop))]    # firmware updates Ryan approved, one at a time
    try:
        await stop.wait()
    finally:
        for t in pollers:
            t.cancel()
        await runner.cleanup()
