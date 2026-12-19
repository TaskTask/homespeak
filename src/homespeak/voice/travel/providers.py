# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Which provider answers travel questions. One entry per provider: its module and the environment variables its
key can come from (the server's environment, or your shell's locally). Adding one is a module and a line here."""
from __future__ import annotations

import logging
import os
from typing import Any, Callable

from .base import Provider

log = logging.getLogger(__name__)


def _tomtom(key: str) -> Provider:
    from .tomtom import TomTom
    return TomTom(key)


# name -> (factory, key environment variables, first that is set wins)
PROVIDERS: dict[str, tuple[Callable[[str], Provider], list[str]]] = {
    "tomtom": (_tomtom, ["TOMTOM_API_KEY", "TOMTOM_HOMESPEAK_TOKEN"]),
}


def make_provider(travel: dict[str, Any], env: dict[str, str] | None = None) -> Provider | None:
    """The configured provider, or None (logged) when its key isn't set. `travel` is Features.travel."""
    env = os.environ if env is None else env
    name = travel.get("provider") or "tomtom"
    factory, names = PROVIDERS[name]
    if travel.get("key_env"):
        names = [travel["key_env"]]
    key = next((env[n] for n in names if env.get(n)), "")
    if not key:
        log.info("travel: no %s key (%s); travel questions will say travel times aren't set up", name,
                 " or ".join(names))
        return None
    log.info("travel: %s", name)
    return factory(key)
