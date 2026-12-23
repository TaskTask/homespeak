// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import AppKit
import NightstandCore
import SwiftUI

/// What the nightstand screen shows, small: connection, the talk button and mic level, what was heard, the reply,
/// refusals, timers and alarms (stop, snooze), and the sleep sound with its timer.
struct PopoverView: View {
    @ObservedObject var model: AppModel
    @State private var showSettings = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            header
            Divider()
            if showSettings || !model.hasToken || model.prefs.needsSetup {
                SettingsView(model: model, done: { showSettings = false })
            } else {
                main
            }
        }
        .padding(14)
        .frame(width: 340)
    }

    private var d: Display { model.display }

    private var header: some View {
        HStack(spacing: 8) {
            Circle().fill(linkColor).frame(width: 8, height: 8)
            Text(linkText).font(.callout).foregroundStyle(.secondary).lineLimit(2)
            Spacer()
            Button { showSettings.toggle() } label: { Image(systemName: "gearshape") }
                .buttonStyle(.borderless).help("Settings")
            Button { NSApp.terminate(nil) } label: { Image(systemName: "power") }
                .buttonStyle(.borderless).help("Quit")
        }
    }

    private var linkColor: Color {
        switch d.link {
        case .connected: return .green
        case .connecting: return .yellow
        case .disconnected: return .red
        }
    }

    private var linkText: String {
        switch d.link {
        case .connected: return "\(model.prefs.deviceName) · connected"
        case .connecting: return "Connecting to \(model.prefs.server)…"
        case let .disconnected(why): return "Offline" + (why.map { ": \($0)" } ?? "")
        }
    }

    @ViewBuilder private var main: some View {
        talkRow
        if let p = model.audioProblem {
            Label(p, systemImage: "mic.slash").font(.callout).foregroundStyle(.orange)
        }
        if !d.heard.isEmpty {
            Text(d.heard)
                .font(.body).italic(!d.heardFinal).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
        if let r = d.refused {
            Label(r, systemImage: "lock.shield")
                .font(.callout).foregroundStyle(.orange)
                .fixedSize(horizontal: false, vertical: true)
        }
        if !d.reply.isEmpty {
            Text(d.reply).font(.body).fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
        }
        if let n = d.notice {
            Text(n).font(.caption).foregroundStyle(.secondary)
        }
        TimelineView(.periodic(from: .now, by: 1)) { _ in
            VStack(alignment: .leading, spacing: 8) {
                timers
                sound
            }
        }
        Text(hint).font(.caption2).foregroundStyle(.tertiary)
    }

    private var talkRow: some View {
        HStack(spacing: 10) {
            Button(action: model.talk) {
                Label(talkTitle, systemImage: d.micLive ? "mic.fill" : "mic")
                    .frame(minWidth: 110)
            }
            .controlSize(.large)
            .keyboardShortcut(.defaultAction)
            .disabled(d.link != .connected)
            if d.phase != .idle && !d.alertTurn {
                Button("Cancel", action: model.cancel).controlSize(.large)
            }
            VStack(alignment: .leading, spacing: 3) {
                Text(phaseText).font(.caption).foregroundStyle(.secondary)
                LevelBar(db: d.micLive ? d.level : -120)
            }
        }
    }

    private var talkTitle: String {
        if d.ringing { return "Stop" }
        switch d.phase {
        case .idle: return "Talk"
        case .listening, .followUp: return d.micLive ? "Done" : "Talk"
        case .thinking, .speaking: return "Stop"
        case .alert: return "Talk"
        }
    }

    private var phaseText: String {
        switch d.phase {
        case .idle: return "Idle"
        case .listening: return d.alertTurn ? "Say “stop” or “snooze”" : "Listening"
        case .thinking: return "Thinking"
        case .speaking: return "Speaking"
        case .followUp: return "Listening for a follow-up"
        case .alert: return "Say “stop” or “snooze”"
        }
    }

    private var hint: String {
        let key = model.prefs.hotkey
        guard key != .none else { return "Click the menu bar icon or Talk to start." }
        return model.prefs.talkMode == .pushToTalk ? "Hold \(key.label) to talk." : "Press \(key.label) to talk, again to stop."
    }

    @ViewBuilder private var timers: some View {
        let rows = TimerDisplay.rows(d.timers, serverNow: model.serverNow, rang: d.rang)
        if !rows.isEmpty {
            VStack(alignment: .leading, spacing: 6) {
                ForEach(rows) { r in
                    HStack {
                        Image(systemName: r.isAlarm ? "alarm" : "timer")
                            .foregroundStyle(r.ringing ? Color.orange : Color.secondary)
                        Text(r.title)
                        Spacer()
                        Text(r.detail).monospacedDigit().foregroundStyle(r.ringing ? Color.orange : Color.primary)
                        if r.ringing && d.rang.contains(r.id) {
                            Button("Stop") { model.stopRinging(r.id) }.controlSize(.small)
                        }
                    }
                }
                if d.alarmRinging {
                    HStack {
                        Spacer()
                        Button("Snooze 9 min", action: model.snooze).controlSize(.small)
                    }
                }
            }
        }
    }

    @ViewBuilder private var sound: some View {
        if d.sound.playing, let name = d.soundName(d.sound.sound) {
            HStack {
                Image(systemName: "moon.zzz").foregroundStyle(.secondary)
                Text(TimerDisplay.soundLine(name: name, endsAtLocal: d.sound.endsAt, now: Date().timeIntervalSince1970))
                    .monospacedDigit()
                Spacer()
                Text("vol \(d.sound.volume)").font(.caption).foregroundStyle(.secondary)
                Button("Stop", action: model.stopSound).controlSize(.small)
            }
        }
    }
}

/// Mic level, -60...0 dBFS.
struct LevelBar: View {
    var db: Double

    var body: some View {
        GeometryReader { g in
            ZStack(alignment: .leading) {
                Capsule().fill(Color.secondary.opacity(0.2))
                Capsule().fill(Color.accentColor)
                    .frame(width: g.size.width * max(0, min(1, (db + 60) / 60)))
            }
        }
        .frame(height: 5)
        .animation(.linear(duration: 0.1), value: db)
    }
}

struct SettingsView: View {
    @ObservedObject var model: AppModel
    var done: () -> Void
    @State private var p = Prefs.load()
    @State private var token = ""
    @State private var advanced = false

    var body: some View {
        PairSection(model: model)
        Divider()
        DisclosureGroup("Advanced: server, pin and token by hand", isExpanded: $advanced) {
            Form {
                TextField("Server", text: $p.server, prompt: Text(exampleServer))
                TextField("Certificate pin", text: $p.tlsPin, prompt: Text("for wss://: sha256 from voice-server tls"))
                    .disabled(!p.isTLS)
                Toggle("Allow plain ws:// (unencrypted)", isOn: $p.allowPlain)
                SecureField("Device token", text: $token,
                            prompt: Text(model.hasToken ? "saved in the Keychain" : "voice-server token \(legacyDeviceName)"))
            }
            .formStyle(.columns)
            Text("A typed-in token is the device \(legacyDeviceName)'s; pairing doesn't need one.")
                .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
        .font(.callout)
        Form {
            Picker("Hotkey", selection: $p.hotkey) {
                ForEach(HotkeyChoice.allCases) { Text($0.label).tag($0) }
            }
            Picker("Hotkey mode", selection: $p.talkMode) {
                Text("Push to talk").tag(TalkMode.pushToTalk)
                Text("Press to toggle").tag(TalkMode.toggle)
            }
            Toggle("Clicking the icon starts talking", isOn: $p.clickToTalk)
            Toggle("Echo cancellation (voice processing)", isOn: $p.voiceProcessing)
        }
        .formStyle(.columns)
        .onChange(of: model.prefs) { _, new in p = new }      // pairing saved a new server and pin
        Text(model.hasToken
             ? "This Mac is the device \(model.prefs.deviceName). Its token is in the Keychain, never in a file or a log."
             : "Not paired yet.")
            .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        HStack {
            if model.hasToken {
                Button("Forget token", role: .destructive) { model.forgetToken() }
            }
            Spacer()
            Button("Cancel", action: done).disabled(!model.hasToken || model.prefs.needsSetup)
            Button("Save") {
                model.apply(p, token: token)
                token = ""
                if model.hasToken && !model.prefs.needsSetup { done() }
            }
            .keyboardShortcut(.defaultAction)
            .disabled(!model.hasToken && token.isEmpty)
        }
        .onAppear { advanced = model.hasToken && !model.prefs.paired }      // a typed-in setup from before 0.4
        Divider()
        UpdatesRow()
    }
}

/// The app's version and Check for Updates… (Updater.swift); a build that can't update says why.
struct UpdatesRow: View {
    private let updater = Updater.shared

    var body: some View {
        HStack {
            Text(verbatim: "Version \(updater.version)").font(.caption).foregroundStyle(.secondary)
            Spacer()
            Button("Check for Updates…") { updater.checkForUpdates() }
                .controlSize(.small)
                .disabled(!updater.isEnabled)
                .help(updater.disabledReason ?? "Look for a newer Nightstand Voice now")
        }
        if let why = updater.disabledReason {
            Text(why).font(.caption).foregroundStyle(.secondary)
        }
    }
}

/// Pair with Homespeak (#38): the servers found on the network, or a typed-in address (the server's mDNS advert
/// may be off), then the code to approve on the Devices page beside Homespeak's short pin.
struct PairSection: View {
    @ObservedObject var model: AppModel
    @State private var address = ""
    @State private var pin = ""
    @State private var problem: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(model.prefs.paired ? "Pair again" : "Pair with Homespeak").font(.headline)
            if let st = model.pairState {
                status(st)
            } else {
                chooser
            }
        }
        .onAppear { model.startBrowsing() }
        .onDisappear {
            model.stopBrowsing()
            if case .paired = model.pairState { model.cancelPairing() }     // seen: don't show it again
        }
    }

    @ViewBuilder private var chooser: some View {
        if model.servers.isEmpty {
            Text(model.browseProblem ?? "Looking on this network… If nothing shows up, the server's advert may be off: "
                 + "type its address below.")
                .font(.caption).foregroundStyle(model.browseProblem == nil ? Color.secondary : Color.orange)
                .fixedSize(horizontal: false, vertical: true)
        }
        ForEach(model.servers) { s in
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text(s.name)
                    Text("\(s.host):\(s.port) · pin \(Pairing.prettyShort(s.pin))")
                        .font(.caption.monospaced()).foregroundStyle(.secondary)
                }
                Spacer()
                Button("Pair") { model.pair(s) }
            }
        }
        HStack {
            TextField("Address", text: $address, prompt: Text("homespeak.lan or 192.168.1.20"))
            TextField("Pin", text: $pin, prompt: Text("pin (optional)")).frame(width: 110)
            Button("Pair") {
                do {
                    model.pair(try ServerChoice.typed(address, pin: pin))
                    problem = nil
                } catch {
                    problem = "\(error)"
                }
            }
            .disabled(address.trimmingCharacters(in: .whitespaces).isEmpty)
        }
        if let problem {
            Text(problem).font(.caption).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
        }
    }

    @ViewBuilder private func status(_ st: PairSession.State) -> some View {
        switch st {
        case .connecting:
            HStack {
                ProgressView().controlSize(.small)
                Text("Connecting to \(model.pairingWith?.server ?? "the server")…").font(.callout)
                Spacer()
                Button("Cancel", action: model.cancelPairing)
            }
        case let .waiting(code, shortPin, _):
            Text(Pairing.prettyCode(code))
                .font(.system(size: 34, weight: .semibold, design: .monospaced))
                .textSelection(.enabled)
            Text("Homespeak's pin: \(Pairing.prettyShort(shortPin))").font(.callout.monospaced())
            Text("On Homespeak's Devices page, approve this Mac with this code as a voice device. Check that the "
                 + "page shows the same pin first; if it doesn't, reject it. The code lasts 10 minutes.")
                .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            HStack {
                Spacer()
                Button("Cancel", action: model.cancelPairing)
            }
        case let .approved(_, _, _, pin):
            Text("Homespeak sent this Mac its token.").font(.callout)
            Text("Did you approve it yourself on the Devices page, and did the page show the pin "
                 + "\(Pairing.prettyShort(pin))?")
                .font(.callout).fixedSize(horizontal: false, vertical: true)
            HStack {
                Spacer()
                // no default: Return or Escape must never keep a token; Escape refuses
                Button("No") { model.confirmPairing(false) }.keyboardShortcut(.cancelAction)
                Button("Yes, keep it") { model.confirmPairing(true) }
            }
        case let .paired(_, device, name, _):
            Label("Paired as \(name) (device \(device)).", systemImage: "checkmark.seal")
                .foregroundStyle(.green).fixedSize(horizontal: false, vertical: true)
            HStack {
                Spacer()
                Button("OK", action: model.cancelPairing)
            }
        case let .failed(why):
            Label(why, systemImage: "exclamationmark.triangle")
                .foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
            HStack {
                Spacer()
                Button("Try again", action: model.cancelPairing)
            }
        }
    }
}
