# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The "Now:" line given to the brain with each request: time, place, what's playing, timers."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo


def describe_now(services, device: str, room: str, speaker: str | None = None, this_device: str = "") -> str:
    """`this_device`: what this device is in words when it isn't a nightstand ("the office Satellite1"), so the
    reply names it by its own name (Dec 25 2026: the Satellite1 called itself "this nightstand"); "" for a
    nightstand."""
    now = dt.datetime.fromtimestamp(services.now(), ZoneInfo(services.timezone))
    d = services.sounds.dev(device)
    if d.playing:
        s = services.catalog.sounds.get(d.sound)
        sound = f"{s.display if s else d.sound} playing at volume {d.volume}"
        if d.ends_at and d.ends_at > services.now():
            end = dt.datetime.fromtimestamp(d.ends_at, ZoneInfo(services.timezone))
            sound += f", sleep timer: fades out at {end.strftime('%-I:%M %p')}"
    else:
        sound = "none playing"
    timers = services.timers.list(device)
    ringing = [t.name for t in timers if t.ringing]
    n_alarms = sum(t.kind == "alarm" for t in timers)
    ring_s = f" Ringing now: {', '.join(ringing)}." if ringing else ""
    if any(t.ringing and t.kind == "timer" for t in timers):
        # Dec 28 2026: "add a minute" over the ring was heard as "Add a mint." and went on the shopping list
        ring_s += (" A short request now is about the ringing timer, however it was heard: \"add a mint\", \"add a "
                   "min\" or \"at a minute\" is add a minute (extend_timer), \"snooze\" or \"stop\" ends the ring. "
                   "Never put it on the shopping list unless they name the list.")
    store = getattr(services, "reminders", None)
    n_rem = len(store.list(device)) if store is not None else 0
    ring_s += f" Reminders: {n_rem}." if n_rem else ""
    home = getattr(services.ha, "home", None)
    home_s = f" Home: {home.describe()}." if home else ""
    # A house (security) alarm is not an alarm clock: name it, so "is the alarm on?" with no alarm clock set isn't
    # answered from the alarm-clock count above
    x = getattr(services, "exposure", None)
    panels = [e for e in (x.entities.values() if x else ()) if e.domain == "alarm_control_panel"]
    sec_s = f" Security alarm: {panels[0].names[0]} (the house alarm, not an alarm clock)." if panels else ""
    spk_s = f" Speaker: {speaker}." if speaker else ""
    # this device's own music, only on a device that can play it; no titles here (outside text)
    m = getattr(services, "media", None)
    music_s = ""
    if m is not None and m.has_media(device):
        md = m.dev(device)
        music_s = f" Music here: {md.state} at volume {md.volume}." if md.active else " Music here: none playing."
    where = (f"This device: {this_device}, in the {room}. It is not a nightstand: call it {this_device} or "
             f"'this speaker', never 'the nightstand'." if this_device else f"Nightstand: {room}.")
    return (f"[Now: {now.strftime('%A %B %-d %Y, %-I:%M %p')}.{home_s} {where} "
            f"Sleep sound: {sound}.{music_s} Timers: {len(timers) - n_alarms}. Alarms: {n_alarms}.{ring_s}{sec_s}{spk_s}]")
