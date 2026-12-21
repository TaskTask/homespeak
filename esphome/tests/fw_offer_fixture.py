# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Writes esphome/tests/fw_offer_fixture.h: a manifest signed by a test key (a fixed seed, never a release key) and the
fw.offer messages test_fw_offer checks. Run it again after changing the cases: python3 tools/fw_offer_fixture.py"""
import base64
import hashlib
import json
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

KEY = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
OTHER = Ed25519PrivateKey.from_private_bytes(bytes(range(1, 33)))
IMAGE = b"satellite1 image" + bytes(1000)


def manifest() -> bytes:
    sha = hashlib.sha256(IMAGE).hexdigest()
    images = [
        {"board": "satellite1", "variant": "std", "version": "satellite1-abc1234", "file": "a.bin", "size": len(IMAGE),
         "sha256": sha, "app_rollback": True},
        {"board": "sunton-4.3", "variant": "std", "version": "v1.2-3-gabc", "file": "b.bin",
         "size": 2000, "sha256": "ab" * 32, "app_rollback": True},
    ]
    return json.dumps({"schema": 1, "source": "test", "channel": "main", "build": 7, "commit": "abc",
                       "built_at": "2026-12-20T00:00:00Z", "images": images}).encode()


def offer(m: bytes, key=KEY, **over) -> str:
    sha = hashlib.sha256(IMAGE).hexdigest()
    o = {"t": "fw.offer", "id": "offer-0123456789abcdef", "version": "satellite1-abc1234",
         "path": "/v1/firmware/offer-0123456789abcdef.bin", "size": len(IMAGE), "sha256": sha,
         "board": "satellite1", "variant": "std", "manifest": base64.b64encode(m).decode(),
         "sig": base64.b64encode(key.sign(m)).decode()}
    o.update(over)
    return json.dumps(o)


def c_string(s: str) -> str:
    return json.dumps(s)  # a JSON string is a valid C string literal for this ASCII text


def main() -> None:
    m = manifest()
    pub = KEY.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    cases = {
        "kGood": offer(m),
        "kWrongKey": offer(m, key=OTHER),
        "kTampered": offer(m, manifest=base64.b64encode(m.replace(b'"main"', b'"mainx"')).decode()),
        "kWrongSize": offer(m, size=len(IMAGE) + 1),
        "kWrongVersion": offer(m, version="v9"),
        "kBadPath": offer(m, path="/v1/firmware/../x.bin"),
        "kNoBuild": offer(m.replace(b'"build": 7', b'"build": "7"')),
    }
    out = ["// Copyright (c) 2026 TaskTask LLC", "// SPDX-License-Identifier: MIT",
           "// Written by esphome/tests/fw_offer_fixture.py; a test key, not the release key.", "#pragma once",
           "#include <cstdint>", "",
           "static const uint8_t kTestKey[32] = {" + ", ".join(f"0x{b:02x}" for b in pub) + "};",
           f"static const char kImageSha[] = {c_string(hashlib.sha256(IMAGE).hexdigest())};",
           f"static const unsigned kImageSize = {len(IMAGE)};"]
    out += [f"static const char {k}[] = {c_string(v)};" for k, v in cases.items()]
    Path(__file__).resolve().parent.joinpath("fw_offer_fixture.h").write_text("\n".join(out) + "\n")


if __name__ == "__main__":
    main()
