# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Human-friendly labels for LLM/realtime models and cached TTS voice/model catalogs (ElevenLabs, Fish Audio).

Fetches available voices from provider APIs when keys are configured (with a short timeout and in-memory TTL
cache), and degrades gracefully to built-in friendly labels + configured-voice fallbacks if a key is missing
or a provider times out. Never logs or returns API keys."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from typing import Any, Callable

import aiohttp

log = logging.getLogger("homespeak.core")

ELEVENLABS_API = "https://api.elevenlabs.io"
FISH_API = "https://api.fish.audio"

VENDOR_LABELS = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "google": "Google",
    "elevenlabs": "ElevenLabs",
    "meta-llama": "Meta",
    "mistralai": "Mistral",
    "deepseek": "DeepSeek",
    "x-ai": "xAI",
    "qwen": "Qwen",
}

_UPPER_TOKENS = {"gpt", "llm", "ai", "tts", "stt", "hd", "o1", "o3", "o4"}
_VERSION_RE = re.compile(r"^v\d+(?:\.\d+)*$", re.I)

TTS_VENDOR_LABELS = {
    "elevenlabs": "ElevenLabs",
    "fish": "Fish Audio",
}

TTS_MODELS: dict[str, list[dict[str, str]]] = {
    "elevenlabs": [
        {"id": "", "label": "Server default (Flash v2.5)"},
        {"id": "eleven_flash_v2_5", "label": "Flash v2.5 (fast, low latency)"},
        {"id": "eleven_v4_turbo", "label": "Eleven v4 Turbo (fast, more natural, audio tags)"},
        {"id": "eleven_v4", "label": "Eleven v4 (best quality, slower: for previews, not live replies)"},
        {"id": "eleven_multilingual_v2", "label": "Multilingual v2 (expressive)"},
        {"id": "eleven_v3", "label": "Eleven v3 (expressive, slower)"},
        {"id": "eleven_turbo_v2_5", "label": "Turbo v2.5 (deprecated by ElevenLabs)"},
    ],
    "fish": [
        {"id": "", "label": "Fish default (uses API credit)"},
        {"id": "s2.1-pro-free", "label": "S2.1 Pro Free (no credit needed)"},
        {"id": "s1", "label": "OpenAudio S1"},
        {"id": "speech-1.6", "label": "Speech 1.6"},
        {"id": "speech-1.5", "label": "Speech 1.5"},
        {"id": "drama-3", "label": "Drama 3 (expressive)"},
    ],
}

# Well-known built-in voices so the UI always shows human-readable names offline or without API keys.
KNOWN_VOICES: dict[str, list[dict[str, str]]] = {
    "elevenlabs": [
        {"id": "21m00Tcm4TlvDq8ikWAM", "name": "Rachel", "note": "warm, calm"},
        {"id": "EXAVITQu4vr4xnSDxMaL", "name": "Sarah", "note": "soft, friendly"},
        {"id": "pNInz6obpgDQGcFmaJgB", "name": "Adam", "note": "deep, steady"},
        {"id": "ErXwobaYiN019PkySvjV", "name": "Antoni", "note": "well-rounded"},
        {"id": "TxGEqnHWrfWFTfGW9XjX", "name": "Josh", "note": "warm, natural"},
        {"id": "JBFqnCBsd6RMkjVDRZzb", "name": "George", "note": "British, warm"},
        {"id": "onwK4e9ZLuTAKqWW03F9", "name": "Daniel", "note": "British, clear"},
        {"id": "Xb7hH8MSUJpSbSDYk0k2", "name": "Alice", "note": "British, confident"},
        {"id": "nPczCjzI2devNBz1zQrb", "name": "Brian", "note": "deep, resonant"},
        {"id": "cgSgspJ2msm6clMCkdW9", "name": "Jessica", "note": "expressive"},
        {"id": "iP95p4xoKVk53GoZ742B", "name": "Chris", "note": "casual"},
    ],
    "fish": [
        {"id": "6dd07916890445e59c5f019ad0fc7879", "name": "Rocky (Eridian)", "note": "Project Hail Mary voice"},
    ],
}

LINE_EVENTS: list[dict[str, str]] = [
    {
        "key": "alert",
        "label": "Timer / Alarm alert",
        "placeholder": "Optional — default: ringing sound + announcement ({text})",
    },
    {
        "key": "reminder",
        "label": "Reminder",
        "placeholder": "Optional — default: chime + reminder ({text})",
    },
]


def friendly_model_name(model_id: str | None, brain_name: str = "") -> str:
    """Turn an OpenRouter model id like 'anthropic/claude-haiku-5.5' into 'Claude Haiku 5.5 (Anthropic)'."""
    raw = (model_id or "").strip()
    if not raw:
        return brain_name.replace("-", " ").replace("_", " ").strip().title() if brain_name else "Server default"
    vendor, sep, rest = raw.partition("/")
    if not sep:
        vendor, rest = "", raw
    tokens = [t for t in re.split(r"[-_]+", rest) if t]
    pretty: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low in _UPPER_TOKENS:
            pretty.append(low.upper())
        elif _VERSION_RE.match(tok):
            pretty.append(low)
        elif re.match(r"^\d", tok):
            pretty.append(tok)
        else:
            pretty.append(tok.capitalize())
    name = " ".join(pretty) or rest
    if vendor:
        vlabel = VENDOR_LABELS.get(vendor.lower()) or vendor.replace("-", " ").title()
        return f"{name} ({vlabel})"
    return name


def _format_voice(entry: dict[str, Any]) -> dict[str, Any]:
    vid = str(entry.get("id") or "").strip()
    name = str(entry.get("name") or "").strip() or _short_voice_label(vid)
    note = str(entry.get("note") or "").strip()
    label = f"{name} — {note}" if note else name
    out: dict[str, Any] = {"id": vid, "name": name, "label": label, **({"note": note} if note else {})}
    for k in ("about", "settings"):           # ElevenLabs: its description, its saved delivery settings (D95)
        if entry.get(k):
            out[k] = entry[k]
    return out


def _short_voice_label(vid: str, hint: str = "") -> str:
    if hint:
        return f"{hint.replace('_', ' ').replace('-', ' ').title()} voice"
    if len(vid) > 12:
        return f"Saved voice ({vid[:6]}…{vid[-4:]})"
    return vid or "Saved voice"


def _merge_voices(vendor: str, live: list[dict[str, str]] | None,
                  configured: dict[str, str] | None = None) -> list[dict[str, str]]:
    """Combine live API voices, built-in known voices, and any voice IDs saved in config into a deduplicated list."""
    known_by_id = {v["id"]: v for v in KNOWN_VOICES.get(vendor, [])}
    out: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(item: dict[str, str]) -> None:
        vid = str(item.get("id") or "").strip()
        if not vid or vid in seen:
            return
        seen.add(vid)
        out.append(_format_voice(item))

    # First include any voices already configured on agents so saved choices are always easy to find
    for vid, hint in (configured or {}).items():
        if not vid or vid in seen:
            continue
        live_hit = next((v for v in (live or []) if v.get("id") == vid), None)
        known_hit = known_by_id.get(vid)
        if live_hit:
            # Prefer a clear known label when Fish/provider title is blank
            if not live_hit.get("name") and known_hit:
                add(known_hit)
            else:
                add(live_hit)
        elif known_hit:
            add(known_hit)
        else:
            add({"id": vid, "name": _short_voice_label(vid, hint), "note": "configured"})

    for v in (live or []):
        add(v)
    for v in KNOWN_VOICES.get(vendor, []):
        add(v)
    return out


def _tell_apart(voices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Voices with the same name (a Voice Library voice saved under the name of a built-in one: two "River - Relaxed,
    Neutral, Informative" in the picker, Dec 19) get "(library)" after all but one: the built-in voice keeps its
    name (else the first), the rest are "(library)", "(library 2)", ..."""
    by_name: dict[str, list[dict[str, Any]]] = {}
    for v in voices:
        by_name.setdefault(v["name"].casefold(), []).append(v)
    for same in by_name.values():
        if len(same) < 2:
            continue
        keep = next((v for v in same if v.get("category") == "premade"), same[0])
        for n, v in enumerate((v for v in same if v is not keep), start=1):
            v["name"] = f"{v['name']} (library{'' if n == 1 else f' {n}'})"
    for v in voices:
        v.pop("category", None)
    return voices


class TTSVoiceCatalog:
    """In-memory cached catalog of friendly TTS voices & models for ElevenLabs and Fish Audio."""

    def __init__(self, secrets: Any = None, *, elevenlabs_url: str = ELEVENLABS_API, fish_url: str = FISH_API,
                 timeout_s: float = 3.5, ttl_s: float = 600.0, error_ttl_s: float = 60.0,
                 now: Callable[[], float] = time.monotonic):
        self.secrets = secrets
        self.elevenlabs_url = elevenlabs_url.rstrip("/")
        self.fish_url = fish_url.rstrip("/")
        self.timeout_s = timeout_s
        self.ttl_s = ttl_s
        self.error_ttl_s = error_ttl_s
        self.now = now
        # vendor -> {"voices": [...], "source": "api"|"fallback", "expires": float}
        self._cache: dict[str, dict[str, Any]] = {}

    def _key(self, vendor: str) -> str:
        names = (
            ("ELEVENLABS_API_KEY", "ELEVENLABS_AGENT_VOICE_TOKEN_TOKEN")
            if vendor == "elevenlabs"
            else ("FISH_AUDIO_API_KEY", "FISH_AUDIO_TOKEN")
        )
        for name in names:
            if self.secrets is not None:
                v = self.secrets.get(name)
                if v:
                    return v
            v = os.environ.get(name, "")
            if v:
                return v
        return ""

    def cached_options(self, configured: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
        """Instant (non-blocking) voice & model options from cache + built-in known voices."""
        vendors: dict[str, Any] = {}
        for vendor in ("elevenlabs", "fish"):
            entry = self._cache.get(vendor)
            live = entry["voices"] if entry else None
            source = entry["source"] if entry else "fallback"
            vendors[vendor] = {
                "label": TTS_VENDOR_LABELS[vendor],
                "source": source,
                "voices": _merge_voices(vendor, live, (configured or {}).get(vendor)),
                "models": list(TTS_MODELS[vendor]),
            }
        return {"vendors": vendors}

    async def options(self, configured: dict[str, dict[str, str]] | None = None,
                      refresh: bool = False) -> dict[str, Any]:
        """Fetch (or reuse cached) live voice lists from configured providers, always degrading gracefully."""
        configured = configured or {}
        await asyncio.gather(
            self._ensure("elevenlabs", configured.get("elevenlabs") or {}, refresh),
            self._ensure("fish", configured.get("fish") or {}, refresh),
        )
        return self.cached_options(configured)

    async def _ensure(self, vendor: str, configured: dict[str, str], refresh: bool) -> None:
        now = self.now()
        entry = self._cache.get(vendor)
        if not refresh and entry and now < entry["expires"]:
            return
        api_key = self._key(vendor)
        if not api_key:
            self._cache[vendor] = {"voices": None, "source": "fallback", "expires": now + self.error_ttl_s}
            return
        try:
            if vendor == "elevenlabs":
                voices = await self._fetch_elevenlabs(api_key)
            else:
                voices = await self._fetch_fish(api_key, list(configured))
            self._cache[vendor] = {"voices": voices, "source": "api", "expires": now + self.ttl_s}
        except Exception as e:  # noqa: BLE001 - never block or break the Agents tab
            log.info("tts voices (%s): falling back to built-in list (%s)", vendor, type(e).__name__)
            prev = entry["voices"] if (entry and entry.get("voices")) else None
            self._cache[vendor] = {
                "voices": prev,
                "source": "api" if prev else "fallback",
                "expires": now + self.error_ttl_s,
            }

    async def _fetch_elevenlabs(self, api_key: str) -> list[dict[str, str]]:
        timeout = aiohttp.ClientTimeout(total=self.timeout_s)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{self.elevenlabs_url}/v1/voices", headers={"xi-api-key": api_key}) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"elevenlabs voices HTTP {resp.status}")
                data = await resp.json(content_type=None)
        voices: list[dict[str, str]] = []
        for v in (data or {}).get("voices") or []:
            vid = str(v.get("voice_id") or "").strip()
            name = str(v.get("name") or "").strip()
            if not vid or not name:
                continue
            labels = v.get("labels") or {}
            notes = [str(labels[k]).strip() for k in ("accent", "description", "use_case") if labels.get(k)]
            note = ", ".join(notes[:2]) or str(v.get("category") or "").strip()
            about = " ".join(str(v.get("description") or "").split())[:300]
            saved = v.get("settings") if isinstance(v.get("settings"), dict) else {}
            settings = {k: saved[k] for k in ("stability", "similarity_boost", "style")
                        if isinstance(saved.get(k), (int, float))}
            voices.append({"id": vid, "name": name, "note": note, "category": str(v.get("category") or ""),
                           **({"about": about} if about else {}), **({"settings": settings} if settings else {})})
        return _tell_apart(voices)

    async def _fetch_fish(self, api_key: str, configured_ids: list[str]) -> list[dict[str, str]]:
        timeout = aiohttp.ClientTimeout(total=self.timeout_s)
        headers = {"Authorization": f"Bearer {api_key}"}
        voices: list[dict[str, str]] = []
        seen: set[str] = set()
        got_any = False

        def add_model(m: Any) -> None:
            if not isinstance(m, dict):
                return
            vid = str(m.get("_id") or m.get("id") or "").strip()
            title = str(m.get("title") or m.get("name") or "").strip()
            if not vid or vid in seen:
                return
            seen.add(vid)
            langs = m.get("languages") or []
            note = ", ".join(str(x) for x in langs[:2]) if isinstance(langs, list) else ""
            voices.append({"id": vid, "name": title, "note": note})

        async with aiohttp.ClientSession(timeout=timeout) as session:
            # Fetch the account's own/bookmarked models first, then popular English models
            for params in ({"page_size": "50", "self": "true"},
                           {"page_size": "25", "sort_by": "task_count", "language": "en"}):
                try:
                    async with session.get(f"{self.fish_url}/model", params=params, headers=headers) as resp:
                        if resp.status == 200:
                            got_any = True
                            data = await resp.json(content_type=None)
                            for item in (data or {}).get("items") or []:
                                add_model(item)
                except Exception:  # noqa: BLE001
                    pass
            # Resolve titles for any saved Fish voice IDs not in the listing above
            for vid in configured_ids:
                if not vid or vid in seen or not re.fullmatch(r"[A-Za-z0-9_-]{4,80}", vid):
                    continue
                try:
                    async with session.get(f"{self.fish_url}/model/{vid}", headers=headers) as resp:
                        if resp.status == 200:
                            got_any = True
                            add_model(await resp.json(content_type=None))
                except Exception:  # noqa: BLE001
                    pass
        if not got_any:
            raise RuntimeError("fish audio voice listing failed")
        return voices
