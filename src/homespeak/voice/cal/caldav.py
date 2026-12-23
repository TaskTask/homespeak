# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A read-only CalDAV client (RFC 4791) over aiohttp: find the account's calendars, then ask one for the events in a
time range with recurring events expanded by the server.

The user name and password come from the environment (voice.yaml names the variables). They are sent only as HTTP
Basic auth to the configured server: never logged, never put in an error message, never given to the model. Hrefs
can contain the account's address, so they aren't logged either; calendar display names are."""
from __future__ import annotations

import base64
import datetime as dt
import logging
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import urljoin

import aiohttp

from . import ical
from .ical import Event
from .reader import CalendarError

log = logging.getLogger(__name__)

D, C = "DAV:", "urn:ietf:params:xml:ns:caldav"
NS = f'xmlns:d="{D}" xmlns:c="{C}"'
TIMEOUT = aiohttp.ClientTimeout(total=15)


def _utc(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def query_body(start: dt.datetime, end: dt.datetime) -> str:
    s, e = _utc(start), _utc(end)
    return (f'<?xml version="1.0" encoding="utf-8"?><c:calendar-query {NS}><d:prop>'
            f'<c:calendar-data><c:expand start="{s}" end="{e}"/></c:calendar-data></d:prop>'
            f'<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
            f'<c:time-range start="{s}" end="{e}"/></c:comp-filter></c:comp-filter></c:filter></c:calendar-query>')


class CalDAVSource:
    """The calendars of one CalDAV account. `names()` and `events()` raise CalendarError on any failure."""

    def __init__(self, url: str, username: str, password: str, tz: dt.tzinfo,
                 session_factory: Any = aiohttp.ClientSession):
        self.url = url if url.endswith("/") else url + "/"
        self._authz = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()
        self.tz = tz
        self._session_factory = session_factory
        self._hrefs: dict[str, list[str]] = {}
        self._warned_rrule = False

    def __repr__(self) -> str:                     # no credentials in reprs or logs
        return f"CalDAVSource({self.url!r})"

    async def _dav(self, method: str, url: str, body: str, depth: str) -> ET.Element:
        headers = {"Depth": depth, "Content-Type": "application/xml; charset=utf-8", "Authorization": self._authz}
        try:
            async with self._session_factory(timeout=TIMEOUT) as s:
                async with s.request(method, url, data=body.encode(), headers=headers,
                                     allow_redirects=True) as r:
                    if r.status == 401:
                        raise CalendarError("the calendar server refused the login")
                    if r.status != 207:
                        raise CalendarError(f"the calendar server answered {r.status} to {method}")
                    text = await r.text()
        except CalendarError:
            raise
        except (aiohttp.ClientError, TimeoutError) as e:
            raise CalendarError(f"can't reach the calendar server ({type(e).__name__})") from None
        try:
            return ET.fromstring(text)
        except ET.ParseError:
            raise CalendarError("the calendar server sent something that isn't XML") from None

    async def _href(self, url: str, prop: str) -> str:
        root = await self._dav("PROPFIND", url, f'<?xml version="1.0"?><d:propfind {NS}><d:prop><{prop}/></d:prop>'
                               f'</d:propfind>', "0")
        tag = prop.replace("d:", f"{{{D}}}").replace("c:", f"{{{C}}}")
        for el in root.iter(tag):
            h = el.find(f"{{{D}}}href")
            if h is not None and h.text:
                return urljoin(url, h.text.strip())
        raise CalendarError(f"the calendar server didn't give {prop.split(':')[1]}")

    async def discover(self) -> dict[str, list[str]]:
        """Display name -> calendar URLs, for every calendar that holds events. Two calendars can share a display
        name (Fastmail: the default "Calendar" and another made later): voice.yaml names calendars by display name,
        so that name reads all of them, in the server's order."""
        principal = await self._href(self.url, "d:current-user-principal")
        home = await self._href(principal, "c:calendar-home-set")
        root = await self._dav("PROPFIND", home, f'<?xml version="1.0"?><d:propfind {NS}><d:prop><d:displayname/>'
                               f'<d:resourcetype/><c:supported-calendar-component-set/></d:prop></d:propfind>', "1")
        out: dict[str, list[str]] = {}
        for resp in root.iter(f"{{{D}}}response"):
            href = resp.findtext(f"{{{D}}}href")
            if not href or resp.find(f".//{{{D}}}resourcetype/{{{C}}}calendar") is None:
                continue
            comps = [c.get("name", "").upper() for c in resp.iter(f"{{{C}}}comp")]
            if comps and "VEVENT" not in comps:
                continue                              # a task list, not a calendar
            name = (resp.findtext(f".//{{{D}}}displayname") or "").strip() or href.rstrip("/").rsplit("/", 1)[-1]
            out.setdefault(name, []).append(urljoin(home, href.strip()))
        for name, urls in out.items():
            if len(urls) > 1 and len(self._hrefs.get(name, ())) != len(urls):
                log.info("calendar: %d calendars are called %r; voice reads them all under that name", len(urls), name)
        self._hrefs = out
        return out

    async def names(self) -> list[str]:
        return sorted(await self.discover())

    async def events(self, name: str, start: dt.datetime, end: dt.datetime) -> list[Event]:
        if name not in self._hrefs:
            await self.discover()
        if name not in self._hrefs:
            raise CalendarError(f"there's no calendar called {name!r} on the account")
        out: list[Event] = []
        for url in self._hrefs[name]:
            root = await self._dav("REPORT", url, query_body(start, end), "1")
            for data in root.iter(f"{{{C}}}calendar-data"):
                for ev in ical.events(data.text or "", self.tz):
                    if ev.recurring_unexpanded and not self._warned_rrule:
                        log.warning("calendar %r: the server sent a recurring event unexpanded; only its first "
                                    "time is used", name)
                        self._warned_rrule = True
                    out.append(ev)
        return out
