# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Every tracked source file carries the TaskTask LLC copyright and MIT header (tools/check_headers.py)."""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location("check_headers", Path(__file__).parent.parent / "tools" / "check_headers.py")
check_headers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_headers)


def test_every_source_file_has_the_header():
    assert check_headers.missing() == [], "run: python tools/check_headers.py --fix"


def test_skip_list_names_real_files():
    import fnmatch, subprocess
    files = subprocess.run(["git", "ls-files"], cwd=check_headers.ROOT, capture_output=True, text=True).stdout.split()
    for pat in check_headers.SKIP:
        assert any(fnmatch.fnmatch(f, pat) for f in files), f"stale SKIP entry: {pat}"


def test_header_goes_after_shebang_and_doctype():
    py = check_headers.add_header("x.py", '#!/usr/bin/env python3\n"""Doc."""\n')
    assert py.splitlines()[:3] == ["#!/usr/bin/env python3", "# Copyright (c) 2026 TaskTask LLC",
                                   "# SPDX-License-Identifier: MIT"]
    html = check_headers.add_header("x.html", "<!doctype html>\n<html>\n")
    assert html.splitlines()[1] == "<!-- Copyright (c) 2026 TaskTask LLC -->"
    swift = check_headers.add_header("Package.swift", "// swift-tools-version:5.10\nimport PackageDescription\n")
    assert swift.splitlines()[1] == "// Copyright (c) 2026 TaskTask LLC"
    css = check_headers.add_header("a.css", "body{}\n")
    assert css.startswith("/* Copyright (c) 2026 TaskTask LLC */\n/* SPDX-License-Identifier: MIT */\n")
