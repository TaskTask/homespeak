# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Photos sealed for a screen's SD card (homespeak-hardware docs/plans/2026-12-18-sd-cache.md, section 5). A card is
easy to pull out and read in any laptop, so a photo goes onto it only as AES-256-GCM ciphertext under a key that is
the screen's own: made here, kept in the data directory, sent to the screen on each link up (`cacheKey`), held only
in the screen's RAM. A lost card then shows nothing, and deleting the screen's key (or the screen) makes its card
useless.

The layout the firmware opens (board/card_seal.cpp):  b"NSC1" | nonce (12) | ciphertext | tag (16), with b"NSC1" as
the additional data. An item's id is the first 16 bytes of the SHA-256 of the sealed bytes."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

MAGIC = b"NSC1"
NONCE = 12
KEY_BYTES = 32


def seal(key: bytes, data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(NONCE)
    return MAGIC + nonce + AESGCM(key).encrypt(nonce, data, MAGIC)


def open_sealed(key: bytes, blob: bytes) -> bytes:
    """The inverse, for tests and checks. Raises ValueError for anything that does not open."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if len(blob) < len(MAGIC) + NONCE + 16 or not blob.startswith(MAGIC):
        raise ValueError("not a sealed item")
    try:
        return AESGCM(key).decrypt(blob[len(MAGIC):len(MAGIC) + NONCE], blob[len(MAGIC) + NONCE:], MAGIC)
    except InvalidTag:
        raise ValueError("does not open with this key") from None


def item_id(blob: bytes) -> bytes:
    return hashlib.sha256(blob).digest()[:16]


def screen_key(folder: Path) -> bytes:
    """The screen's key in `folder` (made on first use, 0600 in a 0700 folder). Never logged."""
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    path = folder / "key"
    try:
        key = path.read_bytes()
        if len(key) == KEY_BYTES:
            return key
    except OSError:
        pass
    key = os.urandom(KEY_BYTES)
    tmp = folder / ".key.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(key)
    os.replace(tmp, path)
    return key
