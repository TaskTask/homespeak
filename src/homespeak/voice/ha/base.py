# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""What the tools need from Home Assistant. The live client and the fake HA both provide it."""
from __future__ import annotations

from typing import Any, Protocol


class HAUnavailable(RuntimeError):
    pass


class HAServiceError(HAUnavailable):
    """Home Assistant answered a call with an error. code is HA's: service_not_found (the integration isn't
    installed or loaded), service_validation_error, home_assistant_error, ... An HAUnavailable, so code that only
    cares whether the call went through needn't change."""

    def __init__(self, message: str, code: str = "", key: str = ""):
        super().__init__(message)
        self.code = code
        self.key = key            # the integration's translation_key, when it gives one (rivian: location_rejected)


class HA(Protocol):
    @property
    def connected(self) -> bool: ...

    def state(self, entity_id: str) -> dict[str, Any] | None:
        """{state, attributes} or None."""

    async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None,
                           target: dict[str, Any] | None = None, return_response: bool = False) -> Any:
        """With return_response, the service's response ({entity_id: {...}}); otherwise None."""
