// swift-tools-version:5.10
// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// The voice-mac satellite: a menu bar app that speaks the device protocol (docs/protocol.md).
// NightstandCore is plain Foundation (protocol, framing, mixer, sounds, timers, the satellite state machine) so its
// tests also run on Linux (`docker run swift:6.0 swift test`); NightstandVoice is the AppKit/SwiftUI/AVFoundation
// app around it and only builds on macOS. It updates itself with Sparkle 2 (Updater.swift), a macOS-only dependency,
// whose sign_update tool also signs the release zip in CI.
import PackageDescription

var products: [Product] = [.library(name: "NightstandCore", targets: ["NightstandCore"])]
var dependencies: [Package.Dependency] = []
var targets: [Target] = [
    .target(name: "NightstandCore"),
    .testTarget(name: "NightstandCoreTests", dependencies: ["NightstandCore"]),
]
#if os(macOS)
// Pinned exactly (and by revision in Package.resolved): this code runs in the job that holds the update signing key.
dependencies.append(.package(url: "https://github.com/sparkle-project/Sparkle", exact: "2.11.1"))
products.append(.executable(name: "NightstandVoice", targets: ["NightstandVoice"]))
targets.append(.executableTarget(name: "NightstandVoice",
                                 dependencies: ["NightstandCore", .product(name: "Sparkle", package: "Sparkle")]))
#endif

let package = Package(
    name: "NightstandVoice",
    platforms: [.macOS(.v14)],
    products: products,
    dependencies: dependencies,
    targets: targets
)
