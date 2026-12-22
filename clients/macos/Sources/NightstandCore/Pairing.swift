// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import Foundation

/// Finding Homespeak and pairing with a code (#38), as the firmware does (docs/protocol.md#pairing): browse mDNS for
/// `_homespeak._tcp` (TXT `v=1`, `name`, `pin`) or take a typed-in address, pin the certificate the server shows
/// (it must match the advert's short pin, or a typed-in pin), open `/v1/pair`, show the 6-digit code beside the
/// server's short pin, and keep the token from `pair.ok`. The app shell does the Bonjour and the socket; this is the
/// part that can be tested anywhere.
public enum Pairing {
    public static let serviceType = "_homespeak._tcp"
    public static let defaultPort = 8766
    public static let hwPrefix = "mac"

    /// `mac-` and six hex digits from the Mac's hardware UUID (IOPlatformUUID), like the firmware's
    /// `nightstand-aabbcc`: the device's permanent ID on Homespeak, never typed in. Nil if the UUID has no hex.
    public static func hardwareID(platformUUID: String) -> String? {
        let hex = platformUUID.lowercased().filter { $0.isHexDigit }
        guard hex.count >= 6 else { return nil }
        return "\(hwPrefix)-\(hex.suffix(6))"
    }

    /// The short pin: the first 16 hex digits of the certificate's SHA-256.
    public static func shortPin(_ pin: String) -> String {
        String(pin.lowercased().filter { $0 != ":" && $0 != " " }.prefix(16))
    }

    /// `abcd ef01 2345 6789`, to compare with the Devices page.
    public static func prettyShort(_ pin: String) -> String {
        let s = Array(shortPin(pin))
        return stride(from: 0, to: s.count, by: 4).map { String(s[$0..<min($0 + 4, s.count)]) }.joined(separator: " ")
    }

    public static func prettyCode(_ code: String) -> String {
        code.count == 6 ? "\(code.prefix(3)) \(code.suffix(3))" : code
    }

    /// A typed-in pin, short (16 hex) or full (64 hex), colons and `sha256:` allowed; "" for none; nil if malformed.
    public static func normalizePin(_ s: String) -> String? {
        var p = s.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if p.hasPrefix("sha256:") { p.removeFirst(7) }
        p.removeAll { $0 == ":" || $0 == " " }
        if p.isEmpty { return "" }
        guard p.count == 16 || p.count == 64, p.allSatisfy({ $0.isHexDigit }) else { return nil }
        return p
    }

    /// Whether a certificate with SHA-256 `sha256Hex` is the one `expected` names (short or full; empty: any, the
    /// trust-on-first-use case, where the person compares the pins on the Devices page).
    public static func pinMatches(sha256Hex: String, expected: String) -> Bool {
        let got = sha256Hex.lowercased()
        guard let want = normalizePin(expected) else { return false }
        if want.isEmpty { return true }
        return want.count == 64 ? got == want : got.hasPrefix(want)
    }

    /// The pair `hello`. `kind` voice: this app is a voice device that shows its own UI, with no screen slot.
    public static func hello(hw: String, name: String, fw: String) -> String {
        JSONText.encode(["t": "hello", "proto": Proto.json, "hw": hw,
                         "kind": "voice", "fw": fw, "name": String(name.prefix(40)), "model": "mac"])
    }

    /// Why the server closed a pair link, for its close code.
    public static func closeReason(_ code: Int) -> String? {
        switch code {
        case 4010: return "Rejected on the Devices page."
        case 4011: return "Not approved within 10 minutes. Try again."
        case 4001: return "The server speaks another protocol version; update the app."
        case 4002, 4003: return "The server refused this app's pair request (\(code))."
        case 4029: return "Too many devices are waiting to pair; try again later."
        default: return nil
        }
    }
}

/// A Homespeak server to pair with: from its mDNS advert, or typed in.
public struct ServerChoice: Equatable, Identifiable {
    public var name: String
    public var host: String
    public var port: Int
    /// The advert's short pin, or a typed-in short or full pin, or "" (typed in with no pin).
    public var pin: String
    public var advertised: Bool

    public var id: String { "\(host):\(port)" }

    public init(name: String, host: String, port: Int, pin: String, advertised: Bool) {
        self.name = name; self.host = host; self.port = port; self.pin = pin; self.advertised = advertised
    }

    /// `wss://host:port`, IPv6 in brackets.
    public var server: String {
        "wss://\(host.contains(":") ? "[\(host)]" : host):\(port)"
    }

    /// A `_homespeak._tcp` service's TXT record, or nil if it isn't a version-1 Homespeak advert.
    public static func advert(instance: String, txt: [String: String], host: String, port: Int) -> ServerChoice? {
        let t = Dictionary(txt.map { ($0.key.lowercased(), $0.value) }, uniquingKeysWith: { a, _ in a })
        guard t["v"] == "1", let pin = t["pin"]?.lowercased(), pin.count == 16, pin.allSatisfy({ $0.isHexDigit }),
              (1...65535).contains(port), !host.isEmpty else { return nil }
        let raw = (t["name"].flatMap { $0.isEmpty ? nil : $0 }) ?? instance
        let label = raw.unicodeScalars.filter { !CharacterSet.controlCharacters.contains($0) }
            .map(String.init).joined().split(whereSeparator: \.isWhitespace).joined(separator: " ")
        return ServerChoice(name: String(label.prefix(63)).isEmpty ? "Homespeak" : String(label.prefix(63)),
                            host: host, port: port, pin: pin, advertised: true)
    }

    /// A typed-in address: `host`, `host:port` or `wss://host[:port]` (port 8766 when left out). Pairing is over
    /// wss:// only. Throws a message for the person.
    public static func typed(_ address: String, pin: String = "") throws -> ServerChoice {
        var a = address.trimmingCharacters(in: .whitespacesAndNewlines)
        while a.hasSuffix("/") { a.removeLast() }
        guard !a.isEmpty else { throw PairingError("Type the server's address, e.g. homespeak.lan or 192.168.1.20.") }
        if !a.contains("://") { a = "wss://" + a }
        guard let c = URLComponents(string: a) else { throw PairingError("\(address) isn't a server address.") }
        guard c.scheme == "wss" else {
            throw PairingError("Pairing is over wss:// only (the token comes back on the link).")
        }
        guard let host = c.host, !host.isEmpty, c.path.isEmpty, c.query == nil else {
            throw PairingError("\(address) isn't a server address: use host, host:port or wss://host:port.")
        }
        let port = c.port ?? Pairing.defaultPort
        guard (1...65535).contains(port) else { throw PairingError("\(address): bad port.") }
        guard let p = Pairing.normalizePin(pin) else {
            throw PairingError("The pin is the server's short pin (16 hex digits) or its full pin (64).")
        }
        let bare = host.hasPrefix("[") && host.hasSuffix("]") ? String(host.dropFirst().dropLast()) : host
        return ServerChoice(name: bare, host: bare, port: port, pin: p, advertised: false)
    }
}

public struct PairingError: Error, Equatable, CustomStringConvertible {
    public var description: String
    public init(_ d: String) { description = d }
}

/// What the server said on the pair link.
public enum PairEvent: Equatable {
    case code(code: String, id: String, expiresIn: Int, serverPin: String?)
    case ok(token: String, device: String, voice: String?, pin: String?)
    case rejected
    case expired
    case refused(reason: String)
    case ping
    case other
}

extension PairEvent {
    public static func parse(_ text: String) -> PairEvent {
        guard let m = try? JSONText.parse(text) else { return .other }
        switch m["t"] as? String {
        case "pair.code":
            guard let code = str(m["code"]), code.count == 6, code.allSatisfy({ ("0"..."9").contains($0) }),
                  let id = str(m["id"]) else { return .refused(reason: "a pairing code that isn't 6 digits") }
            return .code(code: code, id: id, expiresIn: int(m["expires_in"]) ?? 600, serverPin: str(m["pin"]))
        case "pair.ok":
            guard let token = str(m["token"]), !token.isEmpty else { return .refused(reason: "pair.ok without a token") }
            return .ok(token: token, device: str(m["device"]) ?? "", voice: str(m["voice"]), pin: str(m["pin"]))
        case "pair.rejected": return .rejected
        case "pair.expired": return .expired
        case "pair.refused": return .refused(reason: printable(str(m["reason"]) ?? "?"))
        case "ping": return .ping
        default: return .other
        }
    }
}

/// Server-supplied text for the UI: no control characters, at most 200 of them.
func printable(_ s: String) -> String {
    String(String(s.unicodeScalars.filter { !CharacterSet.controlCharacters.contains($0) }).prefix(200))
}

/// The pair link's state, driven by what the server sends. `certPin` is the SHA-256 of the certificate the link
/// was opened on (checked against the advert's or typed-in pin before anything was sent).
public struct PairSession: Equatable {
    public enum State: Equatable {
        case connecting
        case waiting(code: String, shortPin: String, expiresIn: Int)
        /// The server sent a token: kept only once the person confirms they approved it on the Devices page and it
        /// showed the same pin (`confirm`). A server that answered the advert or the address could otherwise hand
        /// out a token nobody approved, and the app would send it the room's audio.
        case approved(token: String, device: String, name: String, pin: String)
        case paired(token: String, device: String, name: String, pin: String)
        case failed(String)
    }

    public let hw: String
    public let certPin: String
    /// The person typed in the full pin (out of band): the certificate is known, so no confirmation is needed.
    public let vouched: Bool
    public private(set) var state: State = .connecting

    public init(hw: String, certPin: String, vouched: Bool = false) {
        self.hw = hw
        self.certPin = certPin.lowercased()
        self.vouched = vouched
    }

    /// The link has nothing more to say: a token came (approved or paired) or it failed.
    public var finished: Bool {
        switch state {
        case .approved, .paired, .failed: return true
        default: return false
        }
    }

    /// The person's answer to "did you approve it on the Devices page, and did it show this pin?".
    public mutating func confirm(_ yes: Bool) {
        guard case let .approved(token, device, name, pin) = state else { return }
        state = yes ? .paired(token: token, device: device, name: name, pin: pin)
            : .failed("Not confirmed, so nothing was kept. If you didn't approve it, something else answered as "
                      + "Homespeak: pair by address with the full pin from the Devices page.")
    }

    /// Feed a text frame; returns a reply to send (a `pong`), if any.
    public mutating func handle(_ text: String) -> String? {
        guard !finished else { return nil }
        switch PairEvent.parse(text) {
        case .ping:
            return JSONText.encode(["t": "pong"])
        case let .code(code, _, expiresIn, serverPin):
            if let sp = serverPin, !sp.isEmpty, Pairing.shortPin(sp) != Pairing.shortPin(certPin) {
                state = .failed("The server names another certificate than the one on this link. Not pairing.")
            } else {
                state = .waiting(code: code, shortPin: Pairing.shortPin(certPin), expiresIn: expiresIn)
            }
        case let .ok(token, device, voice, pin):
            guard case .waiting = state else {      // nobody could have approved a request with no code yet
                state = .failed("The server sent a token before any code. Not pairing.")
                return nil
            }
            if voice != hw {
                state = .failed("Homespeak paired this Mac without a voice slot named \(hw). Pair it again as a "
                                + "voice device on the Devices page.")
            } else if let p = pin, !p.isEmpty, p.lowercased().filter({ $0 != ":" }) != certPin {
                state = .failed("The server's reply names another certificate than the one on this link.")
            } else {
                let dev = printable(device).isEmpty ? hw : String(printable(device).prefix(64))
                state = vouched ? .paired(token: token, device: dev, name: hw, pin: certPin)
                    : .approved(token: token, device: dev, name: hw, pin: certPin)
            }
        case .rejected: state = .failed(Pairing.closeReason(4010)!)
        case .expired: state = .failed(Pairing.closeReason(4011)!)
        case let .refused(reason): state = .failed("The server refused: \(reason)")
        case .other: break
        }
        return nil
    }

    /// The link closed (or failed) before a result.
    public mutating func closed(code: Int, error: String?) {
        guard !finished else { return }
        state = .failed(Pairing.closeReason(code) ?? error ?? "The server closed the pair link (\(code)).")
    }
}
