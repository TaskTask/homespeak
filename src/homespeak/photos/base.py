# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The one interface every photo source implements (`PhotoSource`), and what it returns."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


class PhotoError(RuntimeError):
    """A source could not answer (not configured, refused the key, unreachable). Its text never holds the key,
    the server's address, or anything about a photo. `refused` is set when the server turned the key down."""

    def __init__(self, text: str = "", refused: bool = False):
        super().__init__(text)
        self.refused = refused


@dataclass(frozen=True)
class Album:
    id: str
    name: str
    count: int


@dataclass(frozen=True)
class Person:
    id: str
    name: str


@dataclass(frozen=True)
class Photo:
    id: str                  # the source's own id, opaque
    taken: datetime | None   # when it was taken, in its own time zone when known
    place: str               # "Leavenworth, Washington", or "" when unknown
    width: int = 0
    height: int = 0


@dataclass(frozen=True)
class Selection:
    albums: tuple[str, ...] = ()      # any of these
    people: tuple[str, ...] = ()      # any of these people (not used by the first build)
    favorites_only: bool = False

    def empty(self) -> bool:
        return not self.albums and not self.people


class PhotoSource(Protocol):
    name: str

    async def albums(self) -> list[Album]: ...

    async def people(self) -> list[Person]: ...

    async def pick(self, selection: Selection, n: int) -> list[Photo]: ...

    # Optional: `seasonal(selection, today, days)`, the photos taken within `days` of today's date in earlier
    # years. A source without it gets no same-time-of-year weighting.

    async def image(self, photo: Photo) -> bytes: ...

    async def close(self) -> None: ...
