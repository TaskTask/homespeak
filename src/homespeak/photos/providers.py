# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The photo sources by name. A new source is one module and one line here."""
from __future__ import annotations

from typing import Any

from .base import PhotoError, PhotoSource


def make_source(doc: dict[str, Any], key: str) -> PhotoSource:
    if doc.get("source", "immich") == "immich":
        url = (doc.get("immich") or {}).get("url") or ""
        if not url:
            raise PhotoError("no Immich server is set")
        from .immich import ImmichSource
        return ImmichSource(url, key)
    raise PhotoError(f"unknown photo source {doc.get('source')!r}")
