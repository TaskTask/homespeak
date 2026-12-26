# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Secrets: data/secrets.yaml (mode 600), written only by core, never served back. The environment wins, so the
Environment variables keep working; the store is for values set from the web page (write-only there).

The supervisor puts the store's values into each process's environment when it starts it (an environment value of
the same name still wins), so the voice engine reads its keys as it always has. Car logins (`CAR_LOGIN_<CAR>`,
sealed: voice/cars/login.py), MCP servers' tokens (`MCP_TOKEN_<SERVER>`, voice/mcp/) and the names in LIVE are the
exceptions: never put in an environment, read from the file at each use, so a new value counts without a restart."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import yaml

from ..voice.cars.login import is_login_name
from ..voice.mcp.settings import is_token_name as is_mcp_token

# The names the app knows; the page shows each as set (environment or store) or missing, never its value.
KNOWN = {
    "ADMIN_PASSWORD": "the web page's password (user admin), here and on the voice engine's page",
    "OIDC_CLIENT_SECRET": "OIDC client secret for SSO (optional for public clients)",
    "OPENROUTER_API_KEY": "every model call (OpenRouter)",
    "ELEVENLABS_API_KEY": "speech to text and the default voice (ElevenLabs)",
    "FISH_AUDIO_API_KEY": "Fish Audio voices (an agent with vendor fish)",
    "TOMTOM_API_KEY": "travel times and route maps (TomTom Routing, Search, map tiles)",
    "HA_URL": "Home Assistant's address (not a secret: the page shows it), set under Integrations, Home Assistant",
    "HA_TOKEN": "Home Assistant long-lived token of the voice user",
    "HA_SCREENS_TOKEN": "Home Assistant long-lived token for the screens (for now the voice user's token, D33)",
    "MQTT_HOST": "broker hostname (login home-mqtt-homespeak): HA_MQTT=on publishes the devices to Home Assistant, "
                 "SCREENS_MQTT=on drives protocol 1.0 screens; on its own it starts nothing",
    "MQTT_USERNAME": "MQTT username, home-mqtt-homespeak",
    "MQTT_PASSWORD": "MQTT password for home-mqtt-homespeak",
    "DEVICE_TOKENS": "name=sha256,... of each voice device's token (voice-server token NAME)",
    "API_TOKENS": "name=sha256[:screens+agents],... of each agent API token (homespeak api-token NAME)",
    "FASTMAIL_CALDAV_USERNAME": "calendar login (CalDAV)",
    "FASTMAIL_CALDAV_PASSWORD": "calendar app password (CalDAV)",
    "GITHUB_ISSUES_TOKEN": "bug reports by voice: a fine-grained GitHub token that may only create issues on the "
                           "bug_reports repository (TaskTask/homespeak); set it under Settings, Integrations, GitHub "
                           "(read at each report: no restart)",
    "IMMICH_API_KEY": "Immich API key for the photo screensaver (read-only: album.read, person.read, asset.read, "
                      "asset.view); set it with the server under Settings, Photos",
    "IMMICH_KEY_URL": "the Immich server IMMICH_API_KEY was entered for; the key is sent only there (set with it)",
}


# Settings kept here only so each process gets them in its environment like the keys; not secret, so the page may
# show them back.
PLAIN = {"HA_URL"}

# Keys the voice engine reads from the file at each use (voice/bugreport/report.py), never from its environment: the
# supervisor leaves them out of a process's environment, so a saved or removed value counts at once, with no restart.
# A value in the server's own environment still wins.
LIVE = {"GITHUB_ISSUES_TOKEN"}


class Secrets:
    def __init__(self, path: Path, env: dict[str, str] | None = None):
        self.path = Path(path)
        self.env = os.environ if env is None else env

    def _file(self) -> dict[str, str]:
        try:
            d = yaml.safe_load(self.path.read_text()) or {}
        except FileNotFoundError:
            return {}
        return {str(k): str(v) for k, v in d.items() if v not in (None, "")}

    def get(self, name: str) -> str:
        return self.env.get(name) or self._file().get(name, "")

    def status(self) -> dict[str, dict[str, str]]:
        f = self._file()
        out = {n: {"what": what, "from": "environment" if self.env.get(n) else "store" if f.get(n) else "missing"}
               for n, what in KNOWN.items()}
        for n in PLAIN:
            out[n]["value"] = self.get(n)
        return out

    def set(self, name: str, value: str) -> None:
        if name not in KNOWN and not is_login_name(name) and not is_mcp_token(name):
            raise KeyError(name)
        d = self._file()
        if value:
            d[name] = value
        else:
            d.pop(name, None)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".secrets.")
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(yaml.safe_dump(d))
        os.replace(tmp, self.path)

    def child_env(self) -> dict[str, str]:
        """The store's values for a process's environment, where the environment doesn't already set them."""
        return {k: v for k, v in self._file().items()
                if not self.env.get(k) and k not in LIVE and not is_login_name(k) and not is_mcp_token(k)}
