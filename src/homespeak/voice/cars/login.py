# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Each car's own login, sealed in the secrets store (D49): `CAR_LOGIN_<CAR>` in data/secrets.yaml, as AES-256-GCM
ciphertext, never in plain text, the config directory, a log or the model.

The key is `HOMESPEAK_SECRETS_KEY` from the environment (32 bytes, URL-safe base64), so it can be kept off the data
volume; otherwise `secrets.key` in the data directory (0600, made by core on the first car sign-in). With the key
file beside the store, sealing protects against the store alone getting out (a copy of secrets.yaml, a process's
environment), not against someone with the whole data directory; the environment key covers that too.

Core is the only writer (the sign-in on the web page). The voice engine reads the store file itself at each send,
so a new sign-in counts at once, without a restart; the supervisor doesn't put car logins in any environment.

A login is the maker's session tokens and the account's vehicles' ids and names (rivian.py): never a password.
The car's name is bound into the seal, so one car's login can't be pasted in as another's."""
from __future__ import annotations

import base64
import json
import os
import re
from pathlib import Path
from typing import Any, Callable

import yaml

PREFIX = "CAR_LOGIN_"
KEY_ENV = "HOMESPEAK_SECRETS_KEY"
KEY_FILE = "secrets.key"
MAGIC = "hsl1:"
NONCE = 12
KEY_BYTES = 32
NAME = re.compile(r"^CAR_LOGIN_[A-Z0-9_]{1,64}$")


class LoginError(Exception):
    """A sealed login that doesn't open (another key, damaged, or another car's). Never holds the value."""


def secret_name(car_key: str) -> str:
    return PREFIX + re.sub(r"[^A-Z0-9]", "_", car_key.strip().upper())


def is_login_name(name: str) -> bool:
    return bool(NAME.match(name))


def env_key(env: dict[str, str] | None = None) -> bytes | None:
    raw = (os.environ if env is None else env).get(KEY_ENV, "").strip()
    if not raw:
        return None
    try:
        key = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    except ValueError:
        raise LoginError(f"{KEY_ENV} isn't base64") from None
    if len(key) != KEY_BYTES:
        raise LoginError(f"{KEY_ENV} must be {KEY_BYTES} bytes")
    return key


def load_key(folder: Path, create: bool = False, env: dict[str, str] | None = None) -> bytes | None:
    """The sealing key: the environment's, else `folder/secrets.key` (made, 0600, when `create`). None when there
    is none yet (nothing has been sealed)."""
    key = env_key(env)
    if key is not None:
        return key
    path = Path(folder) / KEY_FILE
    try:
        key = path.read_bytes()
        if len(key) == KEY_BYTES:
            return key
        raise LoginError(f"{path.name} isn't a {KEY_BYTES}-byte key")
    except FileNotFoundError:
        pass
    if not create:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    key = os.urandom(KEY_BYTES)
    tmp = path.parent / ".secrets.key.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(key)
    os.replace(tmp, path)
    return key


def seal(key: bytes, name: str, login: dict[str, Any]) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(NONCE)
    ct = AESGCM(key).encrypt(nonce, json.dumps(login, sort_keys=True).encode(), (MAGIC + name).encode())
    return MAGIC + base64.urlsafe_b64encode(nonce + ct).decode()


def unseal(key: bytes, name: str, text: str) -> dict[str, Any]:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not text.startswith(MAGIC):
        raise LoginError(f"{name} isn't sealed")
    try:
        blob = base64.urlsafe_b64decode(text[len(MAGIC):])
        out = json.loads(AESGCM(key).decrypt(blob[:NONCE], blob[NONCE:], (MAGIC + name).encode()))
    except (InvalidTag, ValueError):
        raise LoginError(f"{name} doesn't open with this key") from None
    if not isinstance(out, dict):
        raise LoginError(f"{name} isn't a login")
    return out


class Logins:
    """Car logins in the secrets store file. `get` for the voice engine; `put` and `drop` for core, through
    `write` (core's Secrets.set), so the store keeps one writer."""

    def __init__(self, store: Path, key_folder: Path, write: Callable[[str, str], None] | None = None,
                 env: dict[str, str] | None = None):
        self.store = Path(store)
        self.key_folder = Path(key_folder)
        self.write = write
        self.env = env

    def _raw(self, name: str) -> str:
        try:
            d = yaml.safe_load(self.store.read_text()) or {}
        except FileNotFoundError:
            return ""
        return str(d.get(name) or "") if isinstance(d, dict) else ""

    def get(self, car_key: str) -> dict[str, Any] | None:
        """The car's login, or None when it has none. Raises LoginError when one is there but doesn't open."""
        name = secret_name(car_key)
        raw = self._raw(name)
        if not raw:
            return None
        key = load_key(self.key_folder, env=self.env)
        if key is None:
            raise LoginError(f"{name} is set but there is no key to open it")
        return unseal(key, name, raw)

    def put(self, car_key: str, login: dict[str, Any]) -> None:
        if self.write is None:
            raise RuntimeError("only core writes car logins")
        name = secret_name(car_key)
        key = load_key(self.key_folder, create=True, env=self.env)
        assert key is not None
        self.write(name, seal(key, name, login))

    def drop(self, car_key: str) -> None:
        if self.write is None:
            raise RuntimeError("only core writes car logins")
        self.write(secret_name(car_key), "")
