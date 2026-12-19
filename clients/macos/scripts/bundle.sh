#!/usr/bin/env bash
# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
# Build NightstandVoice.app (universal, ad-hoc signed, hardened runtime) and zip it: build/NightstandVoice-<version>.zip
# Run on a Mac with Xcode 16+ from clients/macos (CI: .github/workflows/macos.yml).
set -euo pipefail
cd "$(dirname "$0")/.."
VERSION="$(cat VERSION)"
BUILD="${BUILD_NUMBER:-1}"
ARCHS=(--arch arm64 --arch x86_64)

swift build -c release "${ARCHS[@]}"
BIN="$(swift build -c release "${ARCHS[@]}" --show-bin-path)/NightstandVoice"

APP=build/NightstandVoice.app
rm -rf build
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN" "$APP/Contents/MacOS/NightstandVoice"
sed -e "s/__VERSION__/$VERSION/" -e "s/__BUILD__/$BUILD/" Support/Info.plist > "$APP/Contents/Info.plist"
plutil -lint "$APP/Contents/Info.plist"
printf 'APPL????' > "$APP/Contents/PkgInfo"

# ad-hoc signature ("-"): no Apple account. Gatekeeper will ask once (right-click > Open, or Privacy & Security >
# Open Anyway), and the mic and Keychain prompts come back for each new build.
codesign --force --sign - --options runtime --entitlements Support/NightstandVoice.entitlements --timestamp=none "$APP"
codesign --verify --strict --verbose=2 "$APP"
codesign -d --entitlements - "$APP" | grep -q audio-input
lipo -info "$APP/Contents/MacOS/NightstandVoice"

ditto -c -k --keepParent "$APP" "build/NightstandVoice-$VERSION.zip"
echo "built build/NightstandVoice-$VERSION.zip"
