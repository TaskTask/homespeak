# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Immich (https://immich.app), read over the LAN with Homespeak's own read-only API key (album.read, person.read,
asset.read, asset.view). Only previews are fetched (`thumbnail?size=preview`, about 1440 px), never an original.
Nothing in Immich is changed."""
from __future__ import annotations

import asyncio
import random
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from .base import Album, Person, Photo, PhotoError, Selection

TIMEOUT_S = 20
SEASON_PER_YEAR = 100   # photos at most from each earlier year's window, per album
SEASON_YEARS = 60       # how far back the windows go at most
MAX_PREVIEW_BYTES = 8 * 1024 * 1024


def check_url(url: str) -> str:
    """The server's base URL, normalised: http or https, a host, no path beyond an optional trailing slash."""
    text = str(url or "").strip().rstrip("/")
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment:
        raise PhotoError("the Immich URL must look like https://photos.example.lan")
    if parts.path not in ("", "/api"):
        raise PhotoError("the Immich URL is the server's address, without a path")
    return text.removesuffix("/api")


def _taken(exif: dict[str, Any], asset: dict[str, Any]) -> datetime | None:
    """The day it was taken, as the camera's clock read where it was taken, or None when the photo says nothing (no
    EXIF date). Immich's `localDateTime` is that local clock (marked Z, but not UTC), and it is the one to read the
    day from: `dateTimeOriginal` is the same moment in UTC, a day out for an evening photo west of Greenwich. Without
    an EXIF date Immich fills `localDateTime` from the file (the upload, a copy), so it is not used then; nor is
    `fileCreatedAt`."""
    if not exif.get("dateTimeOriginal"):
        return None
    for value, local in ((asset.get("localDateTime"), True), (exif.get("dateTimeOriginal"), False)):
        if not value:
            continue
        try:
            when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            continue
        return when.replace(tzinfo=None) if local else when
    return None


def _any_date(asset: dict[str, Any]) -> datetime | None:
    """Any date Immich has for the photo (EXIF, its local clock, else the file's): only for how far back the
    same-time-of-year search goes, never for the caption."""
    exif = asset.get("exifInfo") if isinstance(asset.get("exifInfo"), dict) else {}
    for value in (exif.get("dateTimeOriginal"), asset.get("localDateTime"), asset.get("fileCreatedAt")):
        if value:
            try:
                return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            except ValueError:
                continue
    return None


def _place(exif: dict[str, Any]) -> str:
    city = str(exif.get("city") or "").strip()
    state = str(exif.get("state") or "").strip()
    country = str(exif.get("country") or "").strip()
    region = state if country in ("", "United States", "United States of America", "USA") else country
    return ", ".join(p for p in (city, region) if p)


def to_photo(asset: dict[str, Any]) -> Photo | None:
    if not isinstance(asset, dict) or not asset.get("id") or asset.get("type", "IMAGE") != "IMAGE":
        return None
    exif = asset.get("exifInfo") if isinstance(asset.get("exifInfo"), dict) else {}
    w = exif.get("exifImageWidth") or asset.get("width") or 0
    h = exif.get("exifImageHeight") or asset.get("height") or 0
    if exif.get("orientation") in ("5", "6", "7", "8", 5, 6, 7, 8):
        w, h = h, w
    return Photo(id=str(asset["id"]), taken=_taken(exif, asset), place=_place(exif),
                 width=int(w or 0), height=int(h or 0))


class ImmichSource:
    name = "immich"

    def __init__(self, url: str, key: str, session: aiohttp.ClientSession | None = None):
        if not key:
            raise PhotoError("no Immich API key is set")
        self.url = check_url(url)
        self._key = key
        self._session = session
        self._own = session is None

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_S))
            self._own = True
        return self._session

    async def close(self) -> None:
        if self._own and self._session is not None and not self._session.closed:
            await self._session.close()

    async def _call(self, method: str, path: str, body: Any = None, raw: bool = False) -> Any:
        headers = {"x-api-key": self._key, "Accept": "application/octet-stream" if raw else "application/json"}
        try:
            # no redirects: the key goes to this server and nowhere it points to
            async with self._http().request(method, self.url + path, json=body, headers=headers,
                                            allow_redirects=False) as r:
                if r.status in (401, 403):
                    raise PhotoError(f"Immich refused the key ({r.status}): it needs album.read, asset.read and "
                                     "asset.view", refused=True)
                if 300 <= r.status < 400:
                    raise PhotoError(f"Immich answered {r.status} (a redirect; give the server's final address)")
                if r.status >= 400:
                    raise PhotoError(f"Immich answered {r.status}")
                if raw:
                    data = bytearray()
                    async for chunk in r.content.iter_chunked(64 * 1024):
                        data += chunk
                        if len(data) > MAX_PREVIEW_BYTES:
                            raise PhotoError("the preview is too big")
                    return bytes(data)
                return await r.json(content_type=None)
        except PhotoError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            raise PhotoError(f"Immich is not reachable ({type(e).__name__})") from None

    async def albums(self) -> list[Album]:
        rows = await self._call("GET", "/api/albums")
        out = [Album(id=str(a["id"]), name=str(a.get("albumName") or ""), count=int(a.get("assetCount") or 0))
               for a in rows or [] if isinstance(a, dict) and a.get("id")]
        return sorted(out, key=lambda a: a.name.lower())

    async def people(self) -> list[Person]:
        body = await self._call("GET", "/api/people?withHidden=false")
        rows = body.get("people") if isinstance(body, dict) else body
        return [Person(id=str(p["id"]), name=str(p["name"])) for p in rows or []
                if isinstance(p, dict) and p.get("id") and p.get("name") and not p.get("isHidden")]

    async def _random(self, query: dict[str, Any], n: int) -> list[Photo]:
        body = {"type": "IMAGE", "visibility": "timeline", "withExif": True, "withDeleted": False,
                "size": max(1, min(250, n)), **query}
        rows = await self._call("POST", "/api/search/random", body)
        if isinstance(rows, dict):  # some versions wrap results
            rows = (rows.get("assets") or {}).get("items") if isinstance(rows.get("assets"), dict) else rows.get("items")
        return [p for p in (to_photo(a) for a in rows or []) if p is not None]

    async def _metadata_rows(self, query: dict[str, Any], n: int) -> list[Any]:
        body = {"type": "IMAGE", "visibility": "timeline", "withExif": True, "withDeleted": False,
                "size": max(1, min(1000, n)), **query}
        rows = await self._call("POST", "/api/search/metadata", body)
        items = ((rows or {}).get("assets") or {}).get("items") if isinstance(rows, dict) else rows
        return list(items or [])

    async def _metadata(self, query: dict[str, Any], n: int) -> list[Photo]:
        return [p for p in (to_photo(a) for a in await self._metadata_rows(query, n)) if p is not None]

    async def seasonal(self, selection: Selection, today: date, days: int) -> list[Photo]:
        """Photos taken within `days` of today's date in earlier years, from the selected albums. Immich's
        takenAfter/takenBefore go by the date the photo was taken (from its EXIF), not when it was uploaded.
        One query per album for its oldest photo, then one per earlier year back to it."""
        if days <= 0:
            return []
        out: dict[str, Photo] = {}
        for album in selection.albums:
            # How far back to look: any date Immich has for the oldest photo will do here (the caption's stricter
            # rule, _taken, would skip the whole album for one undated photo)
            oldest = await self._metadata_rows({"albumIds": [album], "order": "asc"}, 1)
            first = _any_date(oldest[0]) if oldest and isinstance(oldest[0], dict) else None
            if first is None:
                continue
            back = min(SEASON_YEARS, today.year - first.year + 1)
            for k in range(1, back + 1):
                after, before = season_window(today, days, k)
                for p in await self._metadata({"albumIds": [album], "takenAfter": after, "takenBefore": before},
                                              SEASON_PER_YEAR):
                    out.setdefault(p.id, p)
        return list(out.values())

    async def pick(self, selection: Selection, n: int) -> list[Photo]:
        """Random photos from any of the selected albums (or people). Immich's albumIds match photos in all of the
        listed albums, so this is one query per album, sized by each album's share of the photos, then merged."""
        extra: dict[str, Any] = {"isFavorite": True} if selection.favorites_only else {}
        groups: list[tuple[str, str, int]] = [("albumIds", a, 1) for a in selection.albums]
        groups += [("personIds", p, 1) for p in selection.people]
        if not groups:
            return []
        if len(selection.albums) > 1:
            counts = {a.id: a.count for a in await self.albums()}
            groups = [(k, v, counts.get(v, 0) if k == "albumIds" else 1) for k, v, _ in groups]
        total = sum(w for _, _, w in groups) or len(groups)
        out: dict[str, Photo] = {}
        for key, value, weight in groups:
            share = max(1, round(n * (weight or 1) / total))
            for p in await self._random({key: [value], **extra}, share):
                out.setdefault(p.id, p)
        photos = list(out.values())
        random.shuffle(photos)
        return photos[:n]

    async def describe(self, ids: list[str]) -> list[Photo]:
        """The photos behind these ids (date and place again, for a cached frame after a restart): one
        `GET /api/assets/{id}` each (`asset.read`). One that is gone comes back with no date or place."""
        out = []
        for i in ids:
            row = await self._call("GET", f"/api/assets/{i}")
            photo = to_photo(row) if isinstance(row, dict) else None
            out.append(photo if photo is not None else Photo(i, None, ""))
        return out

    async def image(self, photo: Photo) -> bytes:
        data = await self._call("GET", f"/api/assets/{photo.id}/thumbnail?size=preview", raw=True)
        if not isinstance(data, (bytes, bytearray)) or len(data) < 4:
            raise PhotoError("Immich sent no preview")
        return bytes(data)


def _years_back(d: date, k: int) -> date:
    try:
        return d.replace(year=d.year - k)
    except ValueError:  # 29 February
        return d.replace(year=d.year - k, day=28)


def season_window(today: date, days: int, k: int) -> tuple[str, str]:
    """The window `days` either side of today's date, `k` years ago, as Immich's takenAfter/takenBefore."""
    start = _years_back(today - timedelta(days=days), k)
    end = _years_back(today + timedelta(days=days + 1), k)
    return f"{start.isoformat()}T00:00:00.000Z", f"{end.isoformat()}T00:00:00.000Z"
