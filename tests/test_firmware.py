# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Firmware releases and out-of-date detection (core/firmware.py, tools/firmware/release.py; docs/plans/
firmware-updates.md steps 1 and 2): the signed manifest, the feed polled from a fake GitHub, and each device's
firmware against the newest release for its board."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

from homespeak.core import firmware as fwmod
from homespeak.core.firmware import FirmwareError, FirmwareFeed, parse_fw, verify_manifest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("fw_release", ROOT / "tools" / "firmware" / "release.py")
release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release)

KEY = Ed25519PrivateKey.generate()
PUB = base64.b64encode(KEY.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()
PEM = KEY.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
SCREEN = "TaskTask/homespeak-hardware"
SCREEN_BEFORE = "rgregg/nightstand-screen"     # its name until 2026-12-20
SAT = "TaskTask/homespeak"


def test_release_key_is_the_same_in_both_places():
    assert release.RELEASE_KEY == fwmod.RELEASE_KEY


def _image(folder: Path, name: str, board: str, variant: str, version: str, extra: bytes = b"") -> None:
    marker = b"" if board in release.COMPONENT_BOARDS else f"NSBOARD={board};NSAPPROLLBACK=1;".encode()
    embedded = version.removeprefix(board + "-").encode()
    (folder / name).write_bytes(b"\xe9" + marker + embedded + extra + bytes(100))
    (folder / f"{name}.json").write_text(json.dumps({"board": board, "variant": variant, "version": version}))


def test_release_script_writes_and_signs_a_manifest(tmp_path, monkeypatch):
    _image(tmp_path, "sunton-4.3-std.bin", "sunton-4.3", "std", "1a2b3c4")
    _image(tmp_path, "sunton-4.3-p2only.bin", "sunton-4.3", "p2only", "1a2b3c4+p2only")
    monkeypatch.setenv("FIRMWARE_SIGNING_KEY", PEM)
    monkeypatch.setattr(release, "RELEASE_KEY", PUB)
    assert release.main([str(tmp_path), "--source", SCREEN, "--build", "7", "--commit", "1a2b3c4" + "0" * 33]) == 0
    raw = (tmp_path / "manifest.json").read_bytes()
    m = verify_manifest(raw, (tmp_path / "manifest.json.sig").read_text(), SCREEN, key=PUB)
    assert m["build"] == 7 and m["channel"] == "main"
    im = {i["variant"]: i for i in m["images"]}
    assert im["p2only"]["version"] == "1a2b3c4+p2only" and im["std"]["app_rollback"] is True
    assert im["std"]["sha256"] == hashlib.sha256((tmp_path / "sunton-4.3-std.bin").read_bytes()).hexdigest()


def test_release_script_refuses_a_wrong_key_and_bad_images(tmp_path, monkeypatch):
    _image(tmp_path, "s.bin", "sunton-4.3", "std", "1a2b3c4")
    monkeypatch.setenv("FIRMWARE_SIGNING_KEY", PEM)
    with pytest.raises(Exception):     # the real release key isn't the test key: refused before writing
        release.main([str(tmp_path), "--source", SCREEN, "--build", "1", "--commit", "x"])
    assert not (tmp_path / "manifest.json").exists()
    for version in ("1a2b3c4-dirty", "dev"):
        _image(tmp_path, "s.bin", "sunton-4.3", "std", version)
        with pytest.raises(SystemExit, match="not a clean release"):
            release.build_manifest(tmp_path, SCREEN, "main", 1, "x")
    _image(tmp_path, "s.bin", "sunton-4.3", "std", "1a2b3c4")
    (tmp_path / "s.bin").write_bytes(b"no marker 1a2b3c4")
    with pytest.raises(SystemExit, match="marker"):
        release.build_manifest(tmp_path, SCREEN, "main", 1, "x")


def test_release_script_test_key_signs_without_the_secret(tmp_path, monkeypatch):
    _image(tmp_path, "satellite1-std.bin", "satellite1", "std", "satellite1-1a2b3c4")
    monkeypatch.delenv("FIRMWARE_SIGNING_KEY", raising=False)
    assert release.main([str(tmp_path), "--source", SAT, "--build", "3", "--commit", "x", "--test-key"]) == 0
    raw = (tmp_path / "manifest.json").read_bytes()
    with pytest.raises(FirmwareError, match="signature"):      # a throwaway key: never trusted
        verify_manifest(raw, (tmp_path / "manifest.json.sig").read_text(), SAT)
    assert "app_rollback" not in json.loads(raw)["images"][0]


def _manifest(source: str, build: int, commit: str, images: list[tuple[str, str, str]], channel: str = "main"):
    return {"schema": 1, "source": source, "channel": channel, "build": build, "commit": commit,
            "built_at": "2026-12-19T20:00:00Z",
            "images": [{"board": b, "variant": v, "version": ver, "file": f"{b}-{v}.bin", "size": 1000,
                        "sha256": "ab" * 32} for b, v, ver in images]}


def _signed(m: dict, key=KEY) -> tuple[bytes, bytes]:
    raw = json.dumps(m).encode()
    return raw, base64.b64encode(key.sign(raw))


def test_verify_refuses_forgeries():
    m = _manifest(SCREEN, 3, "c" * 40, [("sunton-4.3", "std", "ccccccc")])
    raw, sig = _signed(m)
    assert verify_manifest(raw, sig.decode(), SCREEN, key=PUB)["build"] == 3
    with pytest.raises(FirmwareError, match="signature"):
        verify_manifest(raw + b" ", sig.decode(), SCREEN, key=PUB)
    with pytest.raises(FirmwareError, match="signature"):
        verify_manifest(*[x if i == 0 else x.decode() for i, x in enumerate(_signed(m, Ed25519PrivateKey.generate()))],
                        SCREEN, key=PUB)
    with pytest.raises(FirmwareError, match="not TaskTask/homespeak"):   # signed, but published in the wrong repo
        verify_manifest(raw, sig.decode(), SAT, key=PUB)
    raw2, sig2 = _signed(_manifest(SAT, 3, "c" * 40, [("sunton-4.3", "std", "ccccccc")]))
    with pytest.raises(FirmwareError, match="may not publish"):           # a repo may only build its own boards
        verify_manifest(raw2, sig2.decode(), SAT, key=PUB)


def test_verify_takes_a_release_from_before_the_repo_moved():
    raw, sig = _signed(_manifest(SCREEN_BEFORE, 4, "c" * 40, [("sunton-4.3", "std", "ccccccc")]))
    assert verify_manifest(raw, sig.decode(), SCREEN, key=PUB)["build"] == 4      # fetched via the new name
    with pytest.raises(FirmwareError, match="not TaskTask/homespeak"):             # the old name is only SCREEN's
        verify_manifest(raw, sig.decode(), SAT, key=PUB)
    with pytest.raises(FirmwareError, match="may not publish"):                    # and buys no other boards
        raw2, sig2 = _signed(_manifest(SCREEN_BEFORE, 4, "c" * 40, [("satellite1", "std", "satellite1-ccccccc")]))
        verify_manifest(raw2, sig2.decode(), SCREEN, key=PUB)


def test_cache_drops_a_source_no_longer_polled(tmp_path):
    raw, sig = _signed(_manifest(SCREEN_BEFORE, 4, "c" * 40, [("sunton-4.3", "std", "ccccccc")]))
    rel = {"raw": base64.b64encode(raw).decode(), "sig": sig.decode(), "manifest": json.loads(raw), "urls": {},
           "tag": "firmware-4-1"}
    (tmp_path / "feed.json").write_text(json.dumps({"releases": {SCREEN_BEFORE: {"1": rel}, SCREEN: {"1": rel}}}))
    feed = FirmwareFeed(tmp_path, key=PUB)
    assert set(feed.releases) == {SCREEN} and set(feed.releases[SCREEN]) == {"1"}


@pytest.mark.parametrize("fw,board,commit,variant,rel", [
    ("9a567cc", "", "9a567cc", "std", True),
    ("v0.2-14-g9a567cc-dirty+p2only", "", "9a567cc", "p2only", False),
    ("9a567cc+p2only", "", "9a567cc", "p2only", True),
    ("9a567cc+never-healthy", "", "9a567cc", "std", False),
    ("satellite1-dev", "", "", "std", False),
    ("satellite1-1a2b3c4", "satellite1", "1a2b3c4", "std", True),
    ("voice-pe-dev", "", "", "std", False),
    ("voice-pe-1a2b3c4", "voice-pe", "1a2b3c4", "std", True),
    ("voice-pe-1a2b3c4", "", "1a2b3c4", "std", True),
    ("voice-pe-8mb-1a2b3c4", "voice-pe-8mb", "1a2b3c4", "std", True),
    ("voice-pe-8mb-1a2b3c4", "", "1a2b3c4", "std", True),
    ("", "", "", "std", False),
])
def test_parse_fw(fw, board, commit, variant, rel):
    r = parse_fw(fw, board)
    assert (r.commit, r.variant, r.release) == (commit, variant, rel)


@pytest.mark.parametrize("fw,board", [
    ("satellite1-1a2b3c4", "satellite1"),
    ("voice-pe-1a2b3c4", "voice-pe"),
    ("voice-pe-8mb-1a2b3c4", "voice-pe-8mb"),   # the longest match, not voice-pe
    ("voice-pe-8mb-dev", "voice-pe-8mb"),
    ("9a567cc", ""),
    ("", ""),
])
def test_board_from_fw(fw, board):
    assert fwmod.board_from_fw(fw) == board


def test_the_component_boards_are_the_same_everywhere():
    assert release.COMPONENT_BOARDS == fwmod.COMPONENT_BOARDS
    assert set(fwmod.COMPONENT_BOARDS) == set(fwmod.SOURCES[SAT])
    init = (Path(__file__).resolve().parents[1] / "esphome" / "components" / "homespeak" / "__init__.py").read_text()
    for board in fwmod.COMPONENT_BOARDS:
        assert f'"{board}":' in init


def test_the_release_script_takes_voice_pe_images(tmp_path, monkeypatch):
    _image(tmp_path, "voice-pe-std.bin", "voice-pe", "std", "voice-pe-1a2b3c4")
    _image(tmp_path, "voice-pe-8mb-std.bin", "voice-pe-8mb", "std", "voice-pe-8mb-1a2b3c4")
    monkeypatch.setenv("FIRMWARE_SIGNING_KEY", PEM)
    monkeypatch.setattr(release, "RELEASE_KEY", PUB)
    assert release.main([str(tmp_path), "--source", SAT, "--build", "7", "--commit", "1a2b3c4" + "0" * 33]) == 0
    m = json.loads((tmp_path / "manifest.json").read_text())
    assert {(i["board"], i["version"]) for i in m["images"]} == {
        ("voice-pe", "voice-pe-1a2b3c4"), ("voice-pe-8mb", "voice-pe-8mb-1a2b3c4")}


class FakeGitHub:
    def __init__(self):
        self.releases: dict[str, list] = {SCREEN: [], SAT: []}
        self.files: dict[str, bytes] = {}
        self.compare: dict[str, dict] = {}
        self.calls: list[str] = []

    def publish(self, source: str, rid: int, m: dict, key=KEY, sig: bytes | None = None, drop: str = "") -> None:
        raw, good = _signed(m, key)
        base = f"https://dl/{source}/{rid}/"
        self.files[base + "manifest.json"] = raw
        self.files[base + "manifest.json.sig"] = sig if sig is not None else good
        names = ["manifest.json", "manifest.json.sig"] + [im["file"] for im in m["images"] if im["file"] != drop]
        self.releases[source].insert(0, {"id": rid, "tag_name": f"firmware-{m['build']}-1", "draft": False,
                                         "assets": [{"name": n, "browser_download_url": base + n} for n in names]})

    async def fetch(self, url: str) -> tuple[int, bytes]:
        self.calls.append(url)
        for source in self.releases:
            if url.startswith(f"{fwmod.API}/repos/{source}/releases"):
                return 200, json.dumps(self.releases[source]).encode()
            if url.startswith(f"{fwmod.API}/repos/{source}/compare/"):
                spec = url.rsplit("/", 1)[1]
                if spec in self.compare:
                    return 200, json.dumps(self.compare[spec]).encode()
                return 404, b"{}"
        if url in self.files:
            return 200, self.files[url]
        return 404, b""


@pytest.fixture
def gh():
    g = FakeGitHub()
    g.publish(SCREEN, 101, _manifest(SCREEN, 10, "1a2b3c4" + "0" * 33,
                                     [("sunton-4.3", "std", "1a2b3c4"), ("sunton-4.3", "p2only", "1a2b3c4+p2only"),
                                      ("crowpanel-7", "std", "1a2b3c4")]))
    g.publish(SAT, 201, _manifest(SAT, 4, "5e6f7a8" + "0" * 33, [("satellite1", "std", "satellite1-5e6f7a8")]))
    return g


async def test_feed_keeps_only_verified_releases_and_says_where_devices_stand(tmp_path, gh):
    # a forged release, one signed by another key, one missing an image it names, a test channel build
    gh.publish(SCREEN, 102, _manifest(SCREEN, 11, "f" * 40, [("sunton-4.3", "std", "fffffff")]), sig=b"AAAA")
    gh.publish(SCREEN, 103, _manifest(SCREEN, 12, "e" * 40, [("sunton-4.3", "std", "eeeeeee")]),
               key=Ed25519PrivateKey.generate())
    gh.publish(SCREEN, 104, _manifest(SCREEN, 13, "d" * 40, [("sunton-4.3", "std", "ddddddd")]), drop="sunton-4.3-std.bin")
    gh.publish(SCREEN, 105, _manifest(SCREEN, 14, "b" * 40, [("sunton-4.3", "std", "bbbbbbb")], channel="test"))
    feed = FirmwareFeed(tmp_path, fetch=gh.fetch, key=PUB)
    await feed.refresh()
    assert feed.error == "" and set(feed.releases[SCREEN]) == {"101", "105"}
    assert feed.newest("sunton-4.3", "std")["version"] == "1a2b3c4"        # the test channel build isn't offered
    assert feed.newest("waveshare-7b", "std") is None

    st = await feed.describe("sunton-4.3", "1a2b3c4")
    assert st["state"] == "up_to_date"
    assert (await feed.describe("sunton-4.3", "1a2b3c4+p2only"))["state"] == "up_to_date"
    assert (await feed.describe("sunton-4.3", "v0.1-3-g1a2b3c4"))["state"] == "up_to_date"   # same commit
    gh.compare["9a567cc..." + "1a2b3c4" + "0" * 33] = {"status": "ahead", "ahead_by": 12}
    st = await feed.describe("sunton-4.3", "9a567cc")
    assert st["state"] == "update_available" and st["behind"] is None       # the page doesn't wait on GitHub
    await feed.settle()
    st = await feed.describe("sunton-4.3", "9a567cc")
    assert st["state"] == "update_available" and st["behind"] == 12 and st["newest"]["build"] == 10
    n = len(gh.calls)
    await feed.describe("sunton-4.3", "9a567cc")
    assert len(gh.calls) == n                                                # the compare is cached
    await feed.describe("sunton-4.3", "7777777")
    await feed.settle()
    st = await feed.describe("sunton-4.3", "7777777")                         # GitHub can't place it
    assert st["state"] == "update_available" and st["behind"] is None
    assert (await feed.describe("sunton-4.3", "9a567cc-dirty"))["state"] == "local_build"
    # newer than the release (GitHub: the release is behind it), or a branch build: not offered as an update
    for commit, status in (("abcdef0", "behind"), ("bcdef01", "diverged")):
        gh.compare[commit + "..." + "1a2b3c4" + "0" * 33] = {"status": status, "ahead_by": 2, "behind_by": 5}
        await feed.describe("sunton-4.3", commit)
        await feed.settle()
        assert (await feed.describe("sunton-4.3", commit))["state"] == "local_build"
    assert (await feed.describe("waveshare-7b", "9a567cc"))["state"] == "no_release"
    assert (await feed.describe("", "9a567cc"))["state"] == "unknown"
    assert (await feed.describe("", "satellite1-dev"))["state"] == "local_build"   # board from the fw prefix
    assert (await feed.describe("satellite1", "satellite1-5e6f7a8"))["state"] == "up_to_date"

    # kept across a restart, and checked again on load
    again = FirmwareFeed(tmp_path, fetch=gh.fetch, key=PUB)
    assert again.newest("crowpanel-7", "std")["version"] == "1a2b3c4"
    other = FirmwareFeed(tmp_path, fetch=gh.fetch, key=base64.b64encode(bytes(32)).decode())
    assert other.newest("crowpanel-7", "std") is None


async def test_a_newer_release_counts_releases_behind(tmp_path, gh):
    gh.publish(SCREEN, 106, _manifest(SCREEN, 20, "2b3c4d5" + "0" * 33, [("sunton-4.3", "std", "2b3c4d5")]))
    feed = FirmwareFeed(tmp_path, fetch=gh.fetch, key=PUB)
    await feed.refresh()
    st = await feed.describe("sunton-4.3", "1a2b3c4")
    assert st["state"] == "update_available" and st["behind_builds"] == 1 and st["newest"]["version"] == "2b3c4d5"
    gh.releases[SCREEN] = [r for r in gh.releases[SCREEN] if r["id"] != 106]    # deleted on GitHub: gone here too
    await feed.refresh()
    assert (await feed.describe("sunton-4.3", "1a2b3c4"))["state"] == "up_to_date"


async def test_a_failed_poll_keeps_what_it_had(tmp_path, gh):
    feed = FirmwareFeed(tmp_path, fetch=gh.fetch, key=PUB)
    await feed.refresh()

    async def down(url):
        return 503, b""
    feed._fetch = down
    await feed.refresh()
    assert "503" in feed.error and feed.newest("sunton-4.3", "std") is not None


def test_last_seen_firmware_is_remembered(tmp_path):
    t = [100.0]
    feed = FirmwareFeed(tmp_path, clock=lambda: t[0])
    feed.note_seen("voice_dev", "9a567cc", "sunton-4.3", "std")
    t[0] = 200.0
    assert feed.note_seen("voice_dev", "9a567cc", "sunton-4.3", "std")["at"] == 100.0   # unchanged: not rewritten
    assert FirmwareFeed(tmp_path).last_seen("voice_dev")["fw"] == "9a567cc"
    assert FirmwareFeed(None).last_seen("voice_dev") is None


async def test_the_devices_page_gets_each_devices_firmware(tmp_path, gh):
    from homespeak.core.auth import Sessions
    from homespeak.core.secretstore import Secrets
    from homespeak.core.store import Store
    from homespeak.core.web import Core
    feed = FirmwareFeed(tmp_path / "fw", fetch=gh.fetch, key=PUB)
    await feed.refresh()
    gh.compare["9a567cc..." + "1a2b3c4" + "0" * 33] = {"status": "ahead", "ahead_by": 3}
    await feed.describe("sunton-4.3", "9a567cc")
    await feed.settle()
    secrets = Secrets(tmp_path / "secrets.yaml", env={"ADMIN_PASSWORD": "pw"})
    core = Core(Store(tmp_path / "config"), secrets, Sessions(tmp_path / "key", lambda: "pw"), firmware=feed)
    screen = {"id": "voice_dev", "voice": {"enabled": True, "fw": "9a567cc"},
              "display": {"enabled": True, "firmware": "9a567cc", "reported_board": "sunton-4.3", "board": "sunton-4.3"}}
    out = (await core._with_firmware(screen))["firmware"]
    assert out["state"] == "update_available" and out["behind"] == 3 and out["live"] and out["updates"] == "off"
    sat = {"id": "satellite1-d1b804", "voice": {"enabled": True, "fw": "satellite1-5e6f7a8", "board": "satellite1",
                                               "variant": "std"}, "display": {"enabled": False}}
    assert (await core._with_firmware(sat))["firmware"]["state"] == "up_to_date"
    # offline now: what it last ran
    off = {"id": "voice_dev", "voice": {"enabled": True, "fw": ""}, "display": {"enabled": True, "firmware": ""}}
    out = (await core._with_firmware(off))["firmware"]
    assert out["running"] == "9a567cc" and not out["live"] and out["seen_at"]
    # a core made without a feed has nothing to say and never polls
    bare = Core(Store(tmp_path / "config"), secrets, Sessions(tmp_path / "key", lambda: "pw"))
    assert (await bare._with_firmware(screen))["firmware"]["state"] == "no_release"


async def test_firmware_is_remembered_without_the_page_open(tmp_path, monkeypatch):
    from homespeak.core.auth import Sessions
    from homespeak.core.secretstore import Secrets
    from homespeak.core.store import Store
    from homespeak.core.web import Core
    feed = FirmwareFeed(tmp_path / "fw")
    core = Core(Store(tmp_path / "config"), Secrets(tmp_path / "s.yaml", env={}),
                Sessions(tmp_path / "key", lambda: "pw"), firmware=feed)
    row = {"id": "satellite1-d1b804", "voice": {"enabled": True, "id": "satellite1-d1b804"},
           "display": {"enabled": False}}
    monkeypatch.setattr(core.store, "logical_devices", lambda: [row])

    async def voice():
        return {"devices": {"satellite1-d1b804": {"connected": True, "fw": "satellite1-5e6f7a8", "board": "satellite1",
                                                  "variant": "std"}}}

    async def screens():
        return None
    monkeypatch.setattr(core, "voice_status", voice)
    monkeypatch.setattr(core, "screens_status", screens)
    await core.note_firmware()
    assert FirmwareFeed(tmp_path / "fw").last_seen("satellite1-d1b804")["fw"] == "satellite1-5e6f7a8"


async def test_the_real_fetch_reads_the_whole_body(tmp_path, aiohttp_server):
    """A compare is about 1 MB; one read() of the stream gives only what has arrived (the bug the live check hit)."""
    from aiohttp import web
    big = b"x" * (2 * 1024 * 1024 + 17)
    app = web.Application()
    app.router.add_get("/big", lambda r: web.Response(body=big))
    app.router.add_get("/huge", lambda r: web.Response(body=b"y" * (fwmod.MAX_BODY + 1)))
    srv = await aiohttp_server(app)
    feed = FirmwareFeed(tmp_path)
    assert await feed._get(str(srv.make_url("/big"))) == (200, big)
    with pytest.raises(FirmwareError, match="more than"):
        await feed._get(str(srv.make_url("/huge")))


def test_the_hardware_repo_may_publish_the_raspberry_pi_screen():
    # The Pi screen app's image (homespeak-hardware src/linux) is the program itself, under its own board.
    m = _manifest(SCREEN, 5, "d" * 40, [("waveshare-7b", "std", "ddddddd"), ("rpi-hdmi-1024x600", "std", "ddddddd")])
    raw, sig = _signed(m)
    assert [im["board"] for im in verify_manifest(raw, sig.decode(), SCREEN, key=PUB)["images"]] == \
        ["waveshare-7b", "rpi-hdmi-1024x600"]
