"""The one interface every photo source implements (`PhotoSource`), and what it returns."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


class PhotoError(RuntimeError):
    """A source could not answer (not configured, refused the key, unreachable). Its text never holds the key,
    the server's address, or anything about a photo."""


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

    async def image(self, photo: Photo) -> bytes: ...

    async def close(self) -> None: ...
