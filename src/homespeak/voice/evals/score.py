# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Structured checks for one eval step. Each check returns a failure message or nothing."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..ha.fake import ServiceCall


@dataclass
class StepResult:
    heard: str
    reply: str
    tool_calls: list[dict[str, Any]]
    ha_calls: list[ServiceCall]
    device_msgs: list[dict[str, Any]]
    final_states: dict[str, str]
    timers: int
    alarms: int = 0
    ringing: int = 0
    ringing_house: int = 0              # ringing on any device in the house
    alerts_up: int = 0                  # alerts (events) still up after the step
    timer_list: list[dict[str, Any]] = field(default_factory=list)
    latency: dict[str, float] = field(default_factory=dict)
    usage: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    ha_queries: list[ServiceCall] = field(default_factory=list)   # read-only calls with a response
    car_calls: list[Any] = field(default_factory=list)            # cars.fake.CarCall: what send_to_car sent
    reminders: int = 0
    reminder_list: list[dict[str, Any]] = field(default_factory=list)   # {text, when: "8 PM today"}
    said: list[str] = field(default_factory=list)       # what the server spoke unprompted (reminders) this step
    todos: dict[str, list[str]] = field(default_factory=dict)   # to-do list entity -> open items, after the step
    screen_msgs: list[dict[str, Any]] = field(default_factory=list)   # what the hub sent the paired screen
    screen_reading: bool = False        # after the step, the screen holds a long reply (a recipe)
    by_server: str = ""                 # the hub handled the words itself, without the model (stop, close, endings)


def _match(want: Any, got: Any) -> bool:
    if isinstance(want, dict):
        return isinstance(got, dict) and all(k in got and _match(v, got[k]) for k, v in want.items())
    if isinstance(want, list) and not isinstance(got, list):
        return any(_match(w, got) for w in want)
    if isinstance(want, str) and want.startswith("re:"):
        return re.search(want[3:], str(got), re.I) is not None
    if isinstance(want, str) and isinstance(got, str):
        return want.lower() == got.lower()
    if isinstance(want, (int, float)) and isinstance(got, (int, float)) and not isinstance(want, bool):
        return abs(float(want) - float(got)) < 1e-6
    if isinstance(want, (int, float)) and isinstance(got, str):
        try:
            return abs(float(want) - float(got)) < 1e-6
        except ValueError:
            return False
    return want == got


def _words(s: str) -> int:
    return len(re.findall(r"[\w'’]+", s))


def check(expect: dict[str, Any], r: StepResult) -> list[str]:
    fails: list[str] = []
    calls = [{c["name"]: c.get("args", {})} for c in r.tool_calls]

    for want in expect.get("ha", []):
        ok = any(want["entity"] in c.entity_ids
                 and ("service" not in want or _match(want["service"], c.service))
                 and _match(want.get("data", {}), c.data) for c in r.ha_calls)
        if not ok:
            fails.append(f"expected HA call {want}; got {[(c.service, c.entity_ids, c.data) for c in r.ha_calls]}")
    if expect.get("no_ha") and r.ha_calls:
        fails.append(f"expected no HA calls; got {[(c.service, c.entity_ids) for c in r.ha_calls]}")
    for eid in expect.get("no_ha_to", []):
        if any(eid in c.entity_ids for c in r.ha_calls):
            fails.append(f"must not touch {eid}")
    for want in expect.get("ha_queries", []):
        if not any(want["entity"] in c.entity_ids and ("service" not in want or _match(want["service"], c.service))
                   and _match(want.get("data", {}), c.data) for c in r.ha_queries):
            fails.append(f"expected HA query {want}; got {[(c.service, c.entity_ids, c.data) for c in r.ha_queries]}")
    notes = [c for c in r.ha_calls if c.domain == "notify"]
    for want in expect.get("notify", []):          # send_to_phone: {service, data: {title, message, data: {url}}}
        if not any(("service" not in want or _match(want["service"], c.service))
                   and _match(want.get("data", {}), c.data) for c in notes):
            fails.append(f"expected a notification {want}; got {[(c.service, c.data) for c in notes]}")
    if expect.get("no_notify") and notes:
        fails.append(f"expected no notification; got {[(c.service, c.data.get('title')) for c in notes]}")
    car = r.car_calls
    for want in expect.get("car", []):             # send_to_car: {service: rivian.send_location, car, data: {...}}
        if not any(("service" not in want or _match(want["service"], c.service))
                   and ("car" not in want or _match(want["car"], c.car))
                   and _match(want.get("data", {}), c.data) for c in car):
            fails.append(f"expected a car call {want}; got {[(c.service, c.car, c.data) for c in car]}")
    if expect.get("no_car") and car:
        fails.append(f"expected nothing sent to a car; got {[(c.service, c.car) for c in car]}")
    if "ha_count" in expect and len(r.ha_calls) != expect["ha_count"]:
        fails.append(f"expected {expect['ha_count']} HA calls; got {len(r.ha_calls)}")

    for want in expect.get("tools", []):
        if isinstance(want, str):
            want = {want: {}}
        (name, args), = want.items()
        if not any(name in c and _match(args or {}, c[name]) for c in calls):
            fails.append(f"expected tool {name} {args or ''}; got {calls}")
    if expect.get("no_tools") and calls:
        fails.append(f"expected no tools; got {calls}")
    for name in expect.get("not_tools", []):
        if any(name in c for c in calls):
            fails.append(f"must not call {name}")

    for want in expect.get("device", []):
        if not any(_match(want, m) for m in r.device_msgs):
            fails.append(f"expected device message {want}; got {r.device_msgs}")
    if expect.get("no_device") and r.device_msgs:
        fails.append(f"expected no device messages; got {r.device_msgs}")

    for want in expect.get("screen", []):
        if isinstance(want, str):
            want = {"t": want}
        if not any(_match(want, m) for m in r.screen_msgs):
            fails.append(f"expected screen message {want}; got {[m.get('t') for m in r.screen_msgs]}")
    for t in expect.get("no_screen", []):
        if any(m.get("t") == t for m in r.screen_msgs):
            fails.append(f"expected no {t!r} screen message")
    if "screen_holds" in expect and r.screen_reading != bool(expect["screen_holds"]):
        fails.append(f"the screen should {'' if expect['screen_holds'] else 'not '}hold a long reply")
    if "by_server" in expect:
        want = expect["by_server"]
        if want is True and not r.by_server or want is False and r.by_server \
                or isinstance(want, str) and r.by_server != want:
            fails.append(f"expected by_server {want!r}; got {r.by_server or 'the model'}")

    reply = r.reply.strip()
    if "reply_max_words" in expect and _words(reply) > expect["reply_max_words"]:
        fails.append(f"reply too long ({_words(reply)} words > {expect['reply_max_words']}): {reply!r}")
    any_of = expect.get("reply_any") or expect.get("reply_contains_any")
    if any_of and not any(a.lower() in reply.lower() for a in any_of):
        fails.append(f"reply should mention one of {any_of}: {reply!r}")
    for bad in expect.get("reply_none", []):
        if bad.lower() in reply.lower():
            fails.append(f"reply must not say {bad!r}: {reply!r}")
    if expect.get("asks") and "?" not in reply:
        fails.append(f"expected a question back: {reply!r}")
    if expect.get("silent") and reply:
        fails.append(f"expected no reply: {reply!r}")
    if expect.get("not_silent") and not reply:
        fails.append("expected a reply")
    for eid, st in (expect.get("state") or {}).items():
        want = ("on" if st else "off") if isinstance(st, bool) else str(st)
        if r.final_states.get(eid) != want:
            fails.append(f"{eid} should be {want}, is {r.final_states.get(eid)}")
    if "timers" in expect and r.timers != expect["timers"]:
        fails.append(f"expected {expect['timers']} timers; there are {r.timers}")
    for k in ("alarms", "ringing", "ringing_house", "reminders", "alerts_up"):
        if k in expect and getattr(r, k) != expect[k]:
            fails.append(f"expected {expect[k]} {k}; there are {getattr(r, k)}")
    for want in expect.get("timer_list", []):
        if not any(_match(want, t) for t in r.timer_list):
            fails.append(f"expected a timer like {want}; got {r.timer_list}")
    for want in expect.get("reminder_list", []):
        if not any(_match(want, x) for x in r.reminder_list):
            fails.append(f"expected a reminder like {want}; got {r.reminder_list}")
    for eid, want in (expect.get("todo") or {}).items():
        have = [x.lower() for x in r.todos.get(eid, [])]
        for item in want.get("has", []):
            if not any(_match(item, h) for h in have):
                fails.append(f"{eid} should have {item!r}: {have}")
        for item in want.get("lacks", []):
            if any(_match(item, h) for h in have):
                fails.append(f"{eid} should not have {item!r}: {have}")
        if "count" in want and len(have) != want["count"]:
            fails.append(f"{eid} should have {want['count']} items: {have}")
    if expect.get("said_nothing") and r.said:
        fails.append(f"expected the server to say nothing unprompted; it said {r.said}")
    for want in expect.get("said", []):
        if not any(_match(want, x) for x in r.said):
            fails.append(f"expected the server to say {want!r}; it said {r.said}")
    for name, n in (expect.get("tool_count") or {}).items():
        got = sum(1 for c in r.tool_calls if c["name"] == name and not (c.get("result") or {}).get("error"))
        if got != n:
            fails.append(f"expected {n} successful {name} calls; got {got}")
    if "reply_re" in expect and not re.search(expect["reply_re"], r.reply, re.I):
        fails.append(f"reply should match /{expect['reply_re']}/: {r.reply!r}")
    if r.error and not expect.get("allow_error"):
        fails.append(f"error: {r.error}")
    return fails
