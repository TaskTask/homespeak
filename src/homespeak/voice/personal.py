# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The person-present gate for personal mail and calendars (D44, D45, D58/D64): who may hear what.

Each calendar has an access level (`calendar: calendars:` in voice.yaml, D45):

- `owner`: only its owner, present: the clear voice match on a device, or the signed-in person in that browser's
  turns on the web page (D58, confirmed as D64). Another recognised person doesn't get it.
- `known`: any present person (a clear voice match, or a signed-in person on the page).
- `anyone`: anyone, unrecognised voices included (the default for a calendar without an owner: how they behaved
  before levels).
- `off`: never read or listed (dropped when the config is parsed).

Mail has no levels: always only its owner (`may_read_mail`). No mail tool is built yet; it reads this.

"Present" is `speakers.recognizer.speaker_of`, the one answer every "my ..." tool reads: a voice that is too short,
low or close is nobody, and so is a signed-in browser where the voice clearly matched someone else (D57/D63). This
is a convenience-grade gate (a recording or a similar voice can fool a voice match); it is never read by locks,
garage doors, alarms or safe mode.
"""
from __future__ import annotations

from typing import Any

LEVELS = ("owner", "known", "anyone", "off")


def may_hear(level: str, owner: str | None, person: str | None) -> bool:
    """May `person` (a person key, or None when nobody is recognised) hear a source at `level` owned by `owner`?"""
    if level == "anyone":
        return True
    if level == "known":
        return person is not None
    if level == "owner":
        return person is not None and owner is not None and person == owner
    return False


def may_read_mail(owner: str, person: str | None) -> bool:
    """A person's mail: only that person, present (D44). No levels."""
    return may_hear("owner", owner, person)


async def present(device: Any) -> str | None:
    """Who is present for the gate in this exchange (a person key) or None: speaker_of, waiting for recognition."""
    from .speakers.recognizer import speaker_of
    return await speaker_of(device)
