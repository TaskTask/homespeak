# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""API keys from the environment: the *_API_KEY names, or the other names a secrets tool may give them."""
from __future__ import annotations

import os

NAMES = {
    "openrouter": ["OPENROUTER_API_KEY", "OPENROUTER_KEY"],
    "elevenlabs": ["ELEVENLABS_API_KEY", "ELEVENLABS_AGENT_VOICE_TOKEN_TOKEN"],
    "anthropic": ["ANTHROPIC_API_KEY"],
    "fish": ["FISH_AUDIO_API_KEY", "FISH_AUDIO_TOKEN"],
}


def key(vendor: str) -> str:
    for n in NAMES[vendor]:
        v = os.environ.get(n)
        if v:
            return v
    return ""
