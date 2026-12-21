# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The photos a screen with an SD card keeps on it (homespeak-hardware docs/plans/2026-12-18-sd-cache.md): its *set*,
about SET_SIZE frames made for its board by `Photos.next`, each sealed with the screen's key (`seal.py`). The sealed
items wait here in the data directory (0700, never under a web route) until the screen has them, so the screen can
fetch them in small chunks over hours; a restart keeps the set, so nothing is sent twice.

On disk, per screen: `key`, `index.json` (item ids, sizes and the source's photo ids: no dates, places or names) and
`<id>.nsc` (sealed, unreadable without the key). Dates and places for the overlay stay in memory; after a restart
they are asked of the source again when an item is shown (`Photos.describe`). A new album choice empties every set
(the screens then delete what they held), as it empties the frame cache."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import seal
from .base import Photo

log = logging.getLogger("homespeak.photos")

SET_SIZE = 300          # Ryan, 2026-12-18: about 300 photos per screen
TURNOVER = 30           # each night, this many of the longest-shown leave the set and as many new ones come in
TURNOVER_EVERY_S = 20 * 3600


@dataclass
class CardItem:
    id: bytes
    size: int
    photo_ids: tuple[str, ...]
    added: float = 0.0
    shown: float = 0.0                       # when it was last shown (0: never)
    photos: tuple[Photo, ...] | None = None  # in memory only; None after a restart until described again


@dataclass
class CardSet:
    """One screen's set."""
    folder: Path
    board: str
    note: str   # Photos.selection_note(): a hash of the source and the album choice; a new one empties the set
    key: bytes = b""
    items: dict[bytes, CardItem] = field(default_factory=dict)
    turned: float = 0.0   # when the set last turned over

    # ------------------------------------------------------------ disk
    def load(self) -> None:
        self.key = seal.screen_key(self.folder)
        try:
            doc = json.loads((self.folder / "index.json").read_text())
        except (OSError, ValueError):
            doc = {}
        if doc.get("board") != self.board or doc.get("selection") != self.note:
            self.clear()
            return
        self.turned = float(doc.get("turned") or 0.0)
        for it in doc.get("items") or []:
            try:
                item = CardItem(bytes.fromhex(it["id"]), int(it["size"]), tuple(it["photos"]),
                                float(it.get("added") or 0), float(it.get("shown") or 0))
            except (KeyError, TypeError, ValueError):
                continue
            path = self._path(item.id)
            if path.is_file() and path.stat().st_size == item.size:
                self.items[item.id] = item

    def save(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        os.chmod(self.folder, 0o700)
        doc = {"board": self.board, "selection": self.note, "turned": self.turned,
               "items": [{"id": i.id.hex(), "size": i.size, "photos": list(i.photo_ids), "added": i.added,
                          "shown": i.shown} for i in self.items.values()]}
        tmp = self.folder / ".index.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(doc, fh)
        os.replace(tmp, self.folder / "index.json")

    def clear(self) -> None:
        for p in self.folder.glob("*.nsc"):
            p.unlink(missing_ok=True)
        self.items.clear()
        self.turned = 0.0

    def _path(self, item_id: bytes) -> Path:
        return self.folder / f"{item_id.hex()}.nsc"

    # ------------------------------------------------------------ items
    def add(self, photos: tuple[Photo, ...], jpeg: bytes, now: float | None = None) -> CardItem:
        blob = seal.seal(self.key, jpeg)
        item = CardItem(seal.item_id(blob), len(blob), tuple(p.id for p in photos), now or time.time(), 0.0, photos)
        path = self._path(item.id)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(blob)
        self.items[item.id] = item
        return item

    def drop(self, item_id: bytes) -> None:
        self.items.pop(item_id, None)
        self._path(item_id).unlink(missing_ok=True)

    def blob(self, item_id: bytes) -> bytes | None:
        try:
            return self._path(item_id).read_bytes()
        except OSError:
            return None

    def plan(self) -> list[tuple[bytes, int]]:
        return [(i.id, i.size) for i in self.items.values()]

    def full(self) -> bool:
        return len(self.items) >= SET_SIZE

    def next_to_show(self, held: set[bytes]) -> CardItem | None:
        """The held item shown longest ago (never shown first, in the order they came)."""
        best = None
        for it in self.items.values():
            if it.id in held and (best is None or it.shown < best.shown):
                best = it
        return best

    def turnover_due(self, now: float) -> bool:
        return self.full() and now - self.turned >= TURNOVER_EVERY_S

    def turn_over(self, now: float) -> int:
        """Drops the TURNOVER items shown longest ago (the never-shown are kept: they have not had their turn)."""
        shown = sorted((i for i in self.items.values() if i.shown > 0), key=lambda i: i.shown)[:TURNOVER]
        for it in shown:
            self.drop(it.id)
        self.turned = now
        return len(shown)


_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


def _folder_name(name: str) -> str:
    """The screen's name, made safe for a path, plus a hash of it, so two names never share a folder (or a key)."""
    import hashlib
    return f"{_SAFE.sub('_', name)[:40]}-{hashlib.sha256(name.encode()).hexdigest()[:8]}"


class CardSets:
    """Every screen's set, under one folder of the data directory."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self._sets: dict[str, CardSet] = {}

    def for_screen(self, name: str, board: str, note: str) -> CardSet:
        s = self._sets.get(name)
        if s is None or s.board != board or s.note != note:
            s = CardSet(self.folder / _folder_name(name), board, note)
            s.load()
            self._sets[name] = s
        return s

    def get(self, name: str) -> CardSet | None:
        return self._sets.get(name)

    def forget(self, name: str) -> None:
        """The screen is gone (deleted): its set, key and all."""
        self._sets.pop(name, None)
        shutil.rmtree(self.folder / _folder_name(name), ignore_errors=True)

    def forget_others(self, keep: set[str]) -> None:
        """Every screen not in `keep` (deleted from the config): their sets and keys go."""
        if not self.folder.is_dir():
            return
        wanted = {_folder_name(n) for n in keep}
        for sub in self.folder.iterdir():
            if sub.is_dir() and sub.name not in wanted:
                shutil.rmtree(sub, ignore_errors=True)
        for name in [n for n in self._sets if n not in keep]:
            self._sets.pop(name, None)
