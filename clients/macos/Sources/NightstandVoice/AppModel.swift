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
    /// Pairing (#38): the servers found on Bonjour, why looking failed, and the pair link's state (nil: not pairing).
    @Published private(set) var servers: [ServerChoice] = []
    @Published private(set) var browseProblem: String?
    @Published private(set) var pairState: PairSession.State?
    @Published private(set) var pairingWith: ServerChoice?

    let mixer: Mixer
    let satellite: Satellite
    private let link = Connection()
    private let fetcher = SoundFetcher()
    private let audio: AudioIO
    private let hotkey = Hotkey()
    private let browser = ServerBrowser()
    private var pairLink: PairLink?
    private var ticker: Timer?

    init() {
        let cache = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("NightstandVoice/sounds", isDirectory: true)
        let mixer = Mixer(rate: 48000)
        let store = SoundStore(dir: cache, rate: mixer.rate) { blob in
            SHA256.hash(data: blob).map { String(format: "%02x", $0) }.joined()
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
        browser.onChange = { [weak self] list in self?.servers = list }
        browser.onProblem = { [weak self] why in self?.browseProblem = why }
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
            satellite.linkChanged(.disconnected("Pair with Homespeak in Settings."))
            return
        }
        fetcher.pin = prefs.pin
        link.name = prefs.deviceName
        link.start(url: url, token: token, pin: prefs.pin)
    }

    // MARK: actions from the UI

    /// A click on the menu bar icon or the talk button: toggles, whatever the hotkey mode.
    func talk() { satellite.talkDown(.toggle) }
    func cancel() { satellite.cancel() }
    func stopRinging(_ id: String? = nil) { satellite.stopAlert(ids: id.map { [$0] }) }
    func snooze() { satellite.snooze() }
    func stopSound() { satellite.stopSound() }

    /// Save settings: the token goes to the Keychain (an empty field keeps the stored one). A typed-in token is the
    /// `voice-mac` device's, so it ends a pairing.
    func apply(_ new: Prefs, token: String) {
        let old = prefs
        var new = new
        let typed = !token.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        if typed { new.paired = false }
        new.save()
        prefs = new
        if typed { Keychain.setToken(token) }
        hasToken = Keychain.token() != nil
        if new.hotkey != old.hotkey { hotkey.register(new.hotkey.key) }
        satellite.aec = new.voiceProcessing
        if new.voiceProcessing != old.voiceProcessing { startAudio() }
        connect()     // reconnects, so the hello carries the new aec flag and the new token is used
    }

    func forgetToken() {
        Keychain.setToken("")
        hasToken = false
        var p = prefs
        p.paired = false
        p.save()
        prefs = p
        connect()
    }

    // MARK: pairing (#38)

    func startBrowsing() { browser.start() }
    func stopBrowsing() { browser.stop() }

    /// Pair with a found or typed-in server: show the code, and on approval keep the token in the Keychain and the
    /// server and its pin in Settings, then connect as this Mac's hardware id.
    func pair(_ choice: ServerChoice) {
        pairLink?.cancel()
        pairingWith = choice
        guard let hw = HardwareID.current else {
            pairState = .failed("Can't read this Mac's hardware UUID, so it has no device ID to pair as.")
            return
        }
        let host = Host.current().localizedName ?? "Mac"
        let link = PairLink(choice: choice, hw: hw, label: String(host.prefix(40)))
        link.onState = { [weak self, weak link] st in
            guard let self, let link, link === self.pairLink else { return }
            self.pairState = st
            if case let .paired(token, device, name, pin) = st {
                guard Keychain.setToken(token) else {
                    self.pairState = .failed("Paired, but the Keychain wouldn't keep the token. Try again.")
                    return
                }
                var p = self.prefs
                p.server = choice.server
                p.tlsPin = pin
                p.allowPlain = false
                p.paired = true
                p.save()
                self.prefs = p
                self.hasToken = true
                log.info("paired as \(name, privacy: .public) (device \(device, privacy: .public)) with \(choice.server, privacy: .public)")
                self.connect()
            }
        }
        pairLink = link
        link.start()
    }

    /// "Yes, I approved it on the Devices page and it showed this pin" (or no: nothing is kept).
    func confirmPairing(_ yes: Bool) { pairLink?.confirm(yes) }

    func cancelPairing() {
        pairLink?.cancel()
        pairLink = nil
        pairState = nil
        pairingWith = nil
    }

    /// The server's clock, for countdowns.
    var serverNow: Double { Date().timeIntervalSince1970 + display.clockOffset }
}
