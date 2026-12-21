# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The encoded frames on disk, in the data directory's photos-cache (0700, never under a web route), so the next
photo is ready before it is due and a reconnect costs no call to the source. Only the frames a screen gets: no
originals, no previews, no EXIF (dates and places stay in memory). At most MAX_BYTES and MAX_AGE_S, oldest first."""
from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

MAX_BYTES = 200 * 1024 * 1024
MAX_AGE_S = 7 * 24 * 3600


class FrameCache:
    def __init__(self, folder: Path, max_bytes: int = MAX_BYTES, max_age_s: int = MAX_AGE_S):
        self.folder = Path(folder)
        self.max_bytes = max_bytes
        self.max_age_s = max_age_s

    @staticmethod
    def key(source: str, photo_id: str, board: str, band: bool = True, max_bytes: int = 0) -> str:
        """`max_bytes`: the budget it was made for, so a frame from an older, smaller budget (the blurry 20 KB ones,
        2026-12-20) is made again rather than shown for its 7 days."""
        return hashlib.sha256(f"{source}\0{photo_id}\0{board}\0{int(band)}\0{max_bytes}".encode()).hexdigest()[:40]

    def _ensure(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        os.chmod(self.folder, 0o700)

    def get(self, key: str) -> bytes | None:
        path = self.folder / f"{key}.jpg"
        try:
            if time.time() - path.stat().st_mtime > self.max_age_s:
                path.unlink(missing_ok=True)
                return None
            return path.read_bytes()
        except OSError:
            return None

    def put(self, key: str, data: bytes) -> None:
        self._ensure()
        tmp = self.folder / f".{key}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, self.folder / f"{key}.jpg")
        self.prune()

    def prune(self) -> None:
        try:
            files = [(p, p.stat()) for p in self.folder.glob("*.jpg")]
        except OSError:
            return
        now = time.time()
        keep = []
        for p, st in files:
            if now - st.st_mtime > self.max_age_s:
                p.unlink(missing_ok=True)
            else:
                keep.append((p, st))
        keep.sort(key=lambda x: x[1].st_mtime)
        total = sum(st.st_size for _, st in keep)
        while keep and total > self.max_bytes:
            p, st = keep.pop(0)
            p.unlink(missing_ok=True)
            total -= st.st_size

    def clear(self) -> int:
        n = 0
        for p in self.folder.glob("*.jpg") if self.folder.is_dir() else []:
            p.unlink(missing_ok=True)
            n += 1
        return n

    def stats(self) -> dict[str, int]:
        files = list(self.folder.glob("*.jpg")) if self.folder.is_dir() else []
        return {"frames": len(files), "bytes": sum(p.stat().st_size for p in files)}
