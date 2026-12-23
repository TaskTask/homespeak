# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""clients/macos/scripts/make_appcast.py: the Sparkle feed each macos-v* release publishes for the Mac app's updater,
and the Info.plist keys the app reads it with."""
import base64
import importlib.util
import plistlib
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
TOOL = ROOT / "clients" / "macos" / "scripts" / "make_appcast.py"
_spec = importlib.util.spec_from_file_location("make_appcast", TOOL)
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

SPARKLE = "{http://www.andymatuschak.org/xml-namespaces/sparkle}"
SIG = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8gISIjJCUmJygpKissLS4vMDEyMzQ1Njc4OTo7PD0+Pw=="  # 64 bytes
SIGNED = f'sparkle:edSignature="{SIG}" length="123456"\n'
ARGS = ["--version", "0.4.1", "--build", "42", "--repo", "TaskTask/homespeak"]


def render(**kw):
    args = dict(version="0.4.1", build="42", repo="TaskTask/homespeak", signed=SIGNED,
                pub_date="Wed, 23 Dec 2026 12:00:00 GMT")
    args.update(kw)
    return M.render(**args)


def test_one_item_with_everything_sparkle_needs():
    (item,) = ET.fromstring(render()).findall("./channel/item")
    assert item.findtext("title") == "Version 0.4.1"
    assert item.findtext(f"{SPARKLE}version") == "42"
    assert item.findtext(f"{SPARKLE}shortVersionString") == "0.4.1"
    assert item.findtext(f"{SPARKLE}minimumSystemVersion") == "14.0"
    assert item.findtext("pubDate") == "Wed, 23 Dec 2026 12:00:00 GMT"
    assert item.findtext(f"{SPARKLE}releaseNotesLink") == \
        "https://github.com/TaskTask/homespeak/releases/tag/macos-v0.4.1"
    enc = item.find("enclosure")
    assert enc.get("url") == \
        "https://github.com/TaskTask/homespeak/releases/download/macos-v0.4.1/NightstandVoice-0.4.1.zip"
    assert enc.get("length") == "123456"
    assert enc.get(f"{SPARKLE}edSignature") == SIG


@pytest.mark.parametrize("kw", [
    dict(version="v0.4.1"), dict(version="0.4"), dict(version="0.4.1<x>"), dict(version="0.4.1-dev"),
    dict(build="0"), dict(build="4a"), dict(build=""),
    dict(repo="TaskTask/home speak"), dict(repo="../x"),
    dict(signed=""), dict(signed='sparkle:edSignature="not base64!" length="1"'),
    dict(signed=f'sparkle:edSignature="{SIG}" length="0"'),
    dict(signed='sparkle:edSignature="AAAA" length="12"'),          # not 64 bytes
    dict(signed=f'sparkle:edSignature="{SIG}"'),
    dict(signed=f'sparkle:edSignature="{SIG}" length="12" sparkle:edSignature="{SIG}"'),
])
def test_bad_inputs_are_refused(kw):
    with pytest.raises(ValueError):
        render(**kw)


def test_cli_writes_the_feed_from_sign_update_output():
    out = subprocess.run([sys.executable, str(TOOL), *ARGS], input=SIGNED, capture_output=True, text=True,
                         check=True).stdout
    assert ET.fromstring(out).find("./channel/item/enclosure").get(f"{SPARKLE}edSignature") == SIG


def test_cli_bad_input_exits_nonzero_without_output():
    r = subprocess.run([sys.executable, str(TOOL), *ARGS], input="garbage", capture_output=True, text=True)
    assert r.returncode != 0 and r.stdout == ""


def test_info_plist_points_sparkle_at_the_latest_release():
    info = plistlib.loads((ROOT / "clients/macos/Support/Info.plist").read_bytes())
    assert info["SUFeedURL"] == "https://github.com/TaskTask/homespeak/releases/latest/download/appcast.xml"
    assert info["SUEnableAutomaticChecks"] and info["SUAutomaticallyUpdate"] and info["SUVerifyUpdateBeforeExtraction"]
    assert len(base64.b64decode(info["SUPublicEDKey"], validate=True)) == 32      # an Ed25519 public key
