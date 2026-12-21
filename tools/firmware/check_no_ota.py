# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Fail if a firmware image could be updated over the LAN with a password anyone can read from it.

CI builds every ESPHome image with ESPHome native OTA off (esphome/ota/off.yaml); updates come by the signed pull
path instead. It also sets a throwaway canary as every OTA password a build could pick up (secrets.yaml's
`ota_password`, HOMESPEAK_OTA_PASSWORD) so that if one ever comes back, this check sees it:

    python tools/firmware/check_no_ota.py --canary "$OTA_CANARY" firmware.factory.bin firmware.ota.bin

An image fails if it contains the canary, or ESPHome's native OTA (its log tag, `esphome.ota`).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# ESPHome's native OTA component logs under this tag (components/esphome/ota/ota_esphome.cpp); it is in the image
# whenever the component is.
OTA_MARKERS = (b"esphome.ota",)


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
    ap.add_argument("--canary", required=True, help="the throwaway password CI set everywhere a build reads one")
    ap.add_argument("images", nargs="+", type=Path)
    args = ap.parse_args(argv)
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
