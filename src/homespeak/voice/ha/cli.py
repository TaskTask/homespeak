# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""voice-ents: check, show and snapshot the entity file against Home Assistant.

  voice-ents check                    validate entities.yaml against live HA (or --snapshot FILE)
  voice-ents show [ROOM]              exactly what voice sees, per room, with names and flags
  voice-ents snapshot [-o FILE]       save HA's registries and states for the fake HA (evals)

Live HA needs HA_URL and a token in the environment (HA_TOKEN, or --token-env NAME); keep the token out of shell
history and files (a secrets manager that sets the environment for one command is best).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from .entities import EntityFile
from .snapshot import Snapshot


async def _live_snapshot(url: str, token: str) -> Snapshot:
    from .client import HAClient
    c = HAClient(url, token)
    try:
        await c.connect_once()
        return await c.snapshot()
    finally:
        await c.close()


def _get_snapshot(args) -> Snapshot:
    if args.snapshot:
        return Snapshot.load(args.snapshot)
    url = args.url or os.environ.get("HA_URL", "")
    token = os.environ.get(args.token_env, "")
    if not url or not token:
        sys.exit(f"need HA_URL and ${args.token_env} (or --snapshot FILE)")
    return asyncio.run(_live_snapshot(url, token))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="voice-ents", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--entities", default="entities.yaml")
    ap.add_argument("--snapshot", help="use a saved snapshot instead of live HA")
    ap.add_argument("--url", help="HA base URL (default $HA_URL)")
    ap.add_argument("--token-env", default="HA_TOKEN")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sh = sub.add_parser("show")
    sh.add_argument("room", nargs="?")
    sn = sub.add_parser("snapshot")
    sn.add_argument("-o", "--out", default="evals/ha/snapshot.json")
    sn.add_argument("--all", action="store_true", help="keep every entity, not only the areas the file uses")
    args = ap.parse_args(argv)

    snap = _get_snapshot(args)
    if args.cmd == "snapshot":
        ef = EntityFile.load(args.entities)
        if not args.all:
            snap = _trim(snap, ef)
        snap.save(args.out)
        print(f"saved {len(snap.states)} states, {len(snap.areas)} areas to {args.out}")
        return

    ef = EntityFile.load(args.entities)
    x = ef.expose(snap)
    if args.cmd == "check":
        for room, got in x.included_by_area.items():
            print(f"{room}: include_area brought in {len(got)}: {', '.join(got)}")
        print(f"{len(x.entities)} entities visible to voice in {len(ef.rooms)} rooms")
        if x.problems:
            print("\nPROBLEMS:")
            for p in x.problems:
                print(f"  - {p}")
            sys.exit(1)
        print("OK")
        return
    rooms = [args.room] if args.room else list(ef.rooms)
    for r in rooms:
        if r not in ef.rooms:
            sys.exit(f"no room {r}; rooms: {', '.join(ef.rooms)}")
        print(f"{r}  ({', '.join(ef.rooms[r].names)})")
        for e in sorted(x.in_room(r), key=lambda e: e.entity_id):
            st = (snap.states.get(e.entity_id) or {}).get("state", "?")
            flags = " ".join(f for f, on in (("read-only", e.read_only), ("confirm", e.confirm),
                                             (f"safe-mode:{e.security}", bool(e.security)),
                                             (f"mine:{e.mine}", bool(e.mine))) if on)
            print(f"  {e.entity_id:55} {st:>12}  {', '.join(e.names)}  {flags}")
    if ef.groups:
        print("groups")
        for g, m in ef.groups.items():
            print(f"  {g}: {', '.join(m)}")


def _trim(snap: Snapshot, ef: EntityFile) -> Snapshot:
    """Only the areas the file includes and the entities it lists: smaller, and less of the house in git."""
    areas = {r.include_area for r in ef.rooms.values() if r.include_area}
    listed = {eid for r in ef.rooms.values() for eid in r.entities}
    keep = {e for e in snap.all_entity_ids() if e in listed or snap.area_of(e) in areas}
    return Snapshot(areas=snap.areas, device_area={d: a for d, a in snap.device_area.items() if a in areas},
                    entities={k: v for k, v in snap.entities.items() if k in keep},
                    states={k: v for k, v in snap.states.items() if k in keep})


if __name__ == "__main__":
    main()
