// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import Combine
import CryptoKit
import Foundation
import NightstandCore

/// Wires the satellite (protocol state) to the link, the audio engine, the hotkey and the popover. Main queue only.
final class AppModel: ObservableObject {
    @Published private(set) var display = Display()
    @Published private(set) var prefs = Prefs.load()
    @Published private(set) var hasToken = Keychain.token() != nil
    @Published private(set) var audioProblem: String?

    let mixer: Mixer
    let satellite: Satellite
    private let link = Connection()
    private let fetcher = SoundFetcher()
    private let audio: AudioIO
    private let hotkey = Hotkey()
    private var ticker: Timer?

    init() {
        let cache = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("NightstandVoice/sounds", isDirectory: true)
        let mixer = Mixer(rate: 48000)
        let store = SoundStore(dir: cache, rate: mixer.rate) { blob in
            String(SHA256.hash(data: blob).map { String(format: "%02x", $0) }.joined().prefix(16))
        }
        self.mixer = mixer
        satellite = Satellite(mixer: mixer, sounds: store, aec: Prefs.load().voiceProcessing)
        audio = AudioIO(mixer: mixer)

        satellite.log = { msg in log.info("\(msg, privacy: .public)") }
        satellite.onChange = { [weak self] d in self?.display = d }
        satellite.send = { [link] text in link.send(text) }
        satellite.sendBinary = { [link] data in link.send(data) }
        satellite.fetch = { [fetcher] url, done in fetcher.get(url, done: done) }
        link.onText = { [weak self] s in self?.satellite.handle(text: s) }
        link.onData = { [weak self] d in self?.satellite.handle(audio: d) }
        link.onState = { [weak self] st in
            guard let self else { return }
            self.satellite.linkChanged(st)
            if st == .connected { self.satellite.hello() }
        }
        audio.onMic = { [weak self] pcm in self?.satellite.mic(pcm) }
        hotkey.onDown = { [weak self] in self?.satellite.talkDown(self?.prefs.talkMode ?? .pushToTalk) }
        hotkey.onUp = { [weak self] in self?.satellite.talkUp(self?.prefs.talkMode ?? .pushToTalk) }
    }

    func start() {
        hotkey.register(prefs.hotkey.key)
        startAudio()
        connect()
        let t = Timer(timeInterval: 1, repeats: true) { [weak self] _ in
            self?.satellite.tick()
            self?.link.watchdog()
        }
        RunLoop.main.add(t, forMode: .common)
        ticker = t
    }

    private func startAudio() {
        AudioIO.requestMic { [weak self] granted in
            guard let self else { return }
            if !granted {
                self.audioProblem = "Microphone access is off: System Settings › Privacy & Security › Microphone."
            }
            do {
                try self.audio.start(voiceProcessing: self.prefs.voiceProcessing)
                if granted { self.audioProblem = nil }
            } catch {
                self.audioProblem = "Audio didn't start: \(error.localizedDescription)"
                log.error("audio start failed: \(error.localizedDescription, privacy: .public)")
            }
        }
    }

    private func connect() {
        satellite.serverBase = httpBase(prefs.server)
        if let problem = prefs.problem {
            link.stop()
            satellite.linkChanged(.disconnected(problem))
            return
        }
        guard let url = prefs.deviceURL else {
            link.stop()
            satellite.linkChanged(.disconnected("The server URL must look like \(exampleServer)."))
            return
        }
        guard let token = Keychain.token() else {
            link.stop()
            satellite.linkChanged(.disconnected("Add the device token in Settings."))
            return
        }
        fetcher.pin = prefs.pin
        link.start(url: url, token: token, pin: prefs.pin)
    }

    // MARK: actions from the UI

    /// A click on the menu bar icon or the talk button: toggles, whatever the hotkey mode.
    func talk() { satellite.talkDown(.toggle) }
    func cancel() { satellite.cancel() }
    func stopRinging(_ id: String? = nil) { satellite.stopAlert(ids: id.map { [$0] }) }
    func snooze() { satellite.snooze() }
    func stopSound() { satellite.stopSound() }

    /// Save settings: the token goes to the Keychain (an empty field keeps the stored one).
    func apply(_ new: Prefs, token: String) {
        let old = prefs
        new.save()
        prefs = new
        if !token.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { Keychain.setToken(token) }
        hasToken = Keychain.token() != nil
        if new.hotkey != old.hotkey { hotkey.register(new.hotkey.key) }
        satellite.aec = new.voiceProcessing
        if new.voiceProcessing != old.voiceProcessing { startAudio() }
        connect()     // reconnects, so the hello carries the new aec flag and the new token is used
    }

    func forgetToken() {
        Keychain.setToken("")
        hasToken = false
        connect()
    }

    /// The server's clock, for countdowns.
    var serverNow: Double { Date().timeIntervalSince1970 + display.clockOffset }
}
