# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The sleep-sound library (sounds.yaml)."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..ha.entities import normalize

GENERIC = {"sleep sounds", "sleep sound", "something to sleep to", "noise", "sounds", "the noise",
           "background noise", "sleep noise", ""}
MAX_VOLUME = 8
# Where a device starts: 6 is -8 dB, so a loop (-18 LUFS at full scale) plays about as loud as a spoken reply
# (#144: measured -18.7 dB against speech at -25.5 dB, gated RMS). At 3 (-20 dB) it was 13 dB under the speech.
DEFAULT_VOLUME = 6


class CatalogError(ValueError):
    pass


@dataclass
class Sound:
    id: str
    names: list[str]
    display: str
    icon: str
    kind: str                      # loop | generated
    source: str | None = None
    loop_seconds: float | None = None
    start: float | None = None
    pinned: bool = False
    fallback: str | None = None
    recipe: dict[str, Any] = field(default_factory=dict)
    license: str | None = None
    rate: int = 24000
    seamless: bool = False         # the source already loops end-to-start: use it whole, no cut or crossfade
    local: bool = False            # came from the git-ignored local override (never commit or ship it)

    @property
    def offline(self) -> bool:
        """Can play without the server once on the device (generated sounds and the pinned one)."""
        return self.kind == "generated" or self.pinned


@dataclass
class Catalog:
    default: str
    sounds: dict[str, Sound]
    base: Path
    build_dir: Path

    @classmethod
    def parse(cls, text: str, base: Path, build_dir: Path | None = None,
              local: dict[str, Any] | None = None) -> "Catalog":
        d = yaml.safe_load(text) or {}
        raw = {sid: dict(s) for sid, s in (d.get("sounds") or {}).items()}
        for sid, over in ((local or {}).get("sounds") or {}).items():
            # Override fields of a committed sound, or add a whole new local-only sound (it then needs a kind).
            if sid not in raw and not (over or {}).get("kind"):
                raise CatalogError(f"local sound {sid}: not in sounds.yaml, so it needs a full definition (kind:)")
            raw.setdefault(sid, {}).update(over or {})
            raw[sid]["_local"] = True
        if (local or {}).get("default"):
            d["default"] = local["default"]
        sounds = {}
        for sid, s in raw.items():
            kind = s.get("kind")
            if kind not in ("loop", "generated"):
                raise CatalogError(f"{sid}: kind must be loop or generated")
            if kind == "loop" and not s.get("source"):
                raise CatalogError(f"{sid}: a loop needs a source")
            if kind == "generated" and (s.get("recipe") or {}).get("noise") not in ("white", "pink", "brown", "surf"):
                raise CatalogError(f"{sid}: recipe.noise must be white, pink, brown or surf")
            sounds[sid] = Sound(id=sid, names=[str(n) for n in (s.get("names") or [sid])],
                                display=s.get("display") or sid.title(), icon=s.get("icon") or "mdi:music-note",
                                kind=kind, source=s.get("source"), loop_seconds=s.get("loop_seconds"),
                                start=s.get("start"), pinned=bool(s.get("pinned")), fallback=s.get("fallback"),
                                recipe=s.get("recipe") or {}, license=s.get("license"),
                                rate=int(s.get("rate") or 24000), seamless=bool(s.get("seamless")),
                                local=bool(s.get("_local")))
        default = d.get("default")
        if default not in sounds:
            raise CatalogError(f"default {default!r} is not a sound")
        for s in sounds.values():
            if s.fallback and s.fallback not in sounds:
                raise CatalogError(f"{s.id}: fallback {s.fallback} is not a sound")
        seen: dict[str, str] = {}
        for s in sounds.values():
            for n in s.names:
                k = normalize(n)
                if k in seen and seen[k] != s.id:
                    raise CatalogError(f"name {n!r} is used by {seen[k]} and {s.id}")
                seen[k] = s.id
        return cls(default=default, sounds=sounds, base=base, build_dir=build_dir or base / "build" / "sounds")

    @classmethod
    def load(cls, path: str | Path, build_dir: Path | None = None, local: str | Path | None = None) -> "Catalog":
        """`local`: a git-ignored override file (default: $VOICE_SOUNDS_LOCAL, else sounds.local.yaml next to
        sounds.yaml, if it exists) whose per-sound fields replace sounds.yaml's. For local experiments with audio
        that may not be committed or shipped; see sounds/LICENSES.md."""
        import os
        p = Path(path)
        lp = Path(local) if local else Path(os.environ.get("VOICE_SOUNDS_LOCAL") or p.parent / "sounds.local.yaml")
        over = yaml.safe_load(lp.read_text()) if lp.exists() else None
        return cls.parse(p.read_text(), p.parent, build_dir, over)

    def match(self, spoken: str | None) -> str | None:
        """A spoken or model-given name -> sound id. None for generic words ("sleep sounds") and no match."""
        k = normalize(spoken or "")
        if k in self.sounds:
            return k
        for s in self.sounds.values():
            if k in {normalize(n) for n in s.names}:
                return s.id
        for suffix in (" sounds", " sound", " noise", " please"):
            if k.endswith(suffix) and k[: -len(suffix)]:
                r = self.match(k[: -len(suffix)])
                if r:
                    return r
        return None

    def stt_keyterms(self) -> list[str]:
        """Words to bias speech-to-text toward, so "play ocean noise" isn't heard as "Flair Russian Noyes": each
        sound's display name and its spoken names of two or more words ("ocean noise", "white noise"). One-word
        names ("sea", "static", "fan") stay out: biasing every turn toward them would mishear ordinary words."""
        out: list[str] = []
        seen: set[str] = set()
        for s in self.sounds.values():
            for n in (s.display, *s.names):
                k = normalize(n)
                if not k or k in seen or k in GENERIC or k.startswith("the "):
                    continue
                if n != s.display and len(k.split()) < 2:
                    continue
                seen.add(k)
                out.append(n)
        return out

    def is_generic(self, spoken: str | None) -> bool:
        return normalize(spoken or "") in GENERIC

    def nsnd_path(self, sid: str) -> Path:
        """Local-override sounds build into a separate folder, so the committed build stays intact for evals and
        images, and turning the override off goes straight back to it."""
        s = self.sounds.get(sid)
        if s is not None and s.local:
            return self.build_dir.parent / f"{self.build_dir.name}-local" / f"{sid}.nsnd"
        return self.build_dir / f"{sid}.nsnd"

    def file_sha256(self, sid: str) -> str | None:
        """The full SHA-256 (64 hex) of the built .nsnd: what `sound.fetch` asks the device to check (1.8)."""
        p = self.nsnd_path(sid)
        if not p.exists():
            return None
        return hashlib.sha256(p.read_bytes()).hexdigest()

    def file_hash(self, sid: str) -> str | None:
        """The first 16 hex of file_sha256: the short form in hello's `caps.sounds` and sound.fetch's `hash` (for
        clients before 1.8, which compare exactly 16)."""
        h = self.file_sha256(sid)
        return h[:16] if h else None

    def screen_catalog(self, available: set[str] | None = None) -> list[dict[str, Any]]:
        return [{"id": s.id, "display": s.display, "icon": s.icon,
                 "offline": s.offline or (available is not None and s.id in available)}
                for s in self.sounds.values()]
