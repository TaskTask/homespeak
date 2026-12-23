#!/usr/bin/env bash
# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
# Build NightstandVoice.app (universal, hardened runtime, Sparkle embedded; Developer ID signed with SIGN_IDENTITY, else
# ad hoc) and zip it:
# build/NightstandVoice-<version>.zip. Run on a Mac with Xcode 16+ from clients/macos (CI: .github/workflows/macos.yml).
# BUILD_NUMBER (CI: the workflow run number) is CFBundleVersion, which Sparkle compares to decide whether an update is
# newer. Without it the build is <version>-dev, build 1, and never checks for updates.
set -euo pipefail
cd "$(dirname "$0")/.."
VERSION="$(cat VERSION)"
SHORT="$VERSION"
if [ -z "${BUILD_NUMBER:-}" ]; then
  SHORT="$VERSION-dev"
fi
BUILD="${BUILD_NUMBER:-1}"
ARCHS=(--arch arm64 --arch x86_64)

# Only the versions in Package.resolved (Sparkle by revision).
swift build -c release --force-resolved-versions "${ARCHS[@]}"
BIN="$(swift build -c release --force-resolved-versions "${ARCHS[@]}" --show-bin-path)/NightstandVoice"

APP=build/NightstandVoice.app
rm -rf build
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources" "$APP/Contents/Frameworks"
cp "$BIN" "$APP/Contents/MacOS/NightstandVoice"
sed -e "s/__VERSION__/$SHORT/" -e "s/__BUILD__/$BUILD/" Support/Info.plist > "$APP/Contents/Info.plist"
plutil -lint "$APP/Contents/Info.plist"
printf 'APPL????' > "$APP/Contents/PkgInfo"

# Sparkle.framework (the updater, Updater.swift) from the resolved package's xcframework, symlinks kept; the binary
# finds it through @executable_path/../Frameworks.
FW_SRC="$(find .build/artifacts -path '*Sparkle.xcframework/macos-*/Sparkle.framework' -type d -prune | head -n 1)"
test -n "$FW_SRC" || { echo "Sparkle.framework not found under .build/artifacts" >&2; exit 1; }
ditto "$FW_SRC" "$APP/Contents/Frameworks/Sparkle.framework"
install_name_tool -add_rpath @executable_path/../Frameworks "$APP/Contents/MacOS/NightstandVoice"

# Signed inside out, as the ASB Approver app does it: Sparkle's helpers, Sparkle.framework, then the app (no --deep:
# Downloader.xpc keeps its entitlements), all with the hardened runtime. SIGN_IDENTITY is a "Developer ID Application"
# identity (CI's release builds, from SIGN_KEYCHAIN if set; notarized afterwards by the workflow), so the app keeps one
# designated requirement across updates and macOS keeps its mic and Keychain grants. Without it the build is ad-hoc
# signed ("-"): Gatekeeper asks once (right-click > Open) and the mic and Keychain prompts come back for each build.
IDENTITY="${SIGN_IDENTITY:--}"
SIGN=(codesign --force --sign "$IDENTITY" --options runtime)
if [ "$IDENTITY" = "-" ]; then
  SIGN+=(--timestamp=none)
else
  SIGN+=(--timestamp)
fi
if [ -n "${SIGN_KEYCHAIN:-}" ]; then
  SIGN+=(--keychain "$SIGN_KEYCHAIN")
fi
FW="$APP/Contents/Frameworks/Sparkle.framework"
V="$FW/Versions/$(readlink "$FW/Versions/Current")"
if [ -e "$V/XPCServices/Installer.xpc" ]; then "${SIGN[@]}" "$V/XPCServices/Installer.xpc"; fi
if [ -e "$V/XPCServices/Downloader.xpc" ]; then
  "${SIGN[@]}" --preserve-metadata=entitlements "$V/XPCServices/Downloader.xpc"
fi
"${SIGN[@]}" "$V/Autoupdate"
"${SIGN[@]}" "$V/Updater.app"
"${SIGN[@]}" "$FW"
"${SIGN[@]}" --entitlements Support/NightstandVoice.entitlements "$APP"
codesign --verify --deep --strict --verbose=2 "$APP"
codesign -d --entitlements - "$APP" | grep -q audio-input
codesign -dv "$APP" 2>&1 | grep -E '^(Identifier|Authority|TeamIdentifier|Runtime)'
lipo -info "$APP/Contents/MacOS/NightstandVoice"
lipo -info "$V/Sparkle"
otool -L "$APP/Contents/MacOS/NightstandVoice" | grep -q '@rpath/Sparkle.framework'

ditto -c -k --keepParent "$APP" "build/NightstandVoice-$VERSION.zip"
echo "built build/NightstandVoice-$VERSION.zip"
