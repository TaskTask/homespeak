# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Calendars (#10), read straight from the calendar service over CalDAV (Fastmail), not through Home Assistant.
caldav.py talks to the server, ical.py reads the events it sends, reader.py caches them and has the evals' fake."""
from .ical import Event
from .reader import CalendarError, CalendarReader, FakeCalendarSource

__all__ = ["CalendarError", "CalendarReader", "Event", "FakeCalendarSource"]
