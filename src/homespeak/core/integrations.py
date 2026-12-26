# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Settings > Integrations: the services Homespeak uses, by type (Model, Voice, Home Automation, Maps, Calendar,
Photos, Bug reports) and provider. Nothing new is stored to say an integration exists: it is set up when its key, or its entry in
voice.yaml or photos.yaml, is there. So the keys and settings from before Integrations show up as they are.

Rules (Ryan's answers to the mock-up's questions, Dec 2026):
- Voice and Calendar may have more than one provider at once; Model, Home Automation, Maps, Photos and Bug reports
  one each.
- No provider twice.
- Only Voice has a default: ElevenLabs, which does the listening (speech to text) for every device.
- Secrets are write-only; a value set in the server's environment wins and can't be replaced or removed here.
- Home Assistant calendars use the Home Assistant connection, so they need it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

TYPES: dict[str, dict[str, Any]] = {
    "model": {"label": "Model", "what": "The AI that understands and answers", "multiple": False},
    "voice": {"label": "Voice", "what": "Listening (speech to text) and the voices agents speak with", "multiple": True},
    "home": {"label": "Home Automation", "what": "Lights, thermostats, locks, rooms, weather and lists", "multiple": False},
    "maps": {"label": "Maps", "what": "Travel times, routes and places", "multiple": False},
    "calendar": {"label": "Calendar", "what": "\"What's on tomorrow?\" and the morning brief", "multiple": True},
    "photos": {"label": "Photos", "what": "The screensaver on screens set to Photos", "multiple": False},
    "bugs": {"label": "Bug reports", "what": "\"Report a bug\" by voice files a GitHub issue", "multiple": False},
}

FASTMAIL_CALDAV = {"url": "https://caldav.fastmail.com/dav/", "username_env": "FASTMAIL_CALDAV_USERNAME",
                   "password_env": "FASTMAIL_CALDAV_PASSWORD"}


@dataclass(frozen=True)
class Secret:
    key: str
    label: str
    login: bool = False          # a login name, not a password: still never shown back, but typed in plain text


@dataclass(frozen=True)
class Provider:
    id: str
    type: str
    name: str
    what: str
    secrets: tuple[Secret, ...] = ()
    needs: str = ""              # another provider it works through
    help: str = ""               # where to get the key
    steps: tuple[str, ...] = ()  # how to make the key, step by step, when one line isn't enough
    restarts: tuple[str, ...] = ("voice",)   # the processes that read its keys at start
    extra_secrets: tuple[str, ...] = field(default=())   # cleared with it, set elsewhere on its page


PROVIDERS: dict[str, Provider] = {p.id: p for p in (
    Provider("openrouter", "model", "OpenRouter", "Hundreds of models behind one key. Each agent picks its model.",
             (Secret("OPENROUTER_API_KEY", "API key"),),
             help="openrouter.ai, Keys. A credit limit on the key caps what Homespeak can spend."),
    Provider("elevenlabs", "voice", "ElevenLabs", "Listening for every device, and the default voice.",
             (Secret("ELEVENLABS_API_KEY", "API key"),),
             help="elevenlabs.io, Developers, API keys. It needs speech to text and text to speech."),
    Provider("fish", "voice", "Fish Audio", "More voices, for agents that pick a Fish voice.",
             (Secret("FISH_AUDIO_API_KEY", "API key"),), help="fish.audio, API keys."),
    Provider("home_assistant", "home", "Home Assistant", "Everything Home Assistant knows about the house.",
             (Secret("HA_TOKEN", "Long-lived access token"),),
             help="In Home Assistant: your profile, Security, Long-lived access tokens. Make it for a Home Assistant "
                  "user just for voice.",
             restarts=("voice", "screens"), extra_secrets=("HA_URL", "HA_SCREENS_TOKEN")),
    Provider("tomtom", "maps", "TomTom", "Routing, search and map tiles.", (Secret("TOMTOM_API_KEY", "API key"),),
             help="developer.tomtom.com, Keys. It needs Routing, Search and Map Display."),
    Provider("fastmail", "calendar", "Fastmail", "Your Fastmail calendars, over CalDAV with an app password.",
             (Secret("FASTMAIL_CALDAV_USERNAME", "Login (your Fastmail address)", login=True),
              Secret("FASTMAIL_CALDAV_PASSWORD", "App password")),
             help="In Fastmail: Settings, Privacy & Security, App passwords. Give it Calendars (CalDAV) only."),
    Provider("ha_calendars", "calendar", "Home Assistant calendars",
             "Calendars Home Assistant already has (Google, local, holidays…).", needs="home_assistant",
             help="It uses the Home Assistant connection. Nothing to paste."),
    Provider("immich", "photos", "Immich", "Albums from your Immich server, read-only.",
             (Secret("IMMICH_API_KEY", "API key"),),
             help="In Immich: Account settings, API keys, with only album.read, person.read, asset.read and "
                  "asset.view.", restarts=(), extra_secrets=("IMMICH_KEY_URL",)),
    # the voice engine reads GITHUB_ISSUES_TOKEN from the store at each report (secretstore.LIVE): no restart
    Provider("github", "bugs", "GitHub", "\"Report a bug\" by voice files an issue on TaskTask/homespeak.",
             (Secret("GITHUB_ISSUES_TOKEN", "Fine-grained token"),),
             help="A fine-grained personal access token for TaskTask/homespeak only, with Issues read and write and "
                  "nothing else. Test checks it can create issues there without creating one.",
             steps=("On github.com: your picture, Settings, Developer settings, Personal access tokens, "
                    "Fine-grained tokens, Generate new token.",
                    "Name it \"Homespeak bug reports\" and pick an expiration (a year at most; Homespeak shows when "
                    "it runs out).",
                    "Resource owner: TaskTask. Repository access: Only select repositories, then TaskTask/homespeak.",
                    "Permissions, Repository permissions: Issues, Read and write. Leave everything else at No access "
                    "(Metadata, Read-only, is added on its own).",
                    "Generate token, copy it (it starts with github_pat_) and paste it here. GitHub shows it once.",
                    "If TaskTask needs to approve tokens, an owner approves it before it works."),
             restarts=()),
)}

DEFAULT_VOICE = "elevenlabs"


def _set(secrets: dict[str, dict[str, str]], key: str) -> bool:
    return (secrets.get(key) or {}).get("from", "missing") != "missing"


def added(pid: str, secrets: dict[str, dict[str, str]], calendar: dict[str, Any], photos: dict[str, Any],
          ha_url: str = "") -> bool:
    """Is provider `pid` set up? From its keys, or its entry in voice.yaml / photos.yaml."""
    p = PROVIDERS[pid]
    if any(_set(secrets, s.key) for s in p.secrets):
        return True
    if pid == "fastmail":
        return bool((calendar.get("caldav") or {}).get("url"))
    if pid == "ha_calendars":
        return bool(calendar.get("home_assistant"))
    if pid == "immich":
        return bool((photos.get("immich") or {}).get("url"))
    if pid == "home_assistant":
        return bool(ha_url)
    return False


def secret_state(p: Provider, secrets: dict[str, dict[str, str]]) -> list[dict[str, str]]:
    """Each key's label and where it is set (environment, store, missing): never its value."""
    return [{"key": s.key, "label": s.label, "login": s.login, "from": (secrets.get(s.key) or {}).get("from", "missing")}
            for s in p.secrets]


def from_server(p: Provider, secrets: dict[str, dict[str, str]]) -> list[str]:
    """The keys set in the server's environment: they win, and the integration can't be removed here."""
    return [s.key for s in p.secrets if (secrets.get(s.key) or {}).get("from") == "environment"]


def missing(p: Provider, secrets: dict[str, dict[str, str]]) -> list[str]:
    return [s.label for s in p.secrets if not _set(secrets, s.key)]


def can_add(pid: str, present: set[str]) -> tuple[bool, str]:
    """Whether provider `pid` may be added now, given the providers set up, and why not."""
    p = PROVIDERS[pid]
    if pid in present:
        return False, "Added"
    if p.needs and p.needs not in present:
        return False, f"Needs {PROVIDERS[p.needs].name}"
    if not TYPES[p.type]["multiple"] and any(PROVIDERS[q].type == p.type for q in present):
        return False, f"Only one {TYPES[p.type]['label']} at a time: remove the other first"
    return True, ""
