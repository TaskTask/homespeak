// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import Foundation

public enum Phase: String, Equatable {
    case idle, listening, thinking, speaking, alert
    case followUp = "follow_up"
}

public enum LinkState: Equatable {
    case disconnected(String?)
    case connecting
    case connected
}

/// How the global hotkey starts and ends a turn. A click on the menu bar icon or the talk button always toggles.
public enum TalkMode: String, CaseIterable, Equatable {
    case pushToTalk = "push_to_talk"     // hold to talk; the mic is open only while the key is down
    case toggle                          // press to start, press again to stop listening (or cancel a reply)
}

/// Everything the popover shows.
public struct Display: Equatable {
    public var link: LinkState = .disconnected(nil)
    public var phase: Phase = .idle
    public var alertTurn = false
    public var micLive = false            // mic audio is going to the server (not gated)
    public var level = -120.0             // dBFS of what is being sent
    public var heard = ""
    public var heardFinal = false
    public var reply = ""
    public var replyFinal = false
    public var refused: String?
    public var notice: String?
    public var timers: [TimerInfo] = []
    public var rang: Set<String> = []     // timers this device is ringing
    public var catalog: [CatalogEntry] = []
    public var sound = SoundStatus()      // local mixer: endsAt is the local clock
    public var clockOffset = 0.0          // server time - local time

    public init() {}

    public var ringing: Bool { !rang.isEmpty }
    public var alarmRinging: Bool { timers.contains { rang.contains($0.id) && $0.isAlarm } }

    public func soundName(_ id: String?) -> String? {
        guard let id else { return nil }
        return catalog.first { $0.id == id }?.display ?? id.capitalized
    }
}

/// The device side of the protocol (docs/protocol.md), as src/nightstand_voice/laptop/client.py's Satellite, plus
/// the display messages and the talk-key handling. Not thread-safe: the app calls it on the main thread only (the
/// mixer it drives is locked for the audio thread).
public final class Satellite {
    public static let fw = "mac-0.1.0"
    public static let echoTailS = 0.5      // output latency plus room echo, when there is no echo cancellation

    public let mixer: Mixer
    public let sounds: SoundStore
    /// Send a text frame; false if there is no link.
    public var send: (String) -> Bool = { _ in false }
    public var sendBinary: (Data) -> Bool = { _ in false }
    /// GET a URL; the completion runs on the satellite's thread.
    public var fetch: (URL, @escaping (Result<Data, Error>) -> Void) -> Void = { _, done in done(.failure(URLError(.badURL))) }
    public var serverBase = ""             // http(s)://host:port, sounds are only fetched from here
    public var now: () -> Double
    /// Voice-processing echo cancellation is on: the mic is not gated while the device itself makes sound.
    public var aec: Bool
    public var onChange: ((Display) -> Void)?
    public var log: (String) -> Void = { _ in }

    public private(set) var display = Display() {
        didSet { if display != oldValue { onChange?(display) } }
    }

    public private(set) var turn: Int?
    public private(set) var phase: Phase = .idle
    public private(set) var mute = false
    private(set) var micSeq = 0
    public private(set) var followUpS = 5.0
    public private(set) var clockOffset = 0.0
    public private(set) var timers: [String: TimerInfo] = [:]
    private var timerOrder: [String] = []
    private(set) var rung: Set<String> = []
    private(set) var silenced: Set<String> = []
    private(set) var pendingSnooze = false
    private var lastSound: SoundReport?
    private var deafUntil = 0.0
    private var lastLevelAt = 0.0
    private var framer = MicFramer()
    private var speaker: Resampler
    /// The talk key is down (push-to-talk) or toggled on; outside an alert turn the mic is silent otherwise.
    public private(set) var micHeld = false
    private var turnMode: TalkMode?

    public init(mixer: Mixer, sounds: SoundStore, aec: Bool = true, now: @escaping () -> Double = { Date().timeIntervalSince1970 }) {
        self.mixer = mixer
        self.sounds = sounds
        self.aec = aec
        self.now = now
        speaker = Resampler(from: Wire.sampleRate, to: mixer.rate)
    }

    @discardableResult
    func send(_ m: ClientMessage) -> Bool { send(m.text) }

    public var serverNow: Double { now() + clockOffset }

    // MARK: link
    public func linkChanged(_ state: LinkState) {
        if state != .connected, turn != nil || phase != .idle { end() }
        display.link = state
    }

    public func soundReport() -> SoundReport {
        SoundReport(playing: mixer.playing, sound: mixer.soundID, volume: mixer.volume,
                    endsAt: mixer.endsAt.map { $0 + clockOffset })
    }

    public func hello() {
        send(.hello(fw: Satellite.fw, mute: mute, wakeWords: ["push_to_talk"], sounds: sounds.held(),
                    generated: sounds.generated(), aec: aec, display: true, sound: soundReport()))
    }

    func reportSound(force: Bool = false) {
        let st = soundReport()
        refreshSound()
        if force || st != lastSound {
            lastSound = st
            send(.soundState(st))
        }
    }

    private func refreshSound() {
        display.sound = SoundStatus(playing: mixer.playing, sound: mixer.soundID, volume: mixer.volume, endsAt: mixer.endsAt)
    }

    private func setPhase(_ p: Phase) {
        phase = p
        mixer.setDuck(p != .idle)
        // the ring sounds while idle or while an alert turn waits for "stop"; it holds while someone talks
        mixer.holdRing(p != .idle && p != .alert)
        display.phase = p
        updateMicLive()
    }

    private func end() {
        turn = nil
        micHeld = false
        turnMode = nil
        display.alertTurn = false
        display.level = -120
        setPhase(.idle)
    }

    // MARK: local controls
    public var ringingIDs: [String] { timerOrder.filter { rung.contains($0) && !silenced.contains($0) } }

    /// Stop the ring here and tell the server (the talk key while ringing, or Stop in the popover).
    public func stopAlert(ids: [String]? = nil) {
        let all = ringingIDs
        let stop = ids.map { want in all.filter { want.contains($0) } } ?? all
        silenced.formUnion(stop)
        if ringingIDs.isEmpty { mixer.stopRing() }
        refreshTimers()
        log("ring stopped (button)")
        send(.timerStop(ids: stop))
    }

    /// Snooze in the popover: what rings stops here; the server brings ringing alarms back in 9 minutes.
    public func snooze() {
        silenced.formUnion(ringingIDs)
        mixer.stopRing()
        refreshTimers()
        log("snoozed (button)")
        if !send(.timerSnooze) { pendingSnooze = true }
    }

    /// The talk key went down (hotkey), or a click on the icon or the talk button (mode .toggle).
    public func talkDown(_ mode: TalkMode) {
        if mixer.ringing || !ringingIDs.isEmpty {
            stopAlert()
            return
        }
        guard !mute else { return }
        guard turn != nil else {
            if send(.wake(word: "push_to_talk", score: 1, atMS: Int64(now() * 1000))) {
                micHeld = true
                turnMode = mode
                display.notice = nil
            } else {
                display.notice = "Not connected to the voice server."
            }
            updateMicLive()
            return
        }
        if display.alertTurn { return }
        switch mode {
        case .pushToTalk:
            micHeld = true                                   // talk again in the follow-up window
        case .toggle:
            switch phase {
            case .thinking, .speaking: cancel()
            default: micHeld.toggle()                        // off: the server hears silence and ends the utterance
            }
        }
        updateMicLive()
    }

    public func talkUp(_ mode: TalkMode) {
        if mode == .pushToTalk {
            micHeld = false
            updateMicLive()
        }
    }

    public func cancel() {
        guard let t = turn else { return }
        send(.turnEnd(turn: t, reason: "cancelled"))
        mixer.clearSpeech()
        end()
    }

    public func stopSound() {
        mixer.stop()
        reportSound(force: true)
    }

    private func gated() -> Bool {
        if !display.alertTurn && !micHeld { return true }
        if !aec {
            // No echo cancellation: send silence while a reply or a ring burst plays and just after, as the laptop.
            if mixer.speechPending() > 0 || mixer.ringAudible() { deafUntil = now() + Satellite.echoTailS }
            if now() < deafUntil { return true }
        }
        return false
    }

    private func updateMicLive() {
        display.micLive = turn != nil && !mute && (display.alertTurn || micHeld)
    }

    /// 16 kHz mono s16le, any length; sent as 20 ms frames while a turn is open.
    public func mic(_ pcm: Data) {
        guard let t = turn, !mute else { return }
        for f in framer.push(pcm) {
            let frame = gated() ? Data(count: f.count) : f
            micSeq = (micSeq + 1) & 0xFFFF
            _ = sendBinary(AudioFrame(kind: Wire.kindMic, turn: t, seq: micSeq, pcm: frame).packed())
            if now() - lastLevelAt >= 0.1 {
                lastLevelAt = now()
                display.level = levelDB(frame)
            }
        }
    }

    /// Once a second: ring due timers, report sound changes (fades, the sleep timer running out).
    public func tick() {
        let n = serverNow
        for id in timerOrder {
            guard let t = timers[id], !rung.contains(id) else { continue }
            let cap = t.isAlarm ? MixerConst.alarmRingMaxS : MixerConst.ringMaxS
            if (t.ringing || t.endsAt <= n) && n - t.endsAt < cap {
                rung.insert(id)
                log("\(t.isAlarm ? "alarm" : "timer") \(t.name) rang")
                mixer.ring(seconds: max(5, cap - (n - t.endsAt)), sound: t.isAlarm ? "alarm" : "timer")
                send(.timerRang(id: id))
            }
        }
        refreshTimers()
        reportSound()
    }

    // MARK: from the server
    public func handle(text: String) {
        do {
            apply(try ServerMessage.parse(text))
        } catch {
            log("bad message: \(error)")
        }
    }

    public func apply(_ m: ServerMessage) {
        switch m {
        case let .welcome(serverTime, followUp, duck, list):
            clockOffset = serverTime - now()
            display.clockOffset = clockOffset
            followUpS = followUp
            mixer.duckDB = duck
            setTimers(list)
            if pendingSnooze {
                pendingSnooze = send(.timerSnooze) ? false : true
            } else if !silenced.isEmpty {
                send(.timerStop(ids: silenced.sorted()))     // stopped here while the server couldn't hear it
            }
        case let .turnStart(t, alert, _):
            turn = t
            micSeq = 0
            framer.reset()
            speaker = Resampler(from: Wire.sampleRate, to: mixer.rate)
            display.alertTurn = alert
            display.heard = ""
            display.heardFinal = false
            display.reply = ""
            display.replyFinal = false
            display.refused = nil
            display.notice = nil
            setPhase(alert ? .alert : .listening)
        case .alert: setPhase(.alert)
        case .listening: setPhase(.listening)
        case .thinking: setPhase(.thinking)
        case .speaking: setPhase(.speaking)
        case .replyEnd:
            if turnMode == .toggle { micHeld = true }         // hands-free follow-up, as the nightstand
            setPhase(.followUp)
        case let .turnEnd(t, _):
            if turn == nil || t == nil || (t! & 0xFF) == (turn! & 0xFF) { end() }
        case let .turnReject(reason):
            display.notice = reason == "other_device" ? "Another device answered." : "Turn rejected (\(reason))."
            end()
        case let .turnError(reason):
            display.notice = "Something went wrong (\(reason))."
        case .stopPlayback:
            mixer.clearSpeech()
            speaker = Resampler(from: Wire.sampleRate, to: mixer.rate)
        case let .timers(list): setTimers(list)
        case let .soundFetch(id, url, _, hash, sha256, thenPlay):
            fetchSound(id: id, url: url, hash: hash, sha256: sha256, thenPlay: thenPlay)
        case let .soundPlay(p): play(p)
        case .soundStop:
            mixer.stop()
            reportSound(force: true)
        case let .soundVolume(level):
            mixer.setVolume(level)
            reportSound(force: true)
        case .ping: send(.pong)
        case .pong: break
        case let .heard(text, final):
            display.heard = text
            display.heardFinal = final
        case let .reply(text, final):
            display.reply = text
            display.replyFinal = final
        case let .refused(_, text): display.refused = text
        case let .sounds(catalog, _, _): display.catalog = catalog
        case let .error(message): display.notice = message
        case .state, .level, .sound, .unknown: break        // own phase, own mic level and own mixer are shown
        }
    }

    public func handle(audio data: Data) {
        guard let fr = try? AudioFrame.unpack(data), fr.kind == Wire.kindSpeaker else { return }
        if fr.turn != 0 {
            guard let t = turn, Int(fr.turn) == t & 0xFF else { return }
        }
        mixer.addSpeech(speaker.process(floats(fr.pcm)))
    }

    private func setTimers(_ list: [TimerInfo]) {
        timers = Dictionary(list.map { ($0.id, $0) }, uniquingKeysWith: { a, _ in a })
        timerOrder = list.map(\.id)
        rung.formIntersection(timers.keys)
        silenced.formIntersection(timers.keys)
        if mixer.ringing && ringingIDs.isEmpty {
            mixer.stopRing()                                // stopped elsewhere (voice, a tool) or cancelled
            log("ring stopped (server)")
        }
        refreshTimers()
    }

    private func refreshTimers() {
        display.timers = timerOrder.compactMap { timers[$0] }
        display.rang = Set(ringingIDs)
    }

    private func play(_ p: SoundPlay) {
        guard let loop = sounds.loop(p.sound) else {
            log("can't play \(p.sound): not held")
            reportSound(force: true)
            return
        }
        mixer.play(p.sound, loop: loop, volume: p.volume, minutes: p.minutes)
        reportSound(force: true)
    }

    /// Protocol 1.8: only from the origin the link is on, and kept only if its sha256 is the one the server sent.
    private func fetchSound(id: String, url: String, hash: String?, sha256: String?, thenPlay: SoundPlay?) {
        guard sameOrigin(url, serverBase), let u = URL(string: url) else {
            log("refusing to fetch \(url): not the voice server")
            send(.soundFetched(id: id, ok: false))
            return
        }
        fetch(u) { [weak self] result in
            guard let self else { return }
            var ok = false
            if case let .success(blob) = result {
                do {
                    try self.sounds.save(id: id, blob: blob, wantHash: hash, wantSHA256: sha256)
                    ok = true
                } catch {
                    self.log("fetch \(id) failed: \(error)")
                }
            } else if case let .failure(e) = result {
                self.log("fetch \(id) failed: \(e)")
            }
            self.send(.soundFetched(id: id, ok: ok))
            if ok, let p = thenPlay { self.play(p) }
        }
    }
}
