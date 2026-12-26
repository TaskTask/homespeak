# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The page's API for Settings > Integrations (under /api/settings/: a signed-in person
or a whole-API token, never a scoped one, D137).

    GET    /api/settings/integrations             the catalogue and the integrations set up, each with a status
    GET    /api/settings/integrations/{id}        one integration's page: keys (set or not, never the value), its
                                                  settings, what uses it and what stops working without it
    POST   /api/settings/integrations/{id}/test   try it, with keys typed on the page (not saved) or the saved ones
    PUT    /api/settings/integrations/{id}        add it, or change its keys and settings
    DELETE /api/settings/integrations/{id}        remove it: its saved keys and settings go

    GET    /api/settings/cars                     each car in voice.yaml: its make, dry run, and whether it is
                                                  signed in (and to which vehicles); never a token
    POST   /api/settings/cars/{car}/sign-in       {email, password}: sign the car in at its maker (D49); with
                                                  two-factor it answers {code_needed} and the maker sends a code
    POST   /api/settings/cars/{car}/code          {code}: the two-factor step
    PUT    /api/settings/cars/{car}/vehicle       {vehicle}: which of the account's vehicles this car is
    DELETE /api/settings/cars/{car}/sign-in       forget the car's login

A car's login is kept sealed in the secrets store (voice/cars/login.py), read by the voice engine at each send, so a
sign-in needs no restart. The email and password are used once and never kept, logged or shown back.

Keys are read by the voice and screen engines when they start (the supervisor puts the store into their
environment), so a change of key restarts the engines that use it; devices and screens relink on their own. GitHub's
token (GITHUB_ISSUES_TOKEN, "report a bug" by voice) restarts nothing: the voice engine reads it from the store at
each report (secretstore.LIVE), so saving it turns bug reports on and removing it turns them off at once."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from .integrations import (DEFAULT_VOICE, FASTMAIL_CALDAV, PROVIDERS, TYPES, Provider, added, can_add, from_server,
                           missing, secret_state)
from .store import StoreError

if TYPE_CHECKING:
    from .web import Core

log = logging.getLogger("homespeak.core")
CHECK_TIMEOUT = aiohttp.ClientTimeout(total=6)
STATUS_TTL_S = 60.0
GITHUB_API = "https://api.github.com"     # where GITHUB_ISSUES_TOKEN goes (tests point it at a fake)
LEVELS = ("owner", "known", "anyone")


CAR_PENDING_S = 600.0         # how long a sign-in waits for its two-factor code
CAR_TRIES = 5                 # sign-in attempts per car per CAR_TRIES_S (the maker locks accounts on its own too)
CAR_TRIES_S = 900.0
SIGN_IN_SAYS = {
    "bad_password": "The maker didn't accept that email and password.",
    "bad_code": "That code didn't work (or it ran out). Sign in again for a new one.",
    "locked": "The maker has locked the account for now. Try later, or unlock it in the maker's app.",
    "limited": "The maker is turning away sign-ins for now. Try again later.",
    "unreachable": "The maker didn't answer. Try again in a minute.",
    "changed": "The maker's sign-in has changed and this version can't follow it. Nothing was saved.",
}


class TestFailed(Exception):
    """A provider didn't accept the keys. The message is safe to show: no keys, no URLs."""


def _ha_url(url: str) -> str:
    text = str(url or "").strip().rstrip("/")
    p = urlsplit(text)
    if p.scheme not in ("http", "https") or not p.hostname or p.query or p.fragment or p.path not in ("", "/api"):
        raise StoreError("Home Assistant's address looks like https://homeassistant.local:8123")
    return text.removesuffix("/api")


async def _get(url: str, headers: dict[str, str]) -> tuple[int, Any]:
    try:
        async with aiohttp.ClientSession(timeout=CHECK_TIMEOUT) as s:
            async with s.get(url, headers=headers) as r:
                try:
                    data = await r.json(content_type=None)
                except ValueError:
                    data = None
                return r.status, data
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        raise TestFailed(f"no answer ({type(e).__name__})") from None


class IntegrationsAPI:
    def __init__(self, core: "Core"):
        self.core = core
        self._status: dict[str, tuple[float, dict[str, str]]] = {}

    # ------------------------------------------------------------------ what is set up
    def _secrets(self) -> dict[str, dict[str, str]]:
        return self.core.secrets.status()

    def _present(self, secrets: dict[str, dict[str, str]] | None = None) -> set[str]:
        secrets = secrets or self._secrets()
        cal, photos = self.core.store.calendar_settings(), self.core.store.photos()
        ha_url = self.core.secrets.get("HA_URL")
        return {pid for pid in PROVIDERS if added(pid, secrets, cal, photos, ha_url)}

    def _agents(self) -> list[dict[str, Any]]:
        """Each agent's model and voice vendor ("" when it speaks with the default voice)."""
        store = self.core.store
        _, voice = store._voice_yaml()
        brains = voice.get("brains") or {}
        out = []
        for n in store.agent_names():
            try:
                s = store.agent(n)["settings"]
            except StoreError:
                continue
            llm, tts = s.get("llm") or {}, s.get("tts") or {}
            brain = brains.get(s.get("brain") or voice.get("brain") or "") or {}
            model = llm.get("model") or (brain.get("llm") or {}).get("model") or s.get("brain") or ""
            out.append({"name": n, "model": str(model), "vendor": str(tts.get("vendor") or ""),
                        "voice": str(tts.get("voice") or "")})
        return out

    def _photo_screens(self) -> list[str]:
        out = []
        for n in self.core.store.screen_names():
            try:
                if ((self.core.store.screen(n).get("screensaver") or {}).get("kind")) == "photos":
                    out.append(n)
            except StoreError:
                continue
        return out

    def _detail(self, pid: str, cal: dict[str, Any], agents: list[dict[str, Any]], ha: dict[str, Any]) -> str:
        def n(k: int, one: str) -> str:
            return f"{k} {one}{'' if k == 1 else 's'}"
        if pid == "openrouter":
            return f"{n(len(agents), 'agent')} use it" if agents else "No agents yet"
        if pid == "elevenlabs":
            k = sum(1 for a in agents if a["vendor"] in ("", "elevenlabs"))
            return f"Listening · default voice · {n(k, 'agent')}"
        if pid == "fish":
            names = [a["name"] for a in agents if a["vendor"] == "fish"]
            return f"{n(len(names), 'agent')} ({', '.join(names)})" if names else "No agent speaks with it yet"
        if pid == "home_assistant":
            host = urlsplit(self.core.secrets.get("HA_URL") or ha.get("url") or "").hostname or ""
            if ha.get("ha_entities") is not None:
                return f"{host} · {ha.get('voice_entities') or 0:,} of {ha['ha_entities']:,} entities for voice".lstrip(" ·")
            return host or "Address not set"
        if pid == "tomtom":
            return "Travel times and route maps"
        if pid in ("fastmail", "ha_calendars"):
            k = sum(1 for c in cal["calendars"] if c["name"].startswith("calendar.") == (pid == "ha_calendars"))
            return f"{n(k, 'calendar')} read"
        if pid == "immich":
            doc = self.core.store.photos()
            host = urlsplit(doc["immich"]["url"]).hostname or ""
            return f"{host} · {n(len(doc['albums']), 'album')}".lstrip(" ·")
        if pid == "github":
            cfg = self._bug_reports()
            return f"Issues on {cfg.repo}" if cfg.enabled else "Off in voice.yaml (bug_reports: false)"
        return ""

    def _bug_reports(self) -> Any:
        """voice.yaml's `bug_reports:` (the defaults when it's missing or doesn't parse: the voice engine says why)."""
        from ..voice.bugreport.report import BugReportsConfig, BugReportsError
        _, doc = self.core.store._voice_yaml()
        try:
            return BugReportsConfig.parse(doc.get("bug_reports"))
        except BugReportsError:
            return BugReportsConfig()

    async def _ha_status(self) -> tuple[int, dict[str, Any]]:
        return await self.core._control_json("GET", "/ha/status", None, 5)

    async def _status_of(self, pid: str, secrets: dict[str, dict[str, str]], ha: tuple[int, dict[str, Any]],
                         fresh: bool = False) -> dict[str, str]:
        """{level: ok|attn|bad, text}: from a quick check, kept a minute so opening Settings doesn't call every
        provider each time."""
        hit = self._status.get(pid)
        if hit and not fresh and time.monotonic() - hit[0] < STATUS_TTL_S:
            return hit[1]
        p = PROVIDERS[pid]
        if missing(p, secrets):
            out = {"level": "attn", "text": "Needs " + " and ".join(m.lower() for m in missing(p, secrets))}
        elif pid == "home_assistant":
            status, res = ha
            out = ({"level": "ok", "text": "Connected"} if res.get("connected") else
                   {"level": "attn", "text": "Not connected" if status < 400 else "Unknown"})
        elif pid == "ha_calendars":
            out = ({"level": "ok", "text": "Connected"} if ha[1].get("connected")
                   else {"level": "attn", "text": "Home Assistant not connected"})
        elif pid in ("tomtom",):
            out = {"level": "ok", "text": "Key saved"}
        elif pid == "immich":
            out = await self._immich_status()
        elif pid == "github":
            out = await self._github_status()
        else:
            try:
                await self._test(p, {}, None)
                out = {"level": "ok", "text": "Connected"}
            except TestFailed as e:
                out = {"level": "bad", "text": str(e)[:60]}
            except StoreError as e:
                out = {"level": "attn", "text": str(e)[:60]}
        self._status[pid] = (time.monotonic(), out)
        return out

    async def _github_status(self) -> dict[str, str]:
        """Set, then works or rejected: the same check as Test (it creates nothing)."""
        from ..voice.bugreport.github import AccessError
        cfg = self._bug_reports()
        try:
            await self._github_check(self.core.secrets.get("GITHUB_ISSUES_TOKEN"), cfg.repo)
        except AccessError as e:
            return {"level": "attn" if e.kind == "unreachable" else "bad",
                    "text": {"rejected": "Token rejected", "no_access": "Can't create issues"}.get(e.kind, "GitHub didn't answer")}
        if not cfg.enabled:
            return {"level": "attn", "text": "Works · off in voice.yaml"}
        return {"level": "ok", "text": "Works"}

    async def _github_check(self, token: str, repo: str) -> str:
        from ..voice.bugreport.github import check_access
        return await check_access(token, repo, api=GITHUB_API)

    async def _immich_status(self) -> dict[str, str]:
        doc = self.core.store.photos()
        url = doc["immich"]["url"]
        if not url:
            return {"level": "attn", "text": "Needs the server's address"}
        try:
            albums = await self._immich_albums(url, "")
        except TestFailed as e:
            return {"level": "bad", "text": str(e)[:60]}
        gone = [a for a in doc["albums"] if a not in {x["id"] for x in albums}]
        if gone:
            return {"level": "attn", "text": f"{len(gone)} album{'s' if len(gone) > 1 else ''} missing"}
        if not doc["albums"]:
            return {"level": "attn", "text": "No album chosen"}
        return {"level": "ok", "text": "Connected"}

    async def list(self, req: web.Request) -> web.Response:
        """?quick=1: at once, with the statuses already known (others null), so the page draws straight away and
        then asks again for the rest."""
        quick = req.query.get("quick") in ("1", "true")
        secrets = self._secrets()
        present = self._present(secrets)
        cal, agents = self.core.store.calendar_settings(), self._agents()
        ha = await self._ha_status() if present & {"home_assistant", "ha_calendars"} else (503, {})
        order = list(PROVIDERS)
        ids = sorted(present, key=lambda pid: (list(TYPES).index(PROVIDERS[pid].type), order.index(pid)))
        if quick:
            now = time.monotonic()
            statuses = [hit[1] if (hit := self._status.get(pid)) and now - hit[0] < STATUS_TTL_S else None for pid in ids]
        else:
            statuses = await asyncio.gather(*(self._status_of(pid, secrets, ha) for pid in ids))
        items = [{"id": pid, "type": PROVIDERS[pid].type, "name": PROVIDERS[pid].name,
                  "detail": self._detail(pid, cal, agents, ha[1]), "status": st,
                  "default": pid == DEFAULT_VOICE} for pid, st in zip(ids, statuses)]
        return web.json_response({"ok": True, "integrations": items, **self._catalogue(present)})

    def _catalogue(self, present: set[str]) -> dict[str, Any]:
        providers = []
        for pid, p in PROVIDERS.items():
            ok, why = can_add(pid, present)
            providers.append({"id": pid, "type": p.type, "name": p.name, "what": p.what, "help": p.help,
                              "steps": list(p.steps),
                              "needs": p.needs, "can_add": ok, "why_not": why,
                              "secrets": [{"key": s.key, "label": s.label, "login": s.login} for s in p.secrets]})
        return {"types": [{"id": k, **v} for k, v in TYPES.items()], "providers": providers}

    def _provider(self, req: web.Request) -> Provider:
        pid = req.match_info["id"]
        if pid not in PROVIDERS:
            raise web.HTTPNotFound(text="no such integration")
        return PROVIDERS[pid]

    # ------------------------------------------------------------------ one integration's page
    async def detail(self, req: web.Request) -> web.Response:
        p = self._provider(req)
        secrets = self._secrets()
        present = self._present(secrets)
        if p.id not in present:
            raise web.HTTPNotFound(text=f"{p.name} isn't set up")
        cal, agents = self.core.store.calendar_settings(), self._agents()
        ha = await self._ha_status() if p.id in ("home_assistant", "ha_calendars") else (503, {})
        out: dict[str, Any] = {
            "ok": True, "id": p.id, "type": p.type, "type_label": TYPES[p.type]["label"], "name": p.name,
            "what": p.what, "help": p.help, "steps": list(p.steps), "secrets": secret_state(p, secrets),
            "default": p.id == DEFAULT_VOICE,
            "from_server": from_server(p, secrets) + [k for k in p.extra_secrets
                                                     if (secrets.get(k) or {}).get("from") == "environment"],
            "status": await self._status_of(p.id, secrets, ha),
            "detail": self._detail(p.id, cal, agents, ha[1]),
        }
        out.update(self._page(p, cal, agents, ha[1], secrets, present))
        return web.json_response(out)

    def _page(self, p: Provider, cal: dict[str, Any], agents: list[dict[str, Any]], ha: dict[str, Any],
              secrets: dict[str, dict[str, str]], present: set[str]) -> dict[str, Any]:
        """What only this provider's page shows: its settings, what uses it, what stops without it."""
        if p.id == "openrouter":
            return {"agents": [{"name": a["name"], "model": a["model"]} for a in agents],
                    "breaks": ["Every agent stops answering: they all use OpenRouter models."]}
        if p.id == "elevenlabs":
            users = [a for a in agents if a["vendor"] in ("", "elevenlabs")]
            return {"agents": users, "breaks": ["Listening stops on every device (speech to text)."] +
                    ([f"{', '.join(a['name'] for a in users)} lose their voice."] if users else [])}
        if p.id == "fish":
            users = [a for a in agents if a["vendor"] == "fish"]
            return {"agents": users, "breaks": [f"{a['name']} can't speak until it picks another voice." for a in users]
                    or ["Nothing: no agent speaks with Fish Audio."]}
        if p.id == "home_assistant":
            url = secrets.get("HA_URL") or {}
            feats = self.core.store.ha_features()
            return {"url": self.core.secrets.get("HA_URL") or ha.get("url") or "", "url_from": url.get("from", "missing"),
                    "connected": bool(ha.get("connected")), "version": ha.get("version") or "",
                    "ha_entities": ha.get("ha_entities"), "voice_entities": ha.get("voice_entities"),
                    "entity_error": ha.get("entity_error") or "", "features": feats,
                    "screens_token": (secrets.get("HA_SCREENS_TOKEN") or {}).get("from", "missing"),
                    "ha_calendars": "ha_calendars" in present,
                    "breaks": ["Voice can't see or control anything in the house.",
                               "Weather and the shopping list stop.", "Screens stop showing Home Assistant."] +
                    (["Home Assistant calendars go too."] if "ha_calendars" in present else [])}
        if p.id == "tomtom":
            return {"breaks": ["\"How long to…\" and route maps stop."]}
        if p.id in ("fastmail", "ha_calendars"):
            ha_names = p.id == "ha_calendars"
            mine = [c for c in cal["calendars"] if c["name"].startswith("calendar.") == ha_names]
            try:
                people = [{"key": r["key"], "name": r["say"]} for r in self.core.store.people()["people"]]
            except StoreError:
                people = []
            return {"calendars": mine, "cache_minutes": cal["cache_minutes"], "people": people,
                    "caldav_url": (cal["caldav"] or {}).get("url", "") if not ha_names else "",
                    "breaks": [f"Voice stops reading {', '.join(c['say'] for c in mine)}."] if mine else
                    ["Nothing: voice reads none of its calendars yet."]}
        if p.id == "github":
            cfg = self._bug_reports()
            return {"repo": cfg.repo, "enabled": cfg.enabled,
                    "breaks": ["\"Report a bug\" by voice stops: devices answer \"Bug reports aren't set up yet.\""]}
        if p.id == "immich":
            screens = self._photo_screens()
            return {"screens": screens, "breaks": ["Screens set to Photos show the clock instead."] if screens else
                    ["Nothing: no screen shows photos yet."]}
        return {}

    # ------------------------------------------------------------------ test
    async def _test(self, p: Provider, typed: dict[str, str], url: str | None) -> str:
        """Try the provider with the typed keys (or the saved ones). Returns what it said; raises TestFailed."""
        def key(name: str) -> str:
            return (typed.get(name) or "").strip() or self.core.secrets.get(name)
        if p.id == "openrouter":
            status, data = await _get("https://openrouter.ai/api/v1/key",
                                      {"Authorization": f"Bearer {key('OPENROUTER_API_KEY')}"})
            if status in (401, 403):
                raise TestFailed("OpenRouter refused the key")
            if status != 200:
                raise TestFailed(f"OpenRouter answered {status}")
            d = (data or {}).get("data") or {}
            if d.get("limit") is not None:
                return f"OpenRouter answered. Key limit ${d['limit']:.2f}, ${float(d.get('usage') or 0):.2f} used."
            return "OpenRouter answered."
        if p.id == "elevenlabs":
            status, data = await _get("https://api.elevenlabs.io/v1/models", {"xi-api-key": key("ELEVENLABS_API_KEY")})
            if status == 401 and "missing_permissions" in str(data):
                return "ElevenLabs knows the key (it isn't allowed to list models, which Homespeak doesn't need)."
            if status == 401:
                raise TestFailed("ElevenLabs refused the key")
            if status != 200:
                raise TestFailed(f"ElevenLabs answered {status}")
            return "ElevenLabs answered."
        if p.id == "fish":
            status, _ = await _get("https://api.fish.audio/apikey/self",
                                   {"Authorization": f"Bearer {key('FISH_AUDIO_API_KEY')}"})
            if status in (401, 402, 403):
                raise TestFailed("Fish Audio refused the key")
            if status != 200:
                raise TestFailed(f"Fish Audio answered {status}")
            return "Fish Audio answered."
        if p.id == "tomtom":
            return "TomTom has no free test call: the key is checked the first time it's used."
        if p.id == "home_assistant":
            saved = self.core.secrets.get("HA_URL") or ""
            base = _ha_url(url) if url else saved
            if not base:
                raise StoreError("enter Home Assistant's address")
            if base != saved and not typed.get("HA_TOKEN"):
                # the saved token only ever goes to the saved address: a new one needs the token typed with it
                raise StoreError("enter the access token with the new address")
            status, data = await _get(base + "/api/config", {"Authorization": f"Bearer {key('HA_TOKEN')}"})
            if status == 401:
                raise TestFailed("Home Assistant refused the token")
            if status != 200:
                raise TestFailed(f"Home Assistant answered {status}")
            return f"Home Assistant answered: version {(data or {}).get('version') or 'unknown'}."
        if p.id == "ha_calendars":
            status, res = await self._ha_status()
            if not res.get("connected"):
                raise TestFailed("Home Assistant isn't connected")
            return "Home Assistant is connected."
        if p.id == "fastmail":
            from zoneinfo import ZoneInfo

            from ..voice.cal import CalendarError
            from ..voice.cal.caldav import CalDAVSource
            user, pw = key("FASTMAIL_CALDAV_USERNAME"), key("FASTMAIL_CALDAV_PASSWORD")
            if not user or not pw:
                raise StoreError("enter the login and the app password")
            dav = self.core.store.calendar_settings()["caldav"].get("url") or FASTMAIL_CALDAV["url"]
            try:
                names = await CalDAVSource(dav, user, pw, ZoneInfo("UTC")).names()
            except CalendarError as e:
                raise TestFailed(str(e)) from None
            return f"Fastmail answered: {len(names)} calendar{'' if len(names) == 1 else 's'}."
        if p.id == "github":
            from ..voice.bugreport.github import AccessError
            token, repo = key("GITHUB_ISSUES_TOKEN"), self._bug_reports().repo
            if not token:
                raise StoreError("paste the token")
            try:
                expires = await self._github_check(token, repo)
            except AccessError as e:
                raise TestFailed(str(e)) from None
            return (f"Works: the token can create issues on {repo} (nothing was filed)."
                    + (f" It runs out on {expires}." if expires else ""))
        if p.id == "immich":
            albums = await self._immich_albums(url or self.core.store.photos()["immich"]["url"],
                                               (typed.get("IMMICH_API_KEY") or "").strip())
            return f"Immich answered: {len(albums)} album{'' if len(albums) == 1 else 's'}."
        return f"{p.name} answered."

    async def _immich_albums(self, url: str, key: str) -> list[dict[str, Any]]:
        from ..photos.base import PhotoError
        from ..photos.immich import ImmichSource, check_url
        try:
            url = check_url(url)
            key = key or self.core._photo_key(url)
            if not key:
                raise StoreError("enter the API key for this server")
            source = ImmichSource(url, key)
            try:
                albums = await source.albums()
            finally:
                await source.close()
        except PhotoError as e:
            raise TestFailed(str(e)) from None
        return [{"id": a.id, "name": a.name, "count": a.count} for a in albums]

    @staticmethod
    def _typed(body: dict[str, Any], p: Provider) -> dict[str, str]:
        raw = body.get("secrets") or {}
        if not isinstance(raw, dict):
            raise web.HTTPBadRequest(text="secrets must be a mapping")
        known = {s.key for s in p.secrets}
        bad = set(raw) - known
        if bad:
            raise web.HTTPBadRequest(text=f"{p.name} has no {sorted(bad)[0]}")
        return {k: str(v or "").strip() for k, v in raw.items() if isinstance(v, str) and v.strip()}

    async def test(self, req: web.Request) -> web.Response:
        from .web import _json_object
        p = self._provider(req)
        body = await _json_object(req)
        try:
            text = await self._test(p, self._typed(body, p), str(body.get("url") or "") or None)
        except TestFailed as e:
            if not body.get("secrets"):
                self._status.pop(p.id, None)        # the saved keys failed: the status checks again
            return web.json_response({"ok": False, "error": str(e)}, status=422)
        self._status.pop(p.id, None)
        return web.json_response({"ok": True, "text": text})

    # ------------------------------------------------------------------ add or change
    async def save(self, req: web.Request) -> web.Response:
        """PUT {secrets?: {KEY: value}, url?}. Adding: every key is needed and it is tested first. Changing: only
        the keys typed are replaced, and they are tested with the others still saved."""
        from .web import _json_object
        p = self._provider(req)
        body = await _json_object(req)
        who = req["user"]
        secrets = self._secrets()
        present = self._present(secrets)
        adding = p.id not in present
        if adding:
            ok, why = can_add(p.id, present)
            if not ok:
                raise StoreError(f"{p.name}: {why}")
        typed = self._typed(body, p)
        env_set = [k for k in typed if (secrets.get(k) or {}).get("from") == "environment"]
        if env_set:
            raise StoreError("that key is set on the server (its environment), which wins over the page; change it there")
        url = str(body.get("url") or "").strip()
        if p.id == "home_assistant" and url:
            url = _ha_url(url)
            if (secrets.get("HA_URL") or {}).get("from") == "environment" and url != self.core.secrets.get("HA_URL"):
                raise StoreError("Home Assistant's address is set on the server (HA_URL), which wins over the page")
            if (url != self.core.secrets.get("HA_URL") and str(who).startswith("api:")
                    and (secrets.get("HA_SCREENS_TOKEN") or {}).get("from") == "environment"):
                # the screens' token can't be cleared from here, and the screen engine would take it to the new
                # address: a token moves Home Assistant only once it is out of the environment (D137)
                raise StoreError("the screens' Home Assistant token is set on the server (HA_SCREENS_TOKEN): "
                                 "a token can't move Home Assistant while it is")
        if p.id == "immich" and url:
            from ..photos.base import PhotoError
            from ..photos.immich import check_url
            try:
                url = check_url(url)
            except PhotoError as e:
                raise StoreError(str(e)) from None
        if adding:
            need = [s.label for s in p.secrets if s.key not in typed and (secrets.get(s.key) or {}).get("from") == "missing"]
            if p.id in ("home_assistant", "immich") and not url and not (p.id == "home_assistant" and self.core.secrets.get("HA_URL")):
                need.insert(0, "the address")
            if need:
                raise StoreError("enter " + " and ".join(n.lower() if n != "the address" else n for n in need))
        if typed or url or adding:
            try:
                said = await self._test(p, typed, url or None)
            except TestFailed as e:
                return web.json_response({"ok": False, "error": f"Not saved: {e}"}, status=422)
        else:
            said = ""
        changed = False
        if p.id == "immich":
            changed = self._save_immich(url, typed.get("IMMICH_API_KEY", ""), who) or changed
        else:
            for k, v in typed.items():
                self.core.secrets.set(k, v)
                log.info("secret %s set by %s (integration %s)", k, who, p.id)
                changed = True
        if p.id == "home_assistant" and url and url != self.core.secrets.get("HA_URL"):
            self.core.secrets.set("HA_URL", url)
            log.info("HA_URL set to %s by %s", url, who)
            changed = True
            # the screens' token was for the old address: it never goes to the new one unless pasted again
            if (secrets.get("HA_SCREENS_TOKEN") or {}).get("from") == "store":
                self.core.secrets.set("HA_SCREENS_TOKEN", "")
                log.info("secret HA_SCREENS_TOKEN cleared by %s (Home Assistant's address changed)", who)
                out_note = "The screens' token was for the old address: paste it again under Advanced."
            else:
                out_note = ""
        else:
            out_note = ""
        entry: dict[str, Any] = {}
        if p.id == "fastmail" and not self.core.store.calendar_settings()["caldav"].get("url"):
            entry = self.core.store.save_calendar(who, caldav=dict(FASTMAIL_CALDAV), what="calendar: Fastmail added")
        if p.id == "ha_calendars" and adding:
            entry = self.core.store.save_calendar(who, home_assistant=True, what="calendar: Home Assistant added")
        self._status.pop(p.id, None)
        out: dict[str, Any] = {"ok": True, "added": adding, "text": " ".join(x for x in (said, out_note) if x)}
        if changed or not entry.get("unchanged", True):
            out["restarted"] = await self._restart(p.restarts if changed else ("voice",))
            if p.id == "immich":
                out["screens"] = await self.core.reload_screens()
        return web.json_response(out)

    def _save_immich(self, url: str, key: str, who: str) -> bool:
        doc = self.core.store.photos()
        old = doc["immich"]["url"]
        if url and url != old:
            self.core.store.save_photos({**doc, "immich": {"url": url}, "albums": []}, who)
            self.core._bind_photo_key(key, url if key else "", who, "integration immich: new server")
            return True
        if key:
            self.core._bind_photo_key(key, url or old, who, "integration immich")
            return True
        return False

    async def _restart(self, which: tuple[str, ...]) -> list[str]:
        """Restart the engines that read the changed keys at start. Returns the ones that were asked."""
        done = []
        if "voice" in which:
            status, _ = await self.core._control_json("POST", "/restart", {}, 5)
            if status < 400:
                done.append("voice")
        if "screens" in which:
            status, _ = await self.core._screens_call("POST", "/restart", {}, 5)
            if status < 400:
                done.append("screens")
        return done

    # ------------------------------------------------------------------ settings on the pages
    async def save_calendars(self, req: web.Request) -> web.Response:
        """PUT {calendars: [{name, say, owner, access}], cache_minutes?}: the calendars voice reads from this
        provider (the ones not listed aren't read)."""
        from .web import _json_object
        p = self._provider(req)
        if p.id not in ("fastmail", "ha_calendars"):
            raise web.HTTPNotFound(text="not a calendar")
        if p.id not in self._present():
            raise StoreError(f"{p.name} isn't set up")
        body = await _json_object(req)
        cals = body.get("calendars")
        if not isinstance(cals, list):
            raise web.HTTPBadRequest(text="calendars must be a list")
        for c in cals:
            if isinstance(c, dict) and c.get("access") and c["access"] not in LEVELS:
                raise StoreError(f"who may hear it must be one of {', '.join(LEVELS)}")
        entry = self.core.store.save_calendar(req["user"], calendars=cals, ha_names=p.id == "ha_calendars",
                                              cache_minutes=body.get("cache_minutes"),
                                              what=f"calendars read from {p.name}")
        out: dict[str, Any] = {"ok": True, "saved": entry}
        if not entry.get("unchanged"):
            out["restarted"] = await self._restart(("voice",))
        return web.json_response(out)

    async def list_calendars(self, req: web.Request) -> web.Response:
        """The calendars the provider offers (names only), to pick from."""
        p = self._provider(req)
        if p.id == "fastmail":
            from zoneinfo import ZoneInfo

            from ..voice.cal import CalendarError
            from ..voice.cal.caldav import CalDAVSource
            user, pw = self.core.secrets.get("FASTMAIL_CALDAV_USERNAME"), self.core.secrets.get("FASTMAIL_CALDAV_PASSWORD")
            url = self.core.store.calendar_settings()["caldav"].get("url") or FASTMAIL_CALDAV["url"]
            if not user or not pw:
                return web.json_response({"ok": False, "error": "the login isn't set"}, status=422)
            try:
                names = await CalDAVSource(url, user, pw, ZoneInfo("UTC")).names()
            except CalendarError as e:
                return web.json_response({"ok": False, "error": str(e)}, status=422)
            return web.json_response({"ok": True, "calendars": [{"name": n, "label": n} for n in names]})
        if p.id == "ha_calendars":
            status, res = await self.core._control_json("GET", "/ha/entities", None, 8)
            ents = res.get("entities") if status < 400 and isinstance(res.get("entities"), list) else None
            if ents is None:
                return web.json_response({"ok": False, "error": "Home Assistant isn't answering"}, status=422)
            cals = [{"name": e["entity_id"], "label": e.get("name") or e["entity_id"]} for e in ents
                    if isinstance(e, dict) and str(e.get("entity_id") or "").startswith("calendar.")]
            return web.json_response({"ok": True, "calendars": sorted(cals, key=lambda c: c["label"].lower())})
        raise web.HTTPNotFound(text="not a calendar")

    async def save_ha_features(self, req: web.Request) -> web.Response:
        from .web import _json_object
        body = await _json_object(req)
        entry = self.core.store.save_ha_features(body, req["user"])
        out: dict[str, Any] = {"ok": True, "saved": entry}
        if not entry.get("unchanged"):
            out["restarted"] = await self._restart(("voice",))
        return web.json_response(out)

    async def save_screens_token(self, req: web.Request) -> web.Response:
        """PUT {value}: the screens' own Home Assistant token (Home Assistant > Advanced)."""
        from .web import _json_object
        body = await _json_object(req)
        if (self._secrets().get("HA_SCREENS_TOKEN") or {}).get("from") == "environment":
            raise StoreError("the screens' token is set on the server (its environment), which wins over the page")
        value = str(body.get("value") or "").strip()
        if not value:
            raise StoreError("paste the token first")
        self.core.secrets.set("HA_SCREENS_TOKEN", value)
        log.info("secret HA_SCREENS_TOKEN set by %s", req["user"])
        return web.json_response({"ok": True, "restarted": await self._restart(("screens",))})

    # ------------------------------------------------------------------ remove
    async def remove(self, req: web.Request) -> web.Response:
        p = self._provider(req)
        who = req["user"]
        secrets = self._secrets()
        present = self._present(secrets)
        if p.id not in present:
            raise web.HTTPNotFound(text=f"{p.name} isn't set up")
        env = [k for k in [s.key for s in p.secrets] + list(p.extra_secrets)
               if (secrets.get(k) or {}).get("from") == "environment"]
        if env:
            raise StoreError(f"{p.name} is set on the server ({', '.join(env)} in its environment), so it can't be "
                             "removed here: take it out of the server's environment")
        gone = [p.id] + (["ha_calendars"] if p.id == "home_assistant" and "ha_calendars" in present else [])
        restart: set[str] = set()
        for pid in gone:
            q = PROVIDERS[pid]
            for k in [s.key for s in q.secrets] + list(q.extra_secrets):
                if (secrets.get(k) or {}).get("from") == "store":
                    self.core.secrets.set(k, "")
                    log.info("secret %s cleared by %s (integration %s removed)", k, who, pid)
            restart |= set(q.restarts)
            if pid == "fastmail":
                self.core.store.save_calendar(who, caldav=None, calendars=[], ha_names=False,
                                              what="calendar: Fastmail removed")
                restart.add("voice")
            if pid == "ha_calendars":
                self.core.store.save_calendar(who, home_assistant=False, calendars=[], ha_names=True,
                                              what="calendar: Home Assistant calendars removed")
                restart.add("voice")
            if pid == "immich":
                doc = self.core.store.photos()
                self.core.store.save_photos({**doc, "immich": {"url": ""}, "albums": []}, who)
            self._status.pop(pid, None)
        out: dict[str, Any] = {"ok": True, "removed": gone, "restarted": await self._restart(tuple(sorted(restart)))}
        if p.id == "immich":
            out["screens"] = await self.core.reload_screens()
        return web.json_response(out)

    # ------------------------------------------------------------------ car logins (D49)
    def _cars(self) -> dict[str, Any]:
        from ..voice.config import ConfigError, parse_cars
        _, doc = self.core.store._voice_yaml()
        try:
            return (parse_cars(doc.get("cars")) or {}).get("vehicles") or {}
        except ConfigError as e:
            raise StoreError(str(e)) from None

    def _car(self, req: web.Request) -> Any:
        car = self._cars().get(req.match_info["car"].strip().lower())
        if car is None:
            raise web.HTTPNotFound(text="no such car in voice.yaml (cars: vehicles:)")
        return car

    def _logins(self) -> Any:
        from ..voice.cars.login import Logins
        path = self.core.secrets.path
        return Logins(path, path.parent, write=self.core.secrets.set)

    def _car_pending(self) -> dict[str, tuple[float, dict[str, Any]]]:
        if not hasattr(self, "_pending"):
            self._pending: dict[str, tuple[float, dict[str, Any]]] = {}
            self._tries: dict[str, list[float]] = {}
        now = time.monotonic()
        for k in [k for k, (t, _) in self._pending.items() if now - t > CAR_PENDING_S]:
            del self._pending[k]
        return self._pending

    async def cars(self, req: web.Request) -> web.Response:
        from ..voice.cars.login import LoginError
        from ..voice.cars.providers import PROVIDERS as MAKES
        logins, pending, out = self._logins(), self._car_pending(), []
        for car in self._cars().values():
            row: dict[str, Any] = {"key": car.key, "say": car.say, "provider": car.provider,
                                   "label": MAKES[car.provider].label, "dry_run": car.dry_run,
                                   "signed_in": False, "code_needed": car.key in pending}
            try:
                login = logins.get(car.key)
            except LoginError:
                login, row["error"] = None, "Its saved login doesn't open (another key?): sign in again."
            if login:
                row.update(signed_in=True, since=login.get("signed_in"), vehicle=login.get("vehicle") or "",
                           vehicles=[{k: str(v.get(k) or "") for k in ("id", "name", "model")}
                                     for v in login.get("vehicles") or [] if isinstance(v, dict)])
            out.append(row)
        return web.json_response({"cars": out}, headers={"Cache-Control": "no-store"})

    def _car_signed_in(self, car: Any, login: dict[str, Any], who: str) -> web.Response:
        self._logins().put(car.key, login)
        log.info("cars: %s signed %s in to %s (%d vehicles)", who, car.key, car.provider, len(login.get("vehicles") or []))
        return web.json_response({"ok": True, "vehicle": login.get("vehicle") or "",
                                  "vehicles": [{k: str(v.get(k) or "") for k in ("id", "name", "model")}
                                               for v in login.get("vehicles") or []]})

    async def car_sign_in(self, req: web.Request) -> web.Response:
        from ..voice.cars.providers import PROVIDERS as MAKES
        from ..voice.cars.rivian import SignInError
        from .web import _json_object
        car = self._car(req)
        body = await _json_object(req)
        email, password = str(body.get("email") or "").strip(), str(body.get("password") or "")
        if not email or not password:
            raise web.HTTPBadRequest(text="the email and the password are both needed")
        pending = self._car_pending()
        now = time.monotonic()
        tries = [t for t in self._tries.get(car.key, []) if now - t < CAR_TRIES_S]
        if len(tries) >= CAR_TRIES:
            return web.json_response({"ok": False, "error": "Too many sign-ins for this car; wait a few minutes."},
                                     status=429)
        self._tries[car.key] = [*tries, now]
        pending.pop(car.key, None)
        try:
            got = await MAKES[car.provider].sign_in(email, password)
        except SignInError as e:
            log.info("cars: sign-in for %s by %s failed: %s", car.key, req["user"], e.kind)
            return web.json_response({"ok": False, "error": SIGN_IN_SAYS.get(e.kind, e.kind)}, status=422)
        if "pending" in got:
            pending[car.key] = (now, got["pending"])
            log.info("cars: sign-in for %s by %s waits for its code", car.key, req["user"])
            return web.json_response({"ok": True, "code_needed": True})
        return self._car_signed_in(car, got["login"], req["user"])

    async def car_code(self, req: web.Request) -> web.Response:
        from ..voice.cars.providers import PROVIDERS as MAKES
        from ..voice.cars.rivian import SignInError
        from .web import _json_object
        car = self._car(req)
        body = await _json_object(req)
        code = str(body.get("code") or "").strip()
        if not code:
            raise web.HTTPBadRequest(text="the code is needed")
        waiting = self._car_pending().pop(car.key, None)
        if waiting is None:
            return web.json_response({"ok": False, "error": "No sign-in is waiting for a code: sign in first."},
                                     status=409)
        try:
            login = await MAKES[car.provider].confirm(waiting[1], code)
        except SignInError as e:
            log.info("cars: code for %s by %s failed: %s", car.key, req["user"], e.kind)
            return web.json_response({"ok": False, "error": SIGN_IN_SAYS.get(e.kind, e.kind)}, status=422)
        return self._car_signed_in(car, login, req["user"])

    async def car_vehicle(self, req: web.Request) -> web.Response:
        from .web import _json_object
        car = self._car(req)
        body = await _json_object(req)
        want = str(body.get("vehicle") or "").strip()
        from ..voice.cars.login import LoginError
        logins = self._logins()
        try:
            login = logins.get(car.key)
        except LoginError:
            login = None
        if not login:
            raise web.HTTPNotFound(text=f"{car.say} isn't signed in")
        ids = [str(v.get("id")) for v in login.get("vehicles") or [] if isinstance(v, dict)]
        if want not in ids:
            raise web.HTTPBadRequest(text="that vehicle isn't on the signed-in account")
        logins.put(car.key, {**login, "vehicle": want})
        log.info("cars: %s chose a vehicle for %s", req["user"], car.key)
        return web.json_response({"ok": True, "vehicle": want})

    async def car_sign_out(self, req: web.Request) -> web.Response:
        car = self._car(req)
        self._car_pending().pop(car.key, None)
        self._logins().drop(car.key)
        log.info("cars: %s removed the login of %s", req["user"], car.key)
        return web.json_response({"ok": True})

    def routes(self, r: web.UrlDispatcher) -> None:
        r.add_get("/api/settings/cars", self.cars)
        r.add_post("/api/settings/cars/{car}/sign-in", self.car_sign_in)
        r.add_post("/api/settings/cars/{car}/code", self.car_code)
        r.add_put("/api/settings/cars/{car}/vehicle", self.car_vehicle)
        r.add_delete("/api/settings/cars/{car}/sign-in", self.car_sign_out)
        r.add_get("/api/settings/integrations", self.list)
        r.add_get("/api/settings/integrations/{id}", self.detail)
        r.add_post("/api/settings/integrations/{id}/test", self.test)
        r.add_put("/api/settings/integrations/{id}", self.save)
        r.add_delete("/api/settings/integrations/{id}", self.remove)
        r.add_get("/api/settings/integrations/{id}/calendars", self.list_calendars)
        r.add_put("/api/settings/integrations/{id}/calendars", self.save_calendars)
        r.add_put("/api/settings/integrations/home_assistant/features", self.save_ha_features)
        r.add_put("/api/settings/integrations/home_assistant/screens-token", self.save_screens_token)
