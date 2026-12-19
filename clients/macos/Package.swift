// swift-tools-version:5.10
// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// The voice-mac satellite: a menu bar app that speaks the device protocol (docs/protocol.md).
// NightstandCore is plain Foundation (protocol, framing, mixer, sounds, timers, the satellite state machine) so its
// tests also run on Linux (`docker run swift:6.0 swift test`); NightstandVoice is the AppKit/SwiftUI/AVFoundation
// app around it and only builds on macOS.
import PackageDescription

var products: [Product] = [.library(name: "NightstandCore", targets: ["NightstandCore"])]
var targets: [Target] = [
    .target(name: "NightstandCore"),
    .testTarget(name: "NightstandCoreTests", dependencies: ["NightstandCore"]),
]
#if os(macOS)
products.append(.executable(name: "NightstandVoice", targets: ["NightstandVoice"]))
targets.append(.executableTarget(name: "NightstandVoice", dependencies: ["NightstandCore"]))
#endif

let package = Package(
    name: "NightstandVoice",
    platforms: [.macOS(.v14)],
    products: products,
    targets: targets
)
