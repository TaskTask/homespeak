// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import AppKit
import Combine
import NightstandCore
import SwiftUI

/// The menu bar icon and its popover. A left click opens the popover and (by default) starts a turn; a right click
/// only opens it.
final class AppDelegate: NSObject, NSApplicationDelegate {
    private let model = AppModel()
    private var item: NSStatusItem!
    private let popover = NSPopover()
    private var subs: Set<AnyCancellable> = []

    func applicationDidFinishLaunching(_ notification: Notification) {
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        if let b = item.button {
            b.target = self
            b.action = #selector(clicked(_:))
            b.sendAction(on: [.leftMouseUp, .rightMouseUp])
        }
        popover.behavior = .transient
        let host = NSHostingController(rootView: PopoverView(model: model))
        host.sizingOptions = .preferredContentSize       // the popover follows the content's height
        popover.contentViewController = host
        model.$display
            .receive(on: DispatchQueue.main)
            .sink { [weak self] d in self?.updateIcon(d) }
            .store(in: &subs)
        model.start()
        Updater.shared.isBusy = { [weak model] in
            guard let d = model?.display else { return false }
            return d.phase != .idle || d.ringing || d.sound.playing
        }
        Updater.shared.start()
        if !model.hasToken { show() }
    }

    @objc private func clicked(_ sender: NSStatusBarButton) {
        let right = NSApp.currentEvent?.type == .rightMouseUp
        if popover.isShown {
            popover.performClose(sender)
            return
        }
        show()
        if !right && model.prefs.clickToTalk && model.display.link == .connected
            && (model.display.phase == .idle || model.display.ringing) {
            model.talk()
        }
    }

    private func show() {
        guard let b = item.button else { return }
        NSApp.activate()
        popover.show(relativeTo: b.bounds, of: b, preferredEdge: .minY)
    }

    private func updateIcon(_ d: Display) {
        let name: String
        if d.ringing {
            name = "bell.and.waves.left.and.right.fill"
        } else if case .connected = d.link {
            switch d.phase {
            case .idle: name = "waveform"
            case .listening, .followUp, .alert: name = d.micLive ? "mic.fill" : "mic"
            case .thinking: name = "ellipsis.circle"
            case .speaking: name = "speaker.wave.2.fill"
            }
        } else {
            name = "waveform.slash"
        }
        let img = NSImage(systemSymbolName: name, accessibilityDescription: "Nightstand Voice")
        img?.isTemplate = true
        item.button?.image = img
    }
}
