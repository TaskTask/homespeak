# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Home Assistant-style templates in a screen's data pages (`{{ states('sensor.x') | float(0) | round(1) }}`).

Data-page text fields (a tile's `value`, `sub` and `unit`, a status row's `state`, `detail` and `warning`, a
section's `summary`, an alert's `when`, `title` and `sub`, footer lines) may be templates, as on the lab wall screen.
They are rendered here, in a sandboxed Jinja environment (jinja2's `ImmutableSandboxedEnvironment`: no attribute
starting with `_`, no changes to lists or dicts), from the states the screen engine already keeps. Nothing is sent
to Home Assistant to render (its `render_template` needs an admin token).

What a template can use, as in Home Assistant: `states('x')`, `states.<domain>` (iterate it, or
`states.<domain>.<object_id>`) with `entity_id`, `state`, `attributes`, `name`, `domain`, `object_id`,
`last_changed`; `is_state`, `state_attr`, `is_state_attr`, `has_value`; `now()`, `utcnow()`, `as_datetime`,
`as_timestamp`; the `search`, `match` and `is_number` tests; the `regex_replace` filter; and Jinja's own filters
(`float(0)`, `int(0)`, `round(1)`, `selectattr`, `map`, `join`, ...). A template that fails renders as nothing and is
logged once.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

from jinja2 import TemplateError
from jinja2.sandbox import ImmutableSandboxedEnvironment

log = logging.getLogger(__name__)

StateFn = Callable[[str], dict[str, Any] | None]
DomainFn = Callable[[str], list[str]]

_ENTITY = r"[a-z_]+\.[a-z0-9_]+"
_REF_RE = re.compile(r"\b(?:states|is_state|state_attr|is_state_attr|has_value)\(\s*['\"](" + _ENTITY + r")['\"]")
_DOMAIN_RE = re.compile(r"\bstates\.([a-z_]+)\b(?:\.([a-z0-9_]+))?")
_TRUE = {"true", "1", "yes", "on"}


def is_template(text: Any) -> bool:
    return isinstance(text, str) and ("{{" in text or "{%" in text)


def refs(text: Any) -> tuple[set[str], set[str]]:
    """The entities a template names and the domains it reads whole (`states.switch`), found without running it,
    so the engine can ask Home Assistant to keep them."""
    if not is_template(text):
        return set(), set()
    entities = set(_REF_RE.findall(text))
    domains: set[str] = set()
    for domain, obj in _DOMAIN_RE.findall(text):
        if obj and obj not in _STATE_FIELDS:
            entities.add(f"{domain}.{obj}")
        else:
            domains.add(domain)
    return entities, domains


_STATE_FIELDS = {"entity_id", "state", "attributes", "name", "domain", "object_id", "last_changed"}


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        out = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return out if out.tzinfo else out.replace(tzinfo=timezone.utc)


class TemplateState:
    """One entity as a template sees it (Home Assistant's state object, read-only)."""

    def __init__(self, entity_id: str, raw: dict[str, Any]):
        self.entity_id = entity_id
        self.domain, _, self.object_id = entity_id.partition(".")
        self.state = str(raw.get("state") if raw.get("state") is not None else "unknown")
        self.attributes = dict(raw.get("attributes") or {})
        self.name = str(self.attributes.get("friendly_name") or self.object_id.replace("_", " "))
        self.last_changed = _parse_time(raw.get("last_changed"))

    def __str__(self) -> str:
        return f"<state {self.entity_id}={self.state}>"


class _Domain:
    def __init__(self, view: "View", domain: str):
        self._view, self._domain = view, domain

    def _states(self) -> list[TemplateState]:
        out = []
        for eid in sorted(self._view.domain(self._domain) if self._view.domain else []):
            st = self._view.get(eid)
            if st is not None:
                out.append(st)
        return out

    def __iter__(self) -> Iterator[TemplateState]:
        return iter(self._states())

    def __len__(self) -> int:
        return len(self._states())

    def __getattr__(self, obj: str) -> TemplateState | None:
        if obj.startswith("_"):
            raise AttributeError(obj)
        return self._view.get(f"{self._domain}.{obj}")


class _AllStates:
    """`states`: called with an entity id it is that entity's state text; `states.<domain>` is the domain."""

    def __init__(self, view: "View"):
        self._view = view

    def __call__(self, entity_id: str) -> str:
        st = self._view.get(str(entity_id))
        return st.state if st is not None else "unknown"

    def __getattr__(self, domain: str) -> _Domain:
        if domain.startswith("_"):
            raise AttributeError(domain)
        return _Domain(self._view, domain)


class View:
    """The states one render may read. Every entity a template reads is added to `seen`, so a change to it
    redraws the page."""

    def __init__(self, state: StateFn, domain: DomainFn | None, now: datetime, tz: Any, seen: set[str]):
        self.state, self.domain, self.now, self.tz, self.seen = state, domain, now, tz, seen

    def get(self, entity_id: str) -> TemplateState | None:
        self.seen.add(entity_id)
        raw = self.state(entity_id)
        return TemplateState(entity_id, raw) if raw is not None else None


def _search(value: Any, pattern: str, ignorecase: bool = False) -> bool:
    return re.search(pattern, str(value), re.IGNORECASE if ignorecase else 0) is not None


def _match(value: Any, pattern: str, ignorecase: bool = False) -> bool:
    return re.match(pattern, str(value), re.IGNORECASE if ignorecase else 0) is not None


def _is_number(value: Any) -> bool:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return False
    return f == f and f not in (float("inf"), float("-inf"))


def _regex_replace(value: Any, find: str = "", replace: str = "", ignorecase: bool = False) -> str:
    return re.sub(find, replace, str(value), flags=re.IGNORECASE if ignorecase else 0)


def _as_timestamp(value: Any, default: Any = None) -> Any:
    when = _parse_time(value)
    return when.timestamp() if when is not None else default


def _as_datetime(value: Any, default: Any = None) -> Any:
    when = _parse_time(value)
    return when if when is not None else default


_ENV = ImmutableSandboxedEnvironment(autoescape=False, trim_blocks=False)
_ENV.tests.update({"search": _search, "match": _match, "is_number": _is_number})
_ENV.filters.update({"regex_replace": _regex_replace, "as_datetime": _as_datetime,
                     "as_timestamp": _as_timestamp, "is_number": _is_number})
_COMPILED: dict[str, Any] = {}
_FAILED: set[str] = set()


def check(text: Any) -> str | None:
    """None when the template compiles; otherwise why not."""
    if not is_template(text):
        return None
    try:
        _ENV.from_string(text)
    except TemplateError as e:
        return str(e)
    return None


def render_text(text: Any, view: View) -> str:
    """A text field: rendered if it is a template, as it is otherwise; one line, trimmed."""
    if text is None:
        return ""
    if not is_template(text):
        return str(text).replace("\n", " ").strip()
    tpl = _COMPILED.get(text)
    try:
        if tpl is None:
            tpl = _COMPILED[text] = _ENV.from_string(text)
        out = tpl.render(**_globals(view))
    except Exception as e:  # noqa: BLE001 - one bad template must not stop the page
        if text not in _FAILED:
            _FAILED.add(text)
            log.warning("screen template failed (%s): %.80s", e, text)
        return ""
    return " ".join(out.split())


def truthy(text: Any, view: View) -> bool:
    return render_text(text, view).strip().lower() in _TRUE


def _globals(view: View) -> dict[str, Any]:
    states = _AllStates(view)
    local = view.now.astimezone(view.tz) if view.tz is not None else view.now

    def is_state(entity_id: str, value: Any) -> bool:
        st = view.get(str(entity_id))
        if st is None:
            return False
        return st.state in [str(v) for v in value] if isinstance(value, (list, tuple)) else st.state == str(value)

    def state_attr(entity_id: str, name: str) -> Any:
        st = view.get(str(entity_id))
        return None if st is None else st.attributes.get(name)

    def is_state_attr(entity_id: str, name: str, value: Any) -> bool:
        return state_attr(entity_id, name) == value

    def has_value(entity_id: str) -> bool:
        st = view.get(str(entity_id))
        return st is not None and st.state not in ("unknown", "unavailable")

    return {"states": states, "is_state": is_state, "state_attr": state_attr, "is_state_attr": is_state_attr,
            "has_value": has_value, "now": lambda: local, "utcnow": lambda: view.now.astimezone(timezone.utc),
            "as_datetime": _as_datetime, "as_timestamp": _as_timestamp, "float": _float, "int": _int}


def _float(value: Any, default: Any = 0.0) -> Any:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int(value: Any, default: Any = 0) -> Any:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default
