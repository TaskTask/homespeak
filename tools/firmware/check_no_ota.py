# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Fail if a firmware image could be updated over the LAN with a password anyone can read from it.

CI builds every ESPHome image with ESPHome native OTA off (esphome/ota/off.yaml); updates come by the signed pull
path instead. It also sets a throwaway canary as every OTA password a build could pick up (secrets.yaml's
`ota_password`, HOMESPEAK_OTA_PASSWORD) so that if one ever comes back, this check sees it:

    python tools/firmware/check_no_ota.py --canary "$OTA_CANARY" firmware.factory.bin firmware.ota.bin

An image fails if it contains the canary, or any of ESPHome's ways to take an image from outside (their log tags):
native OTA (`esphome.ota`), the web server's upload (`web_server.ota`), or a pull from a URL (`http_request.ota`,
`http_request.update`). Homespeak's own signed pull path is the only way in.

With --config, it reads `esphome config`'s output instead (the merged config, after every package) and fails unless
`ota:` holds only `platform: homespeak` (components/homespeak/ota.py, no port, no password) and there is no
`update:` or `web_server:`. That holds a vendor bump to deny-all, not just to the platforms taken out by id:

    esphome config voice-pe.yaml > merged.yaml
    python tools/firmware/check_no_ota.py --config merged.yaml
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# ESPHome's native OTA component logs under this tag (components/esphome/ota/ota_esphome.cpp); it is in the image
# whenever the component is.
OTA_MARKERS = (b"esphome.ota", b"web_server.ota", b"http_request.ota", b"http_request.update")
ALLOWED_OTA_PLATFORMS = {"homespeak"}
FORBIDDEN_TOP_LEVEL = ("update", "web_server")


def _top_level_blocks(text: str) -> dict[str, str]:
    """`esphome config`'s output, split into its top-level keys (the lines from `key:` to the next top-level key)."""
    blocks: dict[str, str] = {}
    key = None
    for line in text.splitlines():
        m = re.match(r"^([a-z_][a-z0-9_]*):", line)
        if m:
            key = m.group(1)
            blocks[key] = blocks.get(key, "") + line + "\n"
        elif key is not None:
            blocks[key] += line + "\n"
    return blocks


def config_problems(text: str) -> list[str]:
    blocks = _top_level_blocks(text)
    found = []
    if "esphome" not in blocks:
        found.append("is not esphome config output (no esphome: block)")
    ota = blocks.get("ota", "")
    platforms = re.findall(r"^\s*-?\s*platform:\s*(\S+)", ota, re.M)
    if not platforms:
        found.append("has no ota: platform (expected only platform: homespeak)")
    for p in platforms:
        if p not in ALLOWED_OTA_PLATFORMS:
            found.append(f"has OTA platform {p!r} (only homespeak is allowed)")
    if re.search(r"password", ota):
        found.append("has an OTA password")
    for key in FORBIDDEN_TOP_LEVEL:
        if key in blocks:
            found.append(f"has {key}: (a way to take firmware from outside)")
    return found


def problems(data: bytes, canary: str) -> list[str]:
    found = []
    if canary and canary.encode() in data:
        found.append("contains the OTA password (the CI canary)")
    for marker in OTA_MARKERS:
        if marker in data:
            found.append(f"has ESPHome native OTA built in ({marker.decode()!r})")
    return found


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--canary", help="the throwaway password CI set everywhere a build reads one")
    ap.add_argument("--config", type=Path, help="`esphome config` output to check instead of images")
    ap.add_argument("images", nargs="*", type=Path)
    args = ap.parse_args(argv)
    if args.config:
        found = config_problems(args.config.read_text(errors="replace"))
        for p in found:
            print(f"::error file={args.config}::the merged config {p}")
        if not found:
            print(f"{args.config.name}: ota: only platform homespeak, no update:, no web_server:")
        return 1 if found else 0
    if not args.canary or not args.images:
        raise SystemExit("give --canary and the images, or --config")
    if len(args.canary) < 16:
        raise SystemExit("the canary must be at least 16 characters, so it can't match by chance")
    bad = 0
    for path in args.images:
        found = problems(path.read_bytes(), args.canary)
        for p in found:
            print(f"::error file={path}::{path.name} {p}")
        if not found:
            print(f"{path.name}: no OTA password, no native OTA")
        bad += len(found)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
