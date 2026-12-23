# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Music on Homespeak's own devices (protocol 1.9, D120): one Music Assistant player per device with a speaker.

- formats.py: a device's `caps.media` from its hello, and the format the server picks for it.
- controller.py: each device's player (what it plays, its state, volume) and the `media.*` messages.
- relay.py: the stream, under Homespeak's own origin (`/media/<id>`), so a device fetches only from its server.
- backend.py: what Homespeak needs from Music Assistant, behind one interface, and the fake the tests use.
"""
