# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Write and sign a firmware release manifest (docs/plans/firmware-updates.md, the release feed).

CI runs it after the firmware builds: each image sits in DIR beside a sidecar `<file>.json` with its `board`,
`variant` and `version` (the exact string the device reports as `fw`). This writes `DIR/manifest.json` (sizes and
sha256 from the files themselves) and `DIR/manifest.json.sig` (base64 Ed25519 signature of the manifest's bytes),
signing with the PEM key in $FIRMWARE_SIGNING_KEY, then checks the signature against the release key Homespeak
trusts, so a wrong secret fails the build here rather than on every Homespeak. The key never touches the disk.
Pull requests pass --test-key instead: the same checks with a throwaway key, so unreviewed code never sees the
real one.

    python tools/firmware/release.py DIR --source TaskTask/homespeak --channel main --build 12 --commit <sha>

homespeak-hardware keeps a copy (scripts/fw_release.py); keep the two the same.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import (Encoding, NoEncryption, PrivateFormat,
                                                          load_pem_private_key)

# The release key's public half (raw, base64). Homespeak has the same one in src/homespeak/core/firmware.py.
RELEASE_KEY = "kqRKiBMxXEjGFAt0MQU/hrrvJYFEv8IgKfnEjv2IaUU="
VARIANTS = ("std", "p2only")
# Boards built from esphome/ (the homespeak component): their images carry no NSBOARD marker, and the device says
# `<board>-<version>` while the image holds only the version. As COMPONENT_BOARDS in src/homespeak/core/firmware.py.
COMPONENT_BOARDS = ("satellite1", "voice-pe", "voice-pe-8mb")


def image_entry(path: Path) -> dict:
    side = json.loads(path.with_name(path.name + ".json").read_text())
    board, variant, version = str(side["board"]), str(side.get("variant") or "std"), str(side["version"])
    if variant not in VARIANTS:
        raise SystemExit(f"{path.name}: variant {variant!r} is not one of {VARIANTS}")
    if not version or version == "dev" or version.endswith("-dirty") or "-dirty+" in version:
        raise SystemExit(f"{path.name}: version {version!r} is not a clean release build")
    data = path.read_bytes()
    entry = {"board": board, "variant": variant, "version": version, "file": path.name, "size": len(data),
             "sha256": hashlib.sha256(data).hexdigest()}
    if board not in COMPONENT_BOARDS:
        marker = f"NSBOARD={board};".encode()
        if marker not in data:
            raise SystemExit(f"{path.name}: no {marker.decode()} marker in the image")
        entry["app_rollback"] = b"NSAPPROLLBACK=1;" in data
    # An ESPHome board says `<board>-<version>` (homespeak.cpp adds the board); the image holds the version.
    embedded = version.removeprefix(board + "-") if board in COMPONENT_BOARDS else version
    if embedded.encode() not in data:
        raise SystemExit(f"{path.name}: the image does not contain its version {embedded!r}")
    return entry


def build_manifest(folder: Path, source: str, channel: str, build: int, commit: str) -> dict:
    images = [image_entry(p) for p in sorted(folder.glob("*.bin"))]
    if not images:
        raise SystemExit(f"no .bin images in {folder}")
    seen = set()
    for im in images:
        key = (im["board"], im["variant"])
        if key in seen:
            raise SystemExit(f"two images for {key}")
        seen.add(key)
    return {"schema": 1, "source": source, "channel": channel, "build": build, "commit": commit,
            "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "images": images}


def sign(data: bytes, pem: str) -> bytes:
    key = load_pem_private_key(pem.encode(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit("FIRMWARE_SIGNING_KEY is not an Ed25519 key")
    return key.sign(data)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("dir", type=Path)
    ap.add_argument("--source", required=True, help="owner/repo the release is published in")
    ap.add_argument("--channel", default="main")
    ap.add_argument("--build", type=int, required=True, help="orders releases (the workflow run number)")
    ap.add_argument("--commit", required=True)
    ap.add_argument("--test-key", action="store_true",
                    help="sign with a throwaway key made here (pull requests: the real key is only used on main)")
    a = ap.parse_args(argv)
    if a.test_key:
        throwaway = Ed25519PrivateKey.generate()
        pem = throwaway.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
        trusted = throwaway.public_key()
    else:
        pem = os.environ.get("FIRMWARE_SIGNING_KEY", "")
        if not pem.strip():
            raise SystemExit("FIRMWARE_SIGNING_KEY is not set")
        trusted = Ed25519PublicKey.from_public_bytes(base64.b64decode(RELEASE_KEY))
    manifest = build_manifest(a.dir, a.source, a.channel, a.build, a.commit)
    data = (json.dumps(manifest, indent=1, sort_keys=True) + "\n").encode()
    sig = sign(data, pem)
    trusted.verify(sig, data)   # raises on a wrong key
    (a.dir / "manifest.json").write_bytes(data)
    (a.dir / "manifest.json.sig").write_text(base64.b64encode(sig).decode() + "\n")
    for im in manifest["images"]:
        print(f"{im['board']}/{im['variant']}: {im['version']} {im['size']} bytes sha256 {im['sha256'][:16]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
