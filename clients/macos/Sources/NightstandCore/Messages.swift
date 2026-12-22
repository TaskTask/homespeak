// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import Foundation

/// One entry of the server's `timers` list (a timer or an alarm). `endsAt` is server time (epoch seconds).
public struct TimerInfo: Equatable {
    public var id: String
    public var kind: String          // "timer" or "alarm"
    public var label: String
    public var name: String          // what to call it: "pasta timer", "8 AM alarm"
    public var clock: String?        // an alarm's (or clock-time timer's) time, "8 AM"
    public var durationS: Double
    public var endsAt: Double
    public var ringing: Bool

    public init(id: String, kind: String = "timer", label: String = "", name: String, clock: String? = nil,
                durationS: Double, endsAt: Double, ringing: Bool = false) {
        self.id = id; self.kind = kind; self.label = label; self.name = name; self.clock = clock
        self.durationS = durationS; self.endsAt = endsAt; self.ringing = ringing
    }

    public var isAlarm: Bool { kind == "alarm" }

    init?(_ m: Any?) {
        guard let m = m as? JSONObject, let id = str(m["id"]), let ends = num(m["ends_at"]) else { return nil }
        self.init(id: id, kind: str(m["kind"]) ?? "timer", label: str(m["label"]) ?? "",
                  name: str(m["name"]) ?? str(m["label"]) ?? "timer", clock: str(m["clock"]),
                  durationS: num(m["duration_s"]) ?? 0, endsAt: ends, ringing: bool(m["ringing"]) ?? false)
    }

    static func list(_ v: Any?) -> [TimerInfo] { ((v as? [Any]) ?? []).compactMap { TimerInfo($0) } }
}

/// `sound.play` (and a fetch's `then_play`).
public struct SoundPlay: Equatable {
    public var sound: String
    public var volume: Int?
    public var minutes: Double?

    public init(sound: String, volume: Int? = nil, minutes: Double? = nil) {
        self.sound = sound; self.volume = volume; self.minutes = minutes
    }

    init?(_ v: Any?) {
        guard let m = v as? JSONObject, let s = str(m["sound"]) else { return nil }
        self.init(sound: s, volume: int(m["volume"]), minutes: num(m["minutes"]))
    }
}

/// A sleep sound in the server's catalog (`sounds` display message).
public struct CatalogEntry: Equatable {
    public var id: String
    public var display: String
    public var offline: Bool
}

/// A sleep sound's state as the server sees it (`sound` display message); `endsAt` is server time.
public struct SoundStatus: Equatable {
    public var playing: Bool
    public var sound: String?
    public var volume: Int
    public var endsAt: Double?

    public init(playing: Bool = false, sound: String? = nil, volume: Int = 3, endsAt: Double? = nil) {
        self.playing = playing; self.sound = sound; self.volume = volume; self.endsAt = endsAt
    }
}

/// Server -> device. The last group are the screen's display messages, which reach a device that says
/// `caps.display: true` in its hello (it shows its own UI and has no screen paired).
public enum ServerMessage: Equatable {
    case welcome(serverTime: Double, followUpS: Double, duckDB: Double, timers: [TimerInfo])
    case turnStart(turn: Int, alert: Bool, tap: Bool)
    case alert
    case listening
    case thinking
    case speaking
    case replyEnd(followUpS: Double)
    case turnEnd(turn: Int?, reason: String)
    case turnReject(reason: String)
    case turnError(reason: String)
    case stopPlayback
    case timers([TimerInfo])
    case soundPlay(SoundPlay)
    case soundStop
    case soundVolume(Int)
    /// `hash`: the first 16 hex of the file's sha256; `sha256` (1.8): all 64, checked instead when sent.
    case soundFetch(id: String, url: String, size: Int?, hash: String?, sha256: String? = nil, thenPlay: SoundPlay?)
    case ping
    case pong
    // display
    case state(phase: String, turn: Int, followUp: Bool, alert: Bool)
    case level(db: Double)
    case heard(text: String, final: Bool)
    case reply(text: String, final: Bool)
    case refused(reason: String, text: String)
    case sound(SoundStatus)
    case sounds(catalog: [CatalogEntry], defaultID: String?, last: String?)
    case error(String)
    case unknown(String)

    public static func parse(_ text: String) throws -> ServerMessage { decode(try JSONText.parse(text)) }

    public static func decode(_ m: JSONObject) -> ServerMessage {
        let t = str(m["t"]) ?? ""
        switch t {
        case "welcome":
            let cfg = m["config"] as? JSONObject ?? [:]
            return .welcome(serverTime: num(m["server_time"]) ?? 0, followUpS: num(cfg["follow_up_s"]) ?? 5,
                            duckDB: num(cfg["duck_db"]) ?? 18, timers: TimerInfo.list(m["timers"]))
        case "turn_start":
            return .turnStart(turn: int(m["turn"]) ?? 0, alert: bool(m["alert"]) ?? false, tap: bool(m["tap"]) ?? false)
        case "alert": return .alert
        case "listening": return .listening
        case "thinking": return .thinking
        case "speaking": return .speaking
        case "reply_end": return .replyEnd(followUpS: num(m["follow_up_s"]) ?? 5)
        case "turn_end": return .turnEnd(turn: int(m["turn"]), reason: str(m["reason"]) ?? "done")
        case "turn_reject": return .turnReject(reason: str(m["reason"]) ?? "")
        case "turn_error": return .turnError(reason: str(m["reason"]) ?? "")
        case "stop_playback": return .stopPlayback
        case "timers": return .timers(TimerInfo.list(m["list"]))
        case "sound.play":
            guard let p = SoundPlay(m) else { return .unknown(t) }
            return .soundPlay(p)
        case "sound.stop": return .soundStop
        case "sound.volume": return .soundVolume(int(m["level"]) ?? 3)
        case "sound.fetch":
            guard let id = str(m["id"]), let url = str(m["url"]) else { return .unknown(t) }
            return .soundFetch(id: id, url: url, size: int(m["size"]), hash: str(m["hash"]), sha256: str(m["sha256"]),
                               thenPlay: SoundPlay(m["then_play"]))
        case "ping": return .ping
        case "pong": return .pong
        case "state":
            return .state(phase: str(m["phase"]) ?? "idle", turn: int(m["turn"]) ?? 0,
                          followUp: bool(m["follow_up"]) ?? false, alert: bool(m["alert"]) ?? false)
        case "level": return .level(db: num(m["db"]) ?? -120)
        case "heard": return .heard(text: str(m["text"]) ?? "", final: bool(m["final"]) ?? false)
        case "reply": return .reply(text: str(m["text"]) ?? "", final: bool(m["final"]) ?? false)
        case "refused": return .refused(reason: str(m["reason"]) ?? "", text: str(m["text"]) ?? "")
        case "sound":
            return .sound(SoundStatus(playing: bool(m["playing"]) ?? false, sound: str(m["sound"]),
                                      volume: int(m["volume"]) ?? 3, endsAt: num(m["ends_at"])))
        case "sounds":
            let cat = ((m["catalog"] as? [Any]) ?? []).compactMap { v -> CatalogEntry? in
                guard let e = v as? JSONObject, let id = str(e["id"]) else { return nil }
                return CatalogEntry(id: id, display: str(e["display"]) ?? id, offline: bool(e["offline"]) ?? false)
            }
            return .sounds(catalog: cat, defaultID: str(m["default"]), last: str(m["last"]))
        case "error": return .error(str(m["message"]) ?? "")
        default: return .unknown(t)
        }
    }
}

/// What the device reports about its sleep sound (`hello.sound` and `sound.state`); `endsAt` is server time.
public struct SoundReport: Equatable {
    public var playing: Bool
    public var sound: String?
    public var volume: Int
    public var endsAt: Double?

    var json: JSONObject {
        ["playing": playing, "sound": sound.map { $0 as Any } ?? NSNull(), "volume": volume,
         "ends_at": endsAt.map { $0 as Any } ?? NSNull()]
    }
}

public struct HeldSound: Equatable {
    public var id: String
    public var hash: String
    public init(id: String, hash: String) { self.id = id; self.hash = hash }
}

/// The protocol version this client speaks (docs/protocol.md, "Versions"). The server closes the link with code
/// 4001 when its major differs.
public enum Proto {
    public static let major = 1
    public static let minor = 0
    public static var json: JSONObject { ["major": major, "minor": minor] }
}

/// A certificate pin: the SHA-256 of the server's TLS certificate (DER), as 64 lowercase hex digits. Accepts the
/// `AB:CD:…` form browsers and `voice-server tls` print, spaces, and a `sha256:` prefix.
public enum CertPin {
    public static func normalize(_ s: String) -> String? {
        var p = s.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if p.hasPrefix("sha256:") { p.removeFirst(7) }
        p.removeAll { $0 == ":" || $0 == " " }
        guard p.count == 64, p.allSatisfy({ $0.isHexDigit }) else { return nil }
        return p
    }

    /// Whether a certificate with this SHA-256 (hex) is the pinned one.
    public static func matches(sha256Hex: String, pin: String) -> Bool {
        guard let want = normalize(pin) else { return false }
        return sha256Hex.lowercased() == want
    }
}

/// Where the app connects (#19 step 2). There is no built-in server or pin: Settings holds the house's wss://
/// address and its certificate pin. Plain ws:// only when "Allow plain ws://" is on in Settings (it sends the token
/// and the room's audio in clear).
public enum ServerDefaults {
    /// Only the shape of an address, for the Settings placeholder and messages; nothing connects to it.
    public static let example = "wss://homespeak.example.lan:8766"

    /// A saved plain `ws://host:8765` (how servers were reached before 0.3.0) as `wss://host:8766`, or nil.
    public static func upgradedLegacy(_ server: String) -> String? {
        guard var c = URLComponents(string: server), c.scheme == "ws", c.port == 8765, c.host?.isEmpty == false,
              c.path.isEmpty || c.path == "/", c.query == nil else { return nil }
        c.scheme = "wss"
        c.port = 8766
        c.path = ""
        return c.string
    }

    /// The server and pin to use from what Settings saved (nil = never saved: both empty until set).
    public static func resolve(server: String?, pin: String?, allowPlain: Bool) -> (server: String, pin: String) {
        var s = (server ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if !allowPlain, let up = upgradedLegacy(s) { s = up }
        let p = (pin ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return (s, p)
    }

    /// Settings has no server, or a wss:// server with no pin (e.g. an update from a build with a built-in pin):
    /// the popover opens Settings and asks for them instead of only showing the link as down.
    public static func needsSetup(server: String, pin: String) -> Bool {
        let s = server.trimmingCharacters(in: .whitespacesAndNewlines)
        return s.isEmpty || (s.hasPrefix("wss://") && pin.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
    }

    /// Why the app won't connect with these settings, or nil if it will.
    public static func problem(server: String, pin: String, allowPlain: Bool) -> String? {
        let s = server.trimmingCharacters(in: .whitespacesAndNewlines)
        if s.isEmpty { return "Set the server's wss:// address and its certificate pin in Settings." }
        if s.hasPrefix("wss://") {
            return CertPin.normalize(pin) == nil
                ? "wss:// needs the server's certificate pin in Settings (voice-server tls)." : nil
        }
        if s.hasPrefix("ws://") {
            return allowPlain ? nil
                : "Plain ws:// is off: use wss://<server>:8766 with the certificate pin, or turn on \"Allow plain ws://\" in Settings."
        }
        return "The server URL must start with wss:// (or ws:// with plain allowed)."
    }
}

/// Why the server closed the link, for codes 4000-4999 (docs/protocol.md, "Versions").
public func closeDescription(code: Int, reason: String) -> String? {
    let why = reason.isEmpty ? "" : ": \(reason)"
    switch code {
    case 4001: return "the server speaks another protocol version; update the app\(why)"
    case 4002: return "the server wanted hello first\(why)"
    case 4003: return "the server refused a mic frame\(why)"
    case 4000..<5000: return "the server closed the link (\(code))\(why)"
    default: return nil
    }
}

/// Device -> server.
public enum ClientMessage: Equatable {
    case hello(fw: String, mute: Bool, wakeWords: [String], sounds: [HeldSound], generated: [String], aec: Bool,
               display: Bool, sound: SoundReport)
    case wake(word: String, score: Double, atMS: Int64)
    case mute(Bool)
    case turnEnd(turn: Int, reason: String)
    case soundState(SoundReport)
    case soundFetched(id: String, ok: Bool)
    case timerRang(id: String)
    case timerStop(ids: [String]?)
    case timerSnooze
    case ping
    case pong

    public var json: JSONObject {
        switch self {
        case let .hello(fw, mute, wakeWords, sounds, generated, aec, display, sound):
            return ["t": "hello", "proto": Proto.json, "fw": fw, "mute": mute, "sound": sound.json,
                    "caps": ["wake_words": wakeWords, "sounds": sounds.map { ["id": $0.id, "hash": $0.hash] },
                             "generated": generated, "speaker": true, "aec": aec, "display": display] as JSONObject]
        case let .wake(word, score, at): return ["t": "wake", "word": word, "score": score, "at": at]
        case let .mute(s): return ["t": "mute", "state": s]
        case let .turnEnd(turn, reason): return ["t": "turn_end", "turn": turn, "reason": reason]
        case let .soundState(r): return r.json.merging(["t": "sound.state"]) { a, _ in a }
        case let .soundFetched(id, ok): return ["t": "sound.fetched", "id": id, "ok": ok]
        case let .timerRang(id): return ["t": "timer.rang", "id": id]
        case let .timerStop(ids): return ids.map { ["t": "timer.stop", "ids": $0] } ?? ["t": "timer.stop"]
        case .timerSnooze: return ["t": "timer.snooze"]
        case .ping: return ["t": "ping"]
        case .pong: return ["t": "pong"]
        }
    }

    public var text: String { JSONText.encode(json) }
}
