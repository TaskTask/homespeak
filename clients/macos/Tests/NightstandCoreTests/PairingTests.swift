// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import Foundation
import XCTest
@testable import NightstandCore

/// Finding the server and pairing with a code (#38): the hardware id, the advert, a typed-in address, the pin
/// checks, the pair hello, and the pair link's messages as the server sends them (docs/protocol.md#pairing).
final class PairingTests: XCTestCase {
    let pin = String(repeating: "0123456789abcdef", count: 4)

    func testHardwareIDFromThePlatformUUID() {
        XCTAssertEqual(Pairing.hardwareID(platformUUID: "4C4C4544-0042-3510-8051-B4C04FAABBCC"), "mac-aabbcc")
        XCTAssertNil(Pairing.hardwareID(platformUUID: "--"))
        // what the server takes as a hw: 1-64 of a-z 0-9 _ -, starting with a letter or digit
        let hw = Pairing.hardwareID(platformUUID: "12345678-ABCD-EF01-2345-6789ABCDEF01")!
        XCTAssertNotNil(hw.range(of: "^[a-z0-9][a-z0-9_-]{0,63}$", options: .regularExpression))
    }

    func testPins() {
        XCTAssertEqual(Pairing.shortPin("AB:CD:EF:01:23:45:67:89:00"), "abcdef0123456789")
        XCTAssertEqual(Pairing.prettyShort(pin), "0123 4567 89ab cdef")
        XCTAssertEqual(Pairing.prettyCode("123456"), "123 456")
        XCTAssertEqual(Pairing.normalizePin(" sha256:AB:CD:EF:01:23:45:67:89 "), "abcdef0123456789")
        XCTAssertEqual(Pairing.normalizePin(""), "")
        XCTAssertNil(Pairing.normalizePin("abc"))
        XCTAssertNil(Pairing.normalizePin(String(repeating: "z", count: 16)))
        XCTAssertTrue(Pairing.pinMatches(sha256Hex: pin, expected: ""))              // trust on first use
        XCTAssertTrue(Pairing.pinMatches(sha256Hex: pin, expected: String(pin.prefix(16))))
        XCTAssertTrue(Pairing.pinMatches(sha256Hex: pin.uppercased(), expected: pin))
        XCTAssertFalse(Pairing.pinMatches(sha256Hex: pin, expected: String(repeating: "f", count: 16)))
        XCTAssertFalse(Pairing.pinMatches(sha256Hex: pin, expected: String(repeating: "f", count: 64)))
        XCTAssertFalse(Pairing.pinMatches(sha256Hex: pin, expected: "junk"))
    }

    func testAnAdvertIsAServer() {
        let s = ServerChoice.advert(instance: "Homespeak", txt: ["v": "1", "pin": "ABCDEF0123456789", "name": "Home"],
                                    host: "192.168.1.20", port: 8766)
        XCTAssertEqual(s, ServerChoice(name: "Home", host: "192.168.1.20", port: 8766, pin: "abcdef0123456789",
                                       advertised: true))
        XCTAssertEqual(s?.server, "wss://192.168.1.20:8766")
        XCTAssertNil(ServerChoice.advert(instance: "x", txt: ["v": "2", "pin": "abcdef0123456789"], host: "h", port: 1))
        XCTAssertNil(ServerChoice.advert(instance: "x", txt: ["v": "1", "pin": "abc"], host: "h", port: 1))
        XCTAssertNil(ServerChoice.advert(instance: "x", txt: ["v": "1", "pin": "abcdef0123456789"], host: "h", port: 0))
        XCTAssertNil(ServerChoice.advert(instance: "x", txt: ["v": "1", "pin": "abcdef0123456789"], host: "", port: 1))
        XCTAssertEqual(ServerChoice.advert(instance: "Den\u{7}  box", txt: ["v": "1", "pin": "abcdef0123456789"],
                                           host: "h", port: 1)?.name, "Den box")
    }

    func testATypedInAddress() throws {
        XCTAssertEqual(try ServerChoice.typed("homespeak.lan").server, "wss://homespeak.lan:8766")
        XCTAssertEqual(try ServerChoice.typed(" 10.0.0.5:9443 ").server, "wss://10.0.0.5:9443")
        XCTAssertEqual(try ServerChoice.typed("wss://h.lan:8766/").server, "wss://h.lan:8766")
        XCTAssertEqual(try ServerChoice.typed("h", pin: "AB:CD:EF:01:23:45:67:89").pin, "abcdef0123456789")
        XCTAssertEqual(try ServerChoice.typed("h").pin, "")
        XCTAssertFalse(try ServerChoice.typed("h").advertised)
        for bad in ["", "ws://h:8765", "https://h", "wss://h/v1/device", "wss://h?x=1"] {
            XCTAssertThrowsError(try ServerChoice.typed(bad), bad)
        }
        XCTAssertThrowsError(try ServerChoice.typed("h", pin: "abc"))
    }

    func testThePairHello() throws {
        let m = try JSONText.parse(Pairing.hello(hw: "mac-aabbcc", name: String(repeating: "n", count: 50), fw: "mac-0.4"))
        XCTAssertEqual(m["t"] as? String, "hello")
        XCTAssertEqual(m["hw"] as? String, "mac-aabbcc")
        XCTAssertEqual(m["kind"] as? String, "voice")
        XCTAssertEqual(m["model"] as? String, "mac")
        XCTAssertEqual((m["name"] as? String)?.count, 40)
        XCTAssertEqual(int((m["proto"] as? JSONObject)?["major"]), 1)
    }

    func testTheWholeLinkToPaired() {
        var s = PairSession(hw: "mac-aabbcc", certPin: pin.uppercased())
        XCTAssertEqual(s.state, .connecting)
        XCTAssertEqual(s.handle(#"{"t":"ping"}"#), #"{"t":"pong"}"#)
        XCTAssertNil(s.handle(#"{"t":"pair.code","code":"123456","id":"r1","expires_in":600,"pin":"0123456789abcdef","proto":{"major":1,"minor":8}}"#))
        XCTAssertEqual(s.state, .waiting(code: "123456", shortPin: "0123456789abcdef", expiresIn: 600))
        XCTAssertNil(s.handle(#"{"t":"rings","list":[]}"#))                          // anything else: ignored
        XCTAssertEqual(s.state, .waiting(code: "123456", shortPin: "0123456789abcdef", expiresIn: 600))
        _ = s.handle(#"{"t":"pair.ok","token":"tok","device":"desk","voice":"mac-aabbcc","screen":null,"pin":"\#(pin)"}"#)
        XCTAssertEqual(s.state, .approved(token: "tok", device: "desk", name: "mac-aabbcc", pin: pin))
        XCTAssertTrue(s.finished)
        s.closed(code: 1000, error: nil)                                               // the normal close after it
        XCTAssertEqual(s.state, .approved(token: "tok", device: "desk", name: "mac-aabbcc", pin: pin))
        var no = s
        no.confirm(false)                                                              // not approved by the person
        guard case .failed = no.state else { return XCTFail("an unconfirmed token must not be kept") }
        s.confirm(true)
        XCTAssertEqual(s.state, .paired(token: "tok", device: "desk", name: "mac-aabbcc", pin: pin))
    }

    func testAFullPinFromThePersonNeedsNoConfirmation() {
        var s = PairSession(hw: "mac-aabbcc", certPin: pin, vouched: true)
        _ = s.handle(#"{"t":"pair.code","code":"123456","id":"r1"}"#)
        _ = s.handle(#"{"t":"pair.ok","token":"tok","device":"","voice":"mac-aabbcc"}"#)
        XCTAssertEqual(s.state, .paired(token: "tok", device: "mac-aabbcc", name: "mac-aabbcc", pin: pin))
    }

    func testARogueServersShortcutsAreRefused() {
        var s = PairSession(hw: "mac-aabbcc", certPin: pin)
        _ = s.handle(#"{"t":"pair.ok","token":"tok","voice":"mac-aabbcc"}"#)                  // no code first
        XCTAssertEqual(s.state, .failed("The server sent a token before any code. Not pairing."))
        var t = PairSession(hw: "mac-aabbcc", certPin: pin)
        _ = t.handle(#"{"t":"pair.code","code":"12345x","id":"r1"}"#)
        XCTAssertEqual(t.state, .failed("The server refused: a pairing code that isn't 6 digits"))
        var u = PairSession(hw: "mac-aabbcc", certPin: pin)
        _ = u.handle(#"{"t":"pair.refused","reason":"no\u001b[2J way"}"#)
        XCTAssertEqual(u.state, .failed("The server refused: no[2J way"))
    }

    func testRefusedOutcomes() {
        func run(_ frames: [String]) -> PairSession.State {
            var s = PairSession(hw: "mac-aabbcc", certPin: pin)
            for f in frames { _ = s.handle(f) }
            return s.state
        }
        let code = #"{"t":"pair.code","code":"123456","id":"r1","expires_in":600,"pin":"0123456789abcdef"}"#
        guard case .failed = run([#"{"t":"pair.code","code":"123456","id":"r1","pin":"ffffffffffffffff"}"#]) else {
            return XCTFail("a code naming another certificate must fail")
        }
        guard case let .failed(why) = run([code, #"{"t":"pair.ok","token":"t","voice":null,"screen":"mac-aabbcc"}"#]),
              why.contains("voice slot") else { return XCTFail("a display-only pair.ok must fail") }
        guard case let .failed(cert) = run([code, #"{"t":"pair.ok","token":"t","voice":"mac-aabbcc","pin":"\#(String(repeating: "f", count: 64))"}"#]),
              cert.contains("another certificate") else { return XCTFail("a pair.ok for another certificate must fail") }
        XCTAssertEqual(run([code, #"{"t":"pair.rejected"}"#]), .failed("Rejected on the Devices page."))
        XCTAssertEqual(run([code, #"{"t":"pair.expired"}"#]), .failed("Not approved within 10 minutes. Try again."))
        XCTAssertEqual(run([#"{"t":"pair.refused","reason":"too many"}"#]), .failed("The server refused: too many"))
        var s = PairSession(hw: "mac-aabbcc", certPin: pin)
        _ = s.handle(code)
        s.closed(code: 4029, error: nil)
        XCTAssertEqual(s.state, .failed("Too many devices are waiting to pair; try again later."))
        var t = PairSession(hw: "mac-aabbcc", certPin: pin)
        t.closed(code: 0, error: "The network connection was lost.")
        XCTAssertEqual(t.state, .failed("The network connection was lost."))
    }
}
