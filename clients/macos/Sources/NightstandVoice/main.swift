// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import AppKit

// A menu bar app (LSUIElement): no Dock icon, no main window. Everything lives in AppDelegate.
MainActor.assumeIsolated {
    let app = NSApplication.shared
    let delegate = AppDelegate()
    app.delegate = delegate
    app.setActivationPolicy(.accessory)
    app.run()
}
