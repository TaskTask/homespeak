"""`photos.yaml` in the config directory: which source, where it is, and which albums the screensaver shows. Set
from the page's Photos settings. The key is never here: it is IMMICH_API_KEY in the secrets store (or the
environment). Album ids stay in the config directory on the server, never in a repo.

    source: immich
    immich:
      url: https://photos.example.lan
    albums: [<album id>, ...]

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
SOURCES = ("immich",)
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
    return {"source": source, "immich": {"url": url}, "albums": list(dict.fromkeys(albums))}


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


def read_key(data_dir: Path) -> str:
    """The key from the secrets store first (set from the page while the process runs), then the environment."""
    try:
        d = yaml.safe_load((Path(data_dir) / "secrets.yaml").read_text()) or {}
    except (FileNotFoundError, yaml.YAMLError, OSError):
        d = {}
    value = d.get(KEY_NAME) if isinstance(d, dict) else None
    return str(value) if value else os.environ.get(KEY_NAME, "")
