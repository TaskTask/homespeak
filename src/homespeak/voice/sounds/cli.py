# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""voice-sounds: build and preview sleep sounds.

  voice-sounds compose          make sounds/ocean_source.flac and rain_source.flac from licensed parts
  voice-sounds build [ID ...]   cut, filter, normalise and encode loops into build/sounds/<id>.nsnd
  voice-sounds info             what's built: size, length, loudness, fits the device slot?
  voice-sounds play ID [--seconds N] [--volume 0-10] [--device NAME]   preview (loops play the decoded .nsnd)
  voice-sounds wav ID OUT.wav   decode a built sound (or render a generated one) to a WAV
  voice-sounds wake [--out DIR] render the wake sounds (sounds/wake.py) to DIR/<id>.wav (default: the web page's)
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np

from . import nsnd
from .build import build_sound, loudness
from .catalog import Catalog
from .generate import recipe

PINNED_SLOT = 1_450_000
CACHE_SLOT = 1_100_000


def render(cat: Catalog, sid: str, seconds: float) -> tuple[np.ndarray, int]:
    s = cat.sounds[sid]
    if s.kind == "generated":
        return recipe(s.recipe, seconds), 24000
    h, x = nsnd.read(cat.nsnd_path(sid))
    reps = int(np.ceil(seconds * h.rate / len(x)))
    return np.tile(x.astype(np.float64) / 32768, reps)[: int(seconds * h.rate)], h.rate


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="voice-sounds", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sounds", default="sounds.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("compose")
    b = sub.add_parser("build")
    b.add_argument("ids", nargs="*")
    sub.add_parser("info")
    p = sub.add_parser("play")
    p.add_argument("id")
    p.add_argument("--seconds", type=float, default=30)
    p.add_argument("--volume", type=float, default=5)
    p.add_argument("--device")
    w = sub.add_parser("wav")
    w.add_argument("id")
    w.add_argument("out")
    w.add_argument("--seconds", type=float, default=0)
    wk = sub.add_parser("wake")
    wk.add_argument("--out", default=str(Path(__file__).resolve().parents[2] / "core" / "ui" / "wake"))
    args = ap.parse_args(argv)
    if args.cmd == "wake":
        from .wake import write_wavs
        for p_ in write_wavs(args.out):
            print(f"wrote {p_} ({p_.stat().st_size} bytes)")
        return
    cat = Catalog.load(args.sounds)

    if args.cmd == "compose":
        from .compose import write_sources
        for p_ in write_sources(cat.base / "sounds"):
            print(f"wrote {p_}")
    elif args.cmd == "build":
        for sid in args.ids or list(cat.sounds):
            s = cat.sounds[sid]
            r = build_sound(cat, s)
            if r:
                slot = PINNED_SLOT if s.pinned else CACHE_SLOT
                ok = "fits" if r.bytes <= slot else f"TOO BIG for the {'pinned' if s.pinned else 'cache'} slot"
                print(f"{sid}: {r.seconds:.1f} s, {r.bytes / 1e6:.2f} MB, {r.lufs} LUFS, {ok} -> {r.path}"
                      + ("  [LOCAL OVERRIDE: do not commit, publish or ship]" if s.local else ""))
                if r.bytes > slot:
                    sys.exit(1)
            else:
                print(f"{sid}: generated, nothing to build")
    elif args.cmd == "info":
        for sid, s in cat.sounds.items():
            p_ = cat.nsnd_path(sid)
            if s.kind == "generated":
                print(f"{sid:8} generated {s.recipe}")
            elif p_.exists():
                if s.local:
                    print(f"{sid:8} [local override from sounds.local.yaml]")
                h, x = nsnd.read(p_)
                print(f"{sid:8} {len(x) / h.rate:6.1f} s  {p_.stat().st_size / 1e6:.2f} MB  "
                      f"{loudness(x / 32768, h.rate):.1f} LUFS  {h.rate} Hz  hash {cat.file_hash(sid)}")
            else:
                print(f"{sid:8} not built")
    elif args.cmd == "play":
        import sounddevice as sd
        x, rate = render(cat, args.id, args.seconds)
        gain = 0 if args.volume <= 0 else 10 ** (-(10 - args.volume) * 3 / 20)
        fade = int(min(8, args.seconds / 4) * rate)
        x = x.copy()
        x[:fade] *= np.linspace(0, 1, fade)
        sd.play((x * gain).astype(np.float32), rate, device=args.device)
        sd.wait()
    elif args.cmd == "wav":
        import soundfile as sf
        s = cat.sounds[args.id]
        secs = args.seconds or (s.loop_seconds or 30)
        x, rate = render(cat, args.id, secs)
        sf.write(args.out, x.astype(np.float32), rate, subtype="PCM_16")
        print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
