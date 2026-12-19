# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Voiceprints: per person, a few averaged speaker embeddings (one per place they enrolled: a nightstand, the web
page), kept in the voice engine's data directory (`speakers.json`, mode 600). Never audio, never in the config
directory or the repo. Deleting a person removes their prints from the file at once."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

MAX_PRINTS = 4                     # per person: one per enrollment place, the oldest dropped
KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


@dataclass
class Voiceprint:
    embedding: list[float]
    via: str                       # where it was enrolled: "voice:<device>" or "web:<user>"
    at: float                      # when (unix time)
    samples: int                   # how many phrases went into it
    seconds: float                 # how much speech
    model: str                     # the embedding model's id (model.MODEL_ID)

    def vector(self) -> np.ndarray:
        return np.asarray(self.embedding, dtype=np.float32)


@dataclass
class Person:
    key: str
    prints: list[Voiceprint] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {"person": self.key, "prints": [{"via": p.via, "at": p.at, "samples": p.samples,
                                                "seconds": round(p.seconds, 1)} for p in self.prints]}


class SpeakerStore:
    def __init__(self, path: str | Path | None):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._people: dict[str, Person] = {}
        self._mtime: tuple | None = None
        self.load()

    def load(self) -> None:
        self._people, self._mtime = {}, None
        if not self.path or not self.path.exists():
            return
        self._mtime = self._stamp()
        data = json.loads(self.path.read_text())
        for key, p in (data.get("people") or {}).items():
            self._people[key] = Person(key, [Voiceprint(**v) for v in p.get("prints") or []])

    @property
    def people(self) -> dict[str, Person]:
        """Read again when the file changed underneath (`homespeak speakers delete` while the server runs)."""
        if self.path:
            if self._stamp() != self._mtime:
                self.load()
        return self._people

    def _save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {"version": 1, "people": {k: {"prints": [asdict(v) for v in p.prints]} for k, p in self._people.items()}}
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, self.path)
        self._mtime = self._stamp()

    def _stamp(self) -> tuple | None:
        """The file's identity: a save replaces it (a new inode), so this changes even within a clock tick."""
        try:
            st = self.path.stat() if self.path else None
        except OSError:
            return None
        return (st.st_ino, st.st_mtime_ns, st.st_size) if st else None

    def enrolled(self, model: str | None = None) -> dict[str, list[np.ndarray]]:
        """Each person's print vectors (only those made by `model`, when given)."""
        out = {}
        for k, p in self.people.items():
            vs = [v.vector() for v in p.prints if model is None or v.model == model]
            if vs:
                out[k] = vs
        return out

    def add(self, key: str, print_: Voiceprint) -> None:
        """Keep a new print for `key`; one from the same place replaces the old one there."""
        if not KEY_RE.match(key):
            raise ValueError(f"{key!r}: a person is a short lower-case name (letters, digits, _ and -)")
        with self._lock:
            p = self.people.setdefault(key, Person(key))
            p.prints = [v for v in p.prints if v.via != print_.via][-(MAX_PRINTS - 1):] + [print_]
            self._save()

    def delete(self, key: str) -> bool:
        with self._lock:
            if self.people.pop(key, None) is None:
                return False
            self._save()
            return True

    def summary(self) -> list[dict[str, Any]]:
        return [p.summary() for p in sorted(self.people.values(), key=lambda p: p.key)]


def now() -> float:
    return time.time()
