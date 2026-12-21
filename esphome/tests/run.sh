#!/usr/bin/env bash
# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
#
# Builds and runs the host tests of the homespeak component's portable core, with the ArduinoJson version ESPHome
# uses (downloaded once, checked against its SHA-256).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
comp="$here/../components/homespeak"
cache="${HOMESPEAK_TEST_CACHE:-${TMPDIR:-/tmp}/homespeak-esphome-tests}"
mkdir -p "$cache"
ajson="$cache/ArduinoJson.h"
want="ab5fbb8268b846b5f4bc5a5fee11bb2c96f7b8b846f5bef6540afb6a9cc76a5b"   # ArduinoJson v7.4.3 (ESPHome 2026.10)
if [ ! -f "$ajson" ] || [ "$(sha256sum "$ajson" | cut -d' ' -f1)" != "$want" ]; then
  curl -fsSL -o "$ajson.tmp" https://github.com/bblanchon/ArduinoJson/releases/download/v7.4.3/ArduinoJson-v7.4.3.h
  [ "$(sha256sum "$ajson.tmp" | cut -d' ' -f1)" = "$want" ] || { echo "ArduinoJson: hash mismatch" >&2; exit 1; }
  mv "$ajson.tmp" "$ajson"
fi
mkdir -p "$here/fixtures"
if [ "${1:-}" = "--write-fixtures" ]; then export HS_WRITE_FIXTURES=1; fi
# Monocypher (vendored, C) is compiled as C, without -Werror: it isn't ours to change.
"${CC:-gcc}" -O1 -g -fsanitize=address,undefined -c "$comp/monocypher.c" -o "$cache/monocypher.o"
"${CC:-gcc}" -O1 -g -fsanitize=address,undefined -c "$comp/monocypher-ed25519.c" -o "$cache/monocypher-ed25519.o"
"${CXX:-g++}" -std=gnu++20 -DHS_FIXTURES="\"$here/fixtures\"" -O1 -g -Wall -Wextra -Werror -Wno-maybe-uninitialized -fsanitize=address,undefined -fno-sanitize-recover \
  -isystem "$cache" -I "$comp" "$here/test_core.cpp" "$comp"/{wire,pairing,sha256,sounds,mixer,satellite,micgain,fw_offer}.cpp \
  "$cache/monocypher.o" "$cache/monocypher-ed25519.o" -o "$cache/test_core"
"$cache/test_core"
