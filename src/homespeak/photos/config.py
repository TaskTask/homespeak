# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""`photos.yaml` in the config directory: which source, where it is, and which albums the screensaver shows. Set
from the page's Photos settings. The key is never here: it is IMMICH_API_KEY in the secrets store (or the
environment). Album ids stay in the config directory on the server, never in a repo.

    source: immich
    immich:
      url: https://photos.example.lan
    albums: [<album id>, ...]
    season_days: 21     # same time of year: photos taken within this many days of today's date in earlier years
                        # come first (3 in 4 when there are enough); 0 turns it off

The albums are for every screen whose screensaver is set to photos (one choice for the house)."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml

from .base import PhotoError, Selection

FILE = "photos.yaml"
KEY_NAME = "IMMICH_API_KEY"
URL_NAME = "IMMICH_KEY_URL"  # the server the key was entered for: the key is only ever sent there
SOURCES = ("immich",)
SEASON_DAYS = 21
SEASON_MAX = 120
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
HEADER = "# Homespeak photos (the screensaver). Set from the page's Photos settings; the key is not here.\n"


def validate(raw: Any) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise PhotoError("photos.yaml must be a mapping")
    source = str(raw.get("source") or "immich")
    if source not in SOURCES:
        raise PhotoError("source must be immich")
    imm = raw.get("immich") or {}
    if not isinstance(imm, dict):
        raise PhotoError("immich must be a mapping")
    url = str(imm.get("url") or "").strip()
    if url:
        from .immich import check_url
        url = check_url(url)
    albums = raw.get("albums") or []
    if not isinstance(albums, list) or not all(isinstance(a, str) and _ID.match(a) for a in albums):
        raise PhotoError("albums must be a list of album ids")
    if len(albums) > 20:
        raise PhotoError("at most 20 albums")
    season = raw.get("season_days", SEASON_DAYS)
    if isinstance(season, bool) or not isinstance(season, int) or not 0 <= season <= SEASON_MAX:
        raise PhotoError(f"season_days must be a whole number of days, 0 to {SEASON_MAX}")
    return {"source": source, "immich": {"url": url}, "albums": list(dict.fromkeys(albums)), "season_days": season}


def dump(doc: dict[str, Any]) -> str:
    return HEADER + yaml.safe_dump(validate(doc), sort_keys=False)


def load(root: Path) -> dict[str, Any]:
    path = Path(root) / FILE
    try:
        text = path.read_text()
    except FileNotFoundError:
        return validate({})
    try:
        return validate(yaml.safe_load(text))
    except yaml.YAMLError as e:
        raise PhotoError(f"{FILE}: {e}") from None


def selection(doc: dict[str, Any]) -> Selection:
    return Selection(albums=tuple(doc.get("albums") or ()))


def read_key(data_dir: Path, url: str) -> str:
    """The key for `url`, or "". The key is used only with the server it was entered for (IMMICH_KEY_URL, set
    with it), so a photos.yaml pointing somewhere else (an edit, an undo, a restore) never gets it. The secrets
    store comes first (set from the page while the process runs), then the environment, each key with its own
    server."""
    try:
        d = yaml.safe_load((Path(data_dir) / "secrets.yaml").read_text()) or {}
    except (FileNotFoundError, yaml.YAMLError, OSError):
        d = {}
    if not isinstance(d, dict):
        d = {}
    if d.get(KEY_NAME):
        key, bound = str(d[KEY_NAME]), str(d.get(URL_NAME) or "")
    else:
        key, bound = os.environ.get(KEY_NAME, ""), os.environ.get(URL_NAME, "")
    return key if key and url and same_server(bound, url) else ""


def same_server(a: str, b: str) -> bool:
    from .immich import check_url
    try:
        return bool(a) and check_url(a) == check_url(b)
    except PhotoError:
        return False
