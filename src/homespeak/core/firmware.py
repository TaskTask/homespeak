# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Firmware releases and which devices are behind them (docs/plans/firmware-updates.md, steps 1 and 2).

CI publishes each firmware build as a GitHub Release (tag `firmware-<build>-<attempt>`) with the images, a
`manifest.json` and `manifest.json.sig`: an Ed25519 signature over the manifest's bytes with the release key
(tools/firmware/release.py). Core polls the releases of each source once an hour, keeps only manifests whose
signature checks out, whose `source` is the repo they came from and whose boards that repo may build, and compares
each device's running firmware (`fw` from its hello) with the newest image for its board and variant.

Read-only for now: nothing here downloads an image or offers one to a device (that is step 3, with per-device
opt-in, `updates: off` by default, and Ryan approving each update).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

log = logging.getLogger(__name__)

# The release key's public half (raw, base64); the private half is only a GitHub Actions secret
# (FIRMWARE_SIGNING_KEY) in each source repo. tools/firmware/release.py checks against the same value.
RELEASE_KEY = "kqRKiBMxXEjGFAt0MQU/hrrvJYFEv8IgKfnEjv2IaUU="
# Where releases come from, and the boards each may publish images for.
SOURCES: dict[str, frozenset[str]] = {
    # rpi-hdmi-1024x600: the Raspberry Pi screen app (src/linux), whose image is the program itself.
    "TaskTask/homespeak-hardware": frozenset({"sunton-4.3", "crowpanel-7", "waveshare-7b", "rpi-hdmi-1024x600"}),
    "TaskTask/homespeak": frozenset({"satellite1", "voice-pe", "voice-pe-8mb"}),
}
# Boards running the homespeak ESPHome component, whose `fw` is `<board>-<version>` (homespeak.cpp adds the board).
COMPONENT_BOARDS = ("satellite1", "voice-pe", "voice-pe-8mb")
# A source's earlier names: its releases from before a move say the old name (signed then, so they can't be
# re-signed), and GitHub redirects the old name to the new one. TaskTask/homespeak-hardware was
# rgregg/nightstand-screen until 2026-12-20.
FORMER_NAMES: dict[str, frozenset[str]] = {
    "TaskTask/homespeak-hardware": frozenset({"rgregg/nightstand-screen"}),
}
CHANNEL = "main"                 # every build on main is offered (the plan's open question 3, its recommended answer)
VARIANTS = ("std", "p2only")
TAG_PREFIX = "firmware-"
POLL_S = 3600.0
RETRY_S = 600.0                  # after a failed poll
COMPARE_RETRY_S = 3600.0         # a failed "how far behind" lookup is tried again after this
API = "https://api.github.com"
MAX_MANIFEST = 64 * 1024
MAX_BODY = 8 * 1024 * 1024       # a compare lists files too: about 1 MB for 30 commits
RELEASES_PAGE = 30

_HASH = re.compile(r"[0-9a-f]{7,40}")
_DESCRIBE = re.compile(r"^(?:.*-g)?([0-9a-f]{7,40})$")

Fetch = Callable[[str], Awaitable[tuple[int, bytes]]]


class FirmwareError(Exception):
    pass


def verify_manifest(data: bytes, sig: str, source: str, key: str = RELEASE_KEY) -> dict[str, Any]:
    """The manifest if its signature is the release key's, it says it is from `source` (or one of its FORMER_NAMES),
    and its images are boards `source` may build; raises FirmwareError otherwise."""
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(key)).verify(base64.b64decode(sig.strip()), data)
    except (InvalidSignature, ValueError) as e:
        raise FirmwareError("bad signature") from e
    try:
        m = json.loads(data)
    except ValueError as e:
        raise FirmwareError("manifest is not JSON") from e
    if not isinstance(m, dict) or m.get("schema") != 1:
        raise FirmwareError("unknown manifest schema")
    if m.get("source") != source and m.get("source") not in FORMER_NAMES.get(source, frozenset()):
        raise FirmwareError(f"manifest says it is from {m.get('source')!r}, not {source}")
    allowed = SOURCES.get(source, frozenset())
    images = m.get("images")
    if not isinstance(images, list) or not images or not isinstance(m.get("build"), int):
        raise FirmwareError("manifest has no images or no build number")
    for im in images:
        if not isinstance(im, dict) or im.get("board") not in allowed:
            raise FirmwareError(f"{source} may not publish an image for {im.get('board') if isinstance(im, dict) else im!r}")
        if im.get("variant") not in VARIANTS or not isinstance(im.get("version"), str) or not im["version"]:
            raise FirmwareError("image without a variant or version")
        if not re.fullmatch(r"[0-9a-f]{64}", str(im.get("sha256", ""))) or not isinstance(im.get("size"), int):
            raise FirmwareError("image without a sha256 or size")
    return m


@dataclass(frozen=True)
class Running:
    """What a device's `fw` says about the build."""
    commit: str          # the git hash in it (7-40 hex), "" when there is none (`dev`)
    variant: str         # std or p2only
    release: bool        # could be a CI release build: clean, no test suffix


def parse_fw(fw: str, board: str = "") -> Running:
    """`fw` as the firmware says it: homespeak-hardware's `git describe --tags --long --dirty --always` plus
    `+p2only` or `+<test>` (scripts/git_version.py), e.g. `9a567cc`, `v0.2-14-g9a567cc-dirty+p2only`; the
    ESPHome boards' `<board>-<version>`, e.g. `satellite1-1a2b3c4`, `voice-pe-dev` for a local build."""
    s = (fw or "").strip()
    board = board if board in COMPONENT_BOARDS else board_from_fw(s)
    if board:
        s = s.removeprefix(board + "-")
    base, _, suffix = s.partition("+")
    suffixes = [x for x in suffix.split("+") if x]
    variant = "p2only" if "p2only" in suffixes else "std"
    tests = [x for x in suffixes if x != "p2only"]
    dirty = base.endswith("-dirty")
    base = base.removesuffix("-dirty")
    m = _DESCRIBE.match(base)
    commit = m.group(1) if m else ""
    return Running(commit=commit, variant=variant, release=bool(commit) and not dirty and not tests)


def board_from_fw(fw: str) -> str:
    """The ESPHome board a `fw` names (the longest match: `voice-pe-8mb-...` is not `voice-pe`), else ""."""
    fw = fw or ""
    for board in sorted(COMPONENT_BOARDS, key=len, reverse=True):
        if fw.startswith(board + "-"):
            return board
    return ""


# homespeak-hardware build 38 (17d59a4, its #18): the first screen firmware that draws banners (`show: banner`, 1.12)
# though its hello still says protocol 1.1. Hub.draws_banners asks release_build (D135).
BANNER_BUILD = 38
SCREEN_SOURCE = "TaskTask/homespeak-hardware"
_feed_cache: dict[str, Any] = {"key": None, "releases": {}}


def release_build(fw: str, path: Path | None = None, source: str = SCREEN_SOURCE) -> int | None:
    """The CI build of the release a device's `fw` is, from the feed core keeps (data/firmware/feed.json, its
    manifests checked when core loaded or fetched them); None for a local or test build, or one not in the feed.
    Read again only when the file changes, so the voice engine can ask for every banner."""
    run = parse_fw(fw)
    if not run.release:
        return None
    if path is None:
        from ..paths import data_dir
        path = data_dir() / "firmware" / "feed.json"
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
        if _feed_cache["key"] != key:
            doc = json.loads(path.read_text())
            _feed_cache.update(key=key, releases=(doc.get("releases") or {}) if isinstance(doc, dict) else {})
    except (OSError, ValueError) as e:
        if not isinstance(e, FileNotFoundError):
            log.info("firmware: %s unreadable for a build lookup: %s", path, e)
        return None
    best: int | None = None
    rels = _feed_cache["releases"].get(source)
    for rel in (rels.values() if isinstance(rels, dict) else []):
        m = rel.get("manifest") if isinstance(rel, dict) else None
        if not isinstance(m, dict) or not isinstance(m.get("build"), int):
            continue
        images = m.get("images") if isinstance(m.get("images"), list) else []
        if any(isinstance(im, dict) and im.get("version") == fw for im in images) \
                or str(m.get("commit") or "").startswith(run.commit):
            best = max(best or 0, m["build"])
    return best


class FirmwareFeed:
    """The verified manifests, polled from GitHub, and each device's last-seen firmware. `root` None keeps
    everything in memory and never polls (tests, and a Core made without make_core)."""

    def __init__(self, root: Path | None, fetch: Fetch | None = None, sources: dict[str, frozenset[str]] | None = None,
                 key: str = RELEASE_KEY, clock: Callable[[], float] = time.time):
        self.root = root
        self.sources = dict(SOURCES if sources is None else sources)
        self.key = key
        self.clock = clock
        self._fetch = fetch
        # source -> release id -> {"manifest": {...}, "urls": {file: url}, "tag": str}
        self.releases: dict[str, dict[str, dict[str, Any]]] = {}
        self.compare: dict[str, dict[str, Any]] = {}       # "source base...head" -> {"status", "behind", "at"}
        self.seen: dict[str, dict[str, Any]] = {}          # device id -> {"fw", "board", "variant", "at"}
        self.checked_at = 0.0
        self.error = ""
        self._lock = asyncio.Lock()
        self._lookups: dict[str, asyncio.Task] = {}
        self._load()

    # ------------------------------------------------------------------ persistence
    def _path(self, name: str) -> Path | None:
        return self.root / name if self.root else None

    def _load(self) -> None:
        for name, attr in (("feed.json", None), ("devices.json", "seen")):
            p = self._path(name)
            if not p or not p.exists():
                continue
            try:
                doc = json.loads(p.read_text())
            except (OSError, ValueError) as e:
                log.warning("firmware: %s unreadable (%s); starting it again", p, e)
                continue
            if attr:
                self.seen = {k: v for k, v in doc.items() if isinstance(v, dict)}
            else:
                self.releases = doc.get("releases") or {}
                self.compare = doc.get("compare") or {}
                self.checked_at = float(doc.get("checked_at") or 0)
                # a manifest kept from before is checked again: the file is only a cache
                for source, rels in list(self.releases.items()):
                    if source not in self.sources:       # a source no longer polled, or one that moved
                        del self.releases[source]
                        continue
                    for rid, rel in list(rels.items()):
                        try:
                            verify_manifest(base64.b64decode(rel["raw"]), rel["sig"], source, self.key)
                        except (FirmwareError, KeyError, ValueError):
                            del rels[rid]

    def _save(self, name: str, doc: Any) -> None:
        p = self._path(name)
        if not p:
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=1, sort_keys=True))
        os.replace(tmp, p)

    def _save_feed(self) -> None:
        self._save("feed.json", {"releases": self.releases, "compare": self.compare, "checked_at": self.checked_at})

    # ------------------------------------------------------------------ fetching
    async def _get(self, url: str) -> tuple[int, bytes]:
        if self._fetch is not None:
            return await self._fetch(url)
        import aiohttp
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "homespeak-firmware-feed",
                   "X-GitHub-Api-Version": "2022-11-28"}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30), headers=headers) as s:
            async with s.get(url) as r:
                # read() of a stream returns what has arrived so far, so read to the end (or the limit)
                body = bytearray()
                async for chunk in r.content.iter_chunked(64 * 1024):
                    body += chunk
                    if len(body) > MAX_BODY:
                        raise FirmwareError(f"more than {MAX_BODY} bytes from {url.split('?')[0]}")
                return r.status, bytes(body)

    async def _get_json(self, url: str) -> Any:
        status, body = await self._get(url)
        if status != 200:
            raise FirmwareError(f"GitHub answered {status} for {url.split('?')[0]}")
        try:
            return json.loads(body)
        except ValueError as e:
            raise FirmwareError(f"not JSON from {url.split('?')[0]}") from e

    async def refresh(self) -> None:
        """Poll every source's releases; keep the new ones that verify, drop the ones GitHub no longer has."""
        async with self._lock:
            errors = []
            for source in self.sources:
                try:
                    await self._refresh_source(source)
                except (FirmwareError, OSError, asyncio.TimeoutError) as e:
                    errors.append(f"{source}: {e}")
                    log.warning("firmware: %s: %s", source, e)
                except Exception as e:  # aiohttp's own errors, and anything unexpected: never kill the poller
                    errors.append(f"{source}: {type(e).__name__}")
                    log.warning("firmware: %s: %s", source, e)
            self.checked_at = self.clock()
            self.error = "; ".join(errors)
            self._save_feed()

    async def _refresh_source(self, source: str) -> None:
        rels = await self._get_json(f"{API}/repos/{source}/releases?per_page={RELEASES_PAGE}")
        if not isinstance(rels, list):
            raise FirmwareError("releases is not a list")
        kept = self.releases.get(source, {})
        fresh: dict[str, dict[str, Any]] = {}
        for rel in rels:
            if not isinstance(rel, dict) or rel.get("draft") or not str(rel.get("tag_name", "")).startswith(TAG_PREFIX):
                continue
            rid = str(rel.get("id"))
            if rid in kept:
                fresh[rid] = kept[rid]
                continue
            assets = {a.get("name"): a.get("browser_download_url") for a in rel.get("assets") or []
                      if isinstance(a, dict)}
            if not assets.get("manifest.json") or not assets.get("manifest.json.sig"):
                continue
            try:
                st, raw = await self._get(assets["manifest.json"])
                st2, sig = await self._get(assets["manifest.json.sig"])
                if st != 200 or st2 != 200 or len(raw) > MAX_MANIFEST:
                    raise FirmwareError("could not download the manifest")
                m = verify_manifest(raw, sig.decode(errors="replace"), source, self.key)
                missing = [im["file"] for im in m["images"] if im.get("file") not in assets]
                if missing:
                    raise FirmwareError(f"release lacks {', '.join(missing)}")
            except FirmwareError as e:
                log.warning("firmware: %s %s refused: %s", source, rel.get("tag_name"), e)
                continue
            log.info("firmware: %s %s (build %d, %s)", source, rel.get("tag_name"), m["build"],
                     ", ".join(f"{im['board']}/{im['variant']} {im['version']}" for im in m["images"]))
            fresh[rid] = {"tag": rel.get("tag_name"), "raw": base64.b64encode(raw).decode(),
                          "sig": sig.decode().strip(), "manifest": m,
                          "urls": {im["file"]: assets[im["file"]] for im in m["images"]}}
        self.releases[source] = fresh

    async def run(self, stop: asyncio.Event) -> None:
        """Poll until stopped: at start, then hourly (10 minutes after a failure)."""
        if self.root is None:
            return
        while not stop.is_set():
            await self.refresh()
            try:
                await asyncio.wait_for(stop.wait(), RETRY_S if self.error else POLL_S)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------------ comparing
    def _images(self, board: str, variant: str) -> list[dict[str, Any]]:
        out = []
        for source, rels in self.releases.items():
            if board not in self.sources.get(source, frozenset()):
                continue
            for rel in rels.values():
                m = rel["manifest"]
                if m.get("channel") != CHANNEL:
                    continue
                for im in m["images"]:
                    if im["board"] == board and im["variant"] == variant:
                        out.append({**im, "source": source, "build": m["build"], "commit": m.get("commit", ""),
                                    "built_at": m.get("built_at", ""), "tag": rel.get("tag", ""),
                                    "url": rel["urls"].get(im["file"], ""), "manifest_raw": rel["raw"],
                                    "sig": rel["sig"]})
        return sorted(out, key=lambda i: i["build"])

    async def fetch_image(self, image: dict[str, Any]) -> Path:
        """The image of a verified release, downloaded once into data/firmware/images/<sha256>.bin and checked against
        the signed manifest's size and sha256 (an image that doesn't match is never kept)."""
        if self.root is None:
            raise FirmwareError("no firmware directory")
        sha, size = image["sha256"], int(image["size"])
        path = self.root / "images" / f"{sha}.bin"
        if path.exists():
            data = path.read_bytes()
            if len(data) == size and hashlib.sha256(data).hexdigest() == sha:
                return path
        if not image.get("url"):
            raise FirmwareError("the release has no file for this image")
        status, data = await self._get(image["url"])
        if status != 200:
            raise FirmwareError(f"GitHub answered {status} for the image")
        if len(data) != size or hashlib.sha256(data).hexdigest() != sha:
            raise FirmwareError("the downloaded image doesn't match the signed manifest")
        path.parent.mkdir(parents=True, exist_ok=True)
        for old in sorted(path.parent.glob("*.bin"), key=lambda p: p.stat().st_mtime)[:-5]:
            old.unlink(missing_ok=True)          # the last few images are enough
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        return path

    def newest(self, board: str, variant: str) -> dict[str, Any] | None:
        images = self._images(board, variant)
        return images[-1] if images else None

    def _behind(self, source: str, base: str, head: str) -> dict[str, Any] | None:
        """How many commits `head` (the newest release) is ahead of `base` (what the device runs), from GitHub's
        compare: cached, and None when GitHub can't say (an unpushed commit, rate limit) or hasn't answered yet.
        A lookup runs in the background so the Devices page never waits on GitHub; the next load has it."""
        key = f"{source} {base}...{head}"
        hit = self.compare.get(key)
        if hit and (hit.get("status") or self.clock() - float(hit.get("at") or 0) < COMPARE_RETRY_S):
            return hit if hit.get("status") else None
        if self.root is not None or self._fetch is not None:
            if key not in self._lookups or self._lookups[key].done():
                self._lookups[key] = asyncio.get_running_loop().create_task(self._compare(key, source, base, head))
        return None

    async def settle(self) -> None:
        """Wait for the background compare lookups (tests)."""
        while pending := [t for t in self._lookups.values() if not t.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _compare(self, key: str, source: str, base: str, head: str) -> None:
        """`behind` is the compare's `ahead_by`: how many commits the release has that the device's build lacks."""
        try:
            doc = await self._get_json(f"{API}/repos/{source}/compare/{base}...{head}")
            out = {"status": str(doc.get("status") or ""), "behind": int(doc.get("ahead_by") or 0),
                   "at": self.clock()}
        except Exception as e:  # noqa: BLE001 - a lookup that fails only leaves the count out
            log.info("firmware: compare %s failed: %s", key, e)
            out = {"status": "", "behind": None, "at": self.clock()}
        self.compare[key] = out
        if self.root:
            self._save_feed()

    async def describe(self, board: str, fw: str, variant: str = "") -> dict[str, Any]:
        """Where a device's firmware stands, for the Devices page. `state` is one of
        - `unknown`: no firmware version or no board known;
        - `no_release`: no release yet for this board and variant;
        - `up_to_date`: it runs the newest release (or a build of the same commit);
        - `update_available`: a newer release exists (`behind`: commits behind, when GitHub can tell);
        - `local_build`: a build with local changes, a test build or `dev`; `newest` is still given."""
        board = board or board_from_fw(fw)
        run = parse_fw(fw, board)
        variant = variant if variant in VARIANTS else run.variant
        out: dict[str, Any] = {"running": fw, "board": board, "variant": variant, "newest": None, "behind": None}
        if not fw or not board:
            return {**out, "state": "unknown"}
        newest = self.newest(board, variant)
        if newest is None:
            return {**out, "state": "no_release"}
        out["newest"] = {k: newest[k] for k in ("version", "build", "commit", "built_at", "tag", "source", "size")}
        if fw == newest["version"] or (run.release and newest["commit"].startswith(run.commit)):
            return {**out, "state": "up_to_date"}
        if not run.release:
            return {**out, "state": "local_build"}
        known = [im for im in self._images(board, variant) if im["version"] == fw or im["commit"].startswith(run.commit)]
        if known:
            # a release we know: count releases, and commits when GitHub has them
            out["behind_builds"] = sum(1 for im in self._images(board, variant) if im["build"] > known[-1]["build"])
        cmp = self._behind(newest["source"], run.commit, newest["commit"]) if _HASH.fullmatch(run.commit) else None
        # GitHub's compare of base (the device's commit) ... head (the release): `ahead` means the release has
        # commits the device lacks (ahead_by of them), `behind` that the device is newer than the release, and
        # `diverged` a build from a branch.
        if cmp and cmp["status"] == "identical":
            return {**out, "state": "up_to_date"}
        if cmp and cmp["status"] in ("behind", "diverged"):
            return {**out, "state": "local_build"}
        out["behind"] = cmp["behind"] if cmp and cmp["status"] == "ahead" else None
        return {**out, "state": "update_available"}

    # ------------------------------------------------------------------ devices
    def note_seen(self, device: str, fw: str, board: str, variant: str) -> dict[str, Any]:
        """Remember a live device's firmware (data/firmware/devices.json); returns the record."""
        rec = {"fw": fw, "board": board, "variant": variant}
        old = self.seen.get(device) or {}
        if {k: old.get(k) for k in rec} != rec:
            self.seen[device] = {**rec, "at": self.clock()}
            self._save("devices.json", self.seen)
        return self.seen[device]

    def last_seen(self, device: str) -> dict[str, Any] | None:
        return self.seen.get(device)

    def status(self) -> dict[str, Any]:
        return {"checked_at": self.checked_at or None, "error": self.error, "channel": CHANNEL,
                "sources": {s: len(r) for s, r in self.releases.items()}}
