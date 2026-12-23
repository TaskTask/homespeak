// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import AppKit
import Sparkle

/// Automatic updates from the macos-v* GitHub releases (Sparkle 2), as the ASB Approver app does it.
///
/// Sparkle installs an update only when its zip is signed with the EdDSA key matching `SUPublicEDKey` (Info.plist).
/// Releases are also Developer ID signed and notarized (Sparkle accepts the move from ad hoc because the EdDSA signature
/// still matches); the release workflow EdDSA-signs every published zip
/// and writes the appcast the app reads at `SUFeedURL` (the latest release's appcast.xml). The updater runs only in a
/// release build: one with a public key and a version that is not "-dev" (scripts/bundle.sh without BUILD_NUMBER).
/// Checks are daily and downloads automatic (Info.plist); a downloaded update is installed and the app relaunched as
/// soon as nothing is going on (no turn, no ringing timer or alarm, no sleep sound), because a menu bar app is rarely
/// quit and a relaunch in the middle of the night must not cut off an alarm or the rain.
@MainActor
final class Updater: NSObject, SPUUpdaterDelegate {
    static let shared = Updater()

    private var controller: SPUStandardUpdaterController?

    /// "0.4.1 (42)": the version and build shown in Settings.
    let version: String

    /// Why updates are off, when they are (shown under the disabled button).
    private(set) var disabledReason: String?

    var isEnabled: Bool { controller != nil }

    /// True while a relaunch would interrupt something (AppDelegate sets it from the model's display).
    var isBusy: () -> Bool = { false }

    /// A downloaded update waiting for the app to be idle, and the timer that looks once a minute.
    private var pendingInstall: (() -> Void)?
    private var idleTimer: Timer?

    override init() {
        let info = Bundle.main.infoDictionary ?? [:]
        let short = info["CFBundleShortVersionString"] as? String ?? "?"
        let build = info["CFBundleVersion"] as? String ?? "?"
        version = "\(short) (\(build))"
        super.init()
    }

    func start() {
        guard controller == nil else { return }
        let info = Bundle.main.infoDictionary ?? [:]
        let key = (info["SUPublicEDKey"] as? String ?? "").trimmingCharacters(in: .whitespaces)
        let feed = (info["SUFeedURL"] as? String ?? "").trimmingCharacters(in: .whitespaces)
        let short = info["CFBundleShortVersionString"] as? String ?? ""
        if short.isEmpty || short.hasSuffix("-dev") {
            disabledReason = "A development build does not update itself."
            return
        }
        if key.isEmpty || feed.isEmpty {
            disabledReason = "This build has no update key."
            return
        }
        let c = SPUStandardUpdaterController(startingUpdater: false, updaterDelegate: self, userDriverDelegate: nil)
        do {
            try c.updater.start()
        } catch {
            disabledReason = "The updater did not start: \(error.localizedDescription)"
            return
        }
        controller = c
    }

    /// "Check for Updates…": Sparkle shows its own window, so bring the app forward first.
    func checkForUpdates() {
        guard let controller else { return }
        NSApplication.shared.activate()
        controller.checkForUpdates(nil)
    }

    // An automatically downloaded update would otherwise wait for the app to quit: install it once the app is idle.
    nonisolated func updater(_ updater: SPUUpdater, willInstallUpdateOnQuit item: SUAppcastItem,
                             immediateInstallationBlock immediateInstallHandler: @escaping () -> Void) -> Bool {
        MainActor.assumeIsolated { installWhenIdle(immediateInstallHandler) }
        return true
    }

    private func installWhenIdle(_ install: @escaping () -> Void) {
        idleTimer?.invalidate()
        idleTimer = nil
        if !isBusy() {
            pendingInstall = nil
            install()
            return
        }
        pendingInstall = install
        idleTimer = Timer.scheduledTimer(withTimeInterval: 60, repeats: false) { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self, let pending = self.pendingInstall else { return }
                self.installWhenIdle(pending)
            }
        }
    }
}
