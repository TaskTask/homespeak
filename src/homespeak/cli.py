# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""homespeak: run the app or one of its processes, import an old config, check a config.

    homespeak run              the supervisor: voice, core and screens (what the container runs)
    homespeak voice|core|screens   one process (the supervisor starts these)
    homespeak check            load the config directory as the voice engine would, and every screens/*.yaml
    homespeak import --from DIR --out DIR   a config directory from a nightstand-voice checkout and environment
    homespeak import-screens --panels FILE --out DIR [--devices FILE] [--include NAME]
                               custom-firmware panels into screens/<name>.yaml, each enabled: false
    homespeak init --out DIR   a config directory from config.example (a new install)
    homespeak api-token NAME [--hash-only] [--scope screens+agents|events|timers|conversations]
                               a token for an agent or script calling the web API (port 8780):
                               prints the token and its API_TOKENS entry (with --hash-only, reads the token on stdin)
    homespeak speakers fetch-model [--dir DIR]   download the speaker-recognition model (hash-checked)
    homespeak speakers list | delete NAME        who is enrolled (no audio is kept); delete someone's voiceprints
    homespeak speakers eval [--dir evals/speakers]   the model on the synthetic voices (dev: needs soundfile)
    homespeak wake fetch-model [--dir DIR]       download the wake check model (#81; each file hash-checked)
    homespeak stt fetch-model [--dir DIR]        download the local speech to text fallback (#34; hash-checked)
    homespeak tts fetch-model [--dir DIR]        download the local text to speech fallback (D154; hash-checked)
    homespeak mdns-avahi       the _homespeak._tcp advert as an avahi service file, for a host that advertises for
                               a container on a bridge network (docs/deploy.md)

Directories: HOMESPEAK_CONFIG (default ./config), HOMESPEAK_DATA (./data), HOMESPEAK_RUN (/tmp/homespeak)."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import sys
from pathlib import Path


def _logging() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def _speakers(args) -> None:
    """Speaker recognition (nightstand-voice #14): the model, and the voiceprints in the voice data directory."""
    import time as _time

    from .voice.speakers.model import fetch_model
    from .voice.speakers.store import SpeakerStore
    if args.action == "fetch-model":
        print(fetch_model(Path(args.dir) if args.dir else None))
        return
    if args.action == "eval":
        from .voice.speakers.evaluate import format_report, run
        r = run(args.dir or "evals/speakers")
        print(format_report(r))
        if not r["passed"]:
            raise SystemExit(1)
        return
    from .paths import config_dir
    from .voice.config import load_home
    store = SpeakerStore(load_home(config_dir()).data_dir / "speakers.json")
    if args.action == "list":
        for p in store.summary():
            prints = "; ".join(f"{v['via']} {_time.strftime('%Y-%m-%d', _time.localtime(v['at']))} "
                               f"({v['samples']} phrases, {v['seconds']} s)" for v in p["prints"])
            print(f"{p['person']}: {prints}")
        if not store.people:
            print("nobody is enrolled")
        return
    if not args.name:
        raise SystemExit("delete: give the person's name (homespeak speakers list)")
    if not store.delete(args.name):
        raise SystemExit(f"{args.name!r} isn't enrolled")
    print(f"deleted {args.name}'s voiceprints")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="homespeak", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("run", "voice", "core", "screens", "check"):
        sub.add_parser(c)
    imp = sub.add_parser("import")
    imp.add_argument("--from", dest="src", required=True)
    imp.add_argument("--out", required=True)
    panels = sub.add_parser("import-screens")
    panels.add_argument("--panels", required=True, help="the add-on's panels.yaml")
    panels.add_argument("--devices", help="panel_devices.yaml; passwords are reported and not copied")
    panels.add_argument("--out", required=True, help="a Homespeak config directory")
    panels.add_argument("--include", action="append", default=[], help="also import this panel name")
    ini = sub.add_parser("init")
    ini.add_argument("--out", required=True)
    tok = sub.add_parser("api-token")
    tok.add_argument("name")
    tok.add_argument("--hash-only", action="store_true")
    tok.add_argument("--scope", default="", help="screens, agents, events, timers or conversations, or several joined by + (screens+agents); empty is the whole API except settings")
    spk = sub.add_parser("speakers")
    spk.add_argument("action", choices=["fetch-model", "list", "delete", "eval"])
    spk.add_argument("name", nargs="?")
    spk.add_argument("--dir", help="fetch-model: where to put it (default: the app's models/speaker); "
                                   "eval: the fixtures (default: evals/speakers)")
    wk = sub.add_parser("wake")
    wk.add_argument("action", choices=["fetch-model"])
    wk.add_argument("--dir", help="where to put it (default: the app's models/wake)")
    st = sub.add_parser("stt")
    st.add_argument("action", choices=["fetch-model"])
    st.add_argument("--dir", help="where to put it (default: the app's models/stt)")
    ts = sub.add_parser("tts")
    ts.add_argument("action", choices=["fetch-model"])
    ts.add_argument("--dir", help="where to put it (default: the app's models/tts)")
    sub.add_parser("mdns-avahi")
    pho = sub.add_parser("photos", help="the photo screensaver's frame cache")
    pho.add_argument("action", choices=["clear-cache", "status"])
    args = ap.parse_args(argv)
    from .paths import APP_DIR, config_dir

    if args.cmd == "mdns-avahi":
        from .voice.config import load_home
        from .voice.mdns import MdnsSettings, avahi_service_xml
        from .voice.tls import pin_of_pem
        c = load_home(config_dir())
        if not c.tls.enabled or not c.tls.cert or not c.tls.cert.exists():
            raise SystemExit("no TLS certificate yet (the voice engine makes it at its first start): the advert "
                             "carries its pin")
        print(avahi_service_xml(MdnsSettings.from_env().name, c.tls.port, pin_of_pem(c.tls.cert.read_text())), end="")
        return

    if args.cmd == "speakers":
        _speakers(args)
        return
    if args.cmd == "wake":
        from .voice.wakecheck import fetch_model as fetch_wake_model
        print(fetch_wake_model(Path(args.dir) if args.dir else None))
        return
    if args.cmd == "stt":
        from .voice.speech.local import fetch_model as fetch_stt_model
        print(fetch_stt_model(Path(args.dir) if args.dir else None))
        return
    if args.cmd == "tts":
        from .voice.speech.local_tts import fetch_model as fetch_tts_model
        print(fetch_tts_model(Path(args.dir) if args.dir else None))
        return

    if args.cmd == "photos":
        from .paths import data_dir
        from .photos.cache import FrameCache
        cache = FrameCache(data_dir() / "photos-cache")
        if args.action == "clear-cache":
            print(f"removed {cache.clear()} frames")
        else:
            st = cache.stats()
            print(f"{st['frames']} frames, {st['bytes'] // 1024} KB")
        return

    if args.cmd == "api-token":
        import re

        from .voice.auth import hash_token, new_token
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", args.name):
            raise SystemExit("name: lowercase letters, digits, - and _")
        parts: list[str] = []
        if args.scope:
            parts = args.scope.split("+")
            if any(part not in {"screens", "agents", "events", "timers", "conversations"} for part in parts):
                raise SystemExit("scope must be screens, agents, events, timers or conversations, or several joined by + "
                                 "(screens+agents)")
            parts = list(dict.fromkeys(parts))
        if args.hash_only:
            t = sys.stdin.read().strip()
            if len(t) < 24:
                raise SystemExit("the token on stdin is too short")
        else:
            t = new_token()
            print(f"token (give it to the agent; it isn't stored here): {t}")
        suffix = f":{'+'.join(parts)}" if parts else ""
        print(f"API_TOKENS entry: {args.name}={hash_token(t)}{suffix}")
        return
    if args.cmd == "import":
        from .importer import import_voice
        r = import_voice(Path(args.src), Path(args.out))
        print(f"imported agents {', '.join(r['agents'])}; devices {', '.join(r['devices'])} into {args.out}")
        return
    if args.cmd == "import-screens":
        from .screens.importer import ImportError, import_panels
        try:
            result = import_panels(Path(args.panels), Path(args.out),
                                   Path(args.devices) if args.devices else None, include=args.include or None)
        except ImportError as e:
            raise SystemExit(str(e)) from None
        print(f"imported {', '.join(result['imported']) or 'none'}")
        for line in result["skipped"]:
            print(f"skipped: {line}")
        for line in result["warnings"]:
            print(f"warning: {line}")
        print("each imported screen is enabled: false until it is taken off the add-on")
        return
    if args.cmd == "init":
        out = Path(args.out)
        if (out / "voice" / "voice.yaml").exists():
            raise SystemExit(f"{out} already has a config")
        shutil.copytree(APP_DIR / "config.example", out, dirs_exist_ok=True)
        print(f"wrote a starting config to {out}")
        return
    if args.cmd == "check":
        from .screens.model import ScreenError, load_dir
        from .voice.config import load_home
        c = load_home(config_dir())
        try:
            screens = load_dir(config_dir())
        except ScreenError as e:
            raise SystemExit(f"screens: {e}") from None
        print(f"ok: agents {sorted(c.agents.agents)}, default {c.agents.default}, device agents "
              f"{c.agents.devices or '{}'}; devices {sorted(c.devices)}; brain {c.brain}; "
              f"screens {sorted(screens) or 'none'}")
        return
    _logging()
    if args.cmd == "run":
        from .voice.app import quiet_aiohttp_bad_requests  # noqa: F401  (import check before starting children)
        from .supervisor import Supervisor
        asyncio.run(Supervisor().run())
    elif args.cmd == "voice":
        from .voice.app import quiet_aiohttp_bad_requests, serve
        from .voice.config import load_home
        quiet_aiohttp_bad_requests()
        asyncio.run(serve(load_home(config_dir()), reload_from=lambda: load_home(config_dir())))
    elif args.cmd == "core":
        from .core.web import serve
        asyncio.run(serve())
    elif args.cmd == "screens":
        from .screens import serve
        asyncio.run(serve())
