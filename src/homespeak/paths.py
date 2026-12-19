# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Where Homespeak keeps things. Everything to restore is in the config and data directories (the add-on later maps
them onto addon_config and /data); the app directory holds what ships with the code (the base prompt, sounds)."""
from __future__ import annotations

import os
from pathlib import Path

# The repo root when run from a checkout; the image sets HOMESPEAK_APP_DIR=/app.
APP_DIR = Path(os.environ.get("HOMESPEAK_APP_DIR") or Path(__file__).resolve().parents[2])


def config_dir() -> Path:
    """Plain files, no secrets: voice/voice.yaml, voice/entities.yaml, agents/, devices.yaml, .history/."""
    return Path(os.environ.get("HOMESPEAK_CONFIG") or "config")


def data_dir() -> Path:
    """Backend only, never served: secrets.yaml, voice/ (timers, reminders, turns, TLS), core/."""
    return Path(os.environ.get("HOMESPEAK_DATA") or "data")


def run_dir() -> Path:
    """Per-boot files shared by the processes (the control token). tmpfs in the container."""
    return Path(os.environ.get("HOMESPEAK_RUN") or "/tmp/homespeak")
