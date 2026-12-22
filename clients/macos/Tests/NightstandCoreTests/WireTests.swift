// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import Foundation
import XCTest
@testable import NightstandCore

final class WireTests: XCTestCase {
    func testAudioFrameRoundTripAndHeaderLayout() throws {
        let pcm = Data((0..<640).map { UInt8($0 & 0xFF) })
        let f = AudioFrame(kind: Wire.kindMic, turn: 257, seq: 0x1_0203, pcm: pcm)   // both wrap
        let d = f.packed()
        XCTAssertEqual([UInt8](d.prefix(4)), [0x01, 0x01, 0x03, 0x02])               // kind, turn & 0xFF, seq u16 LE
        XCTAssertEqual(d.count, 644)
        let back = try AudioFrame.unpack(d)
        XCTAssertEqual(back, f)
        XCTAssertEqual(back.turn, 1)
        XCTAssertEqual(back.seq, 0x0203)
    }

    func testAudioFrameRejects() {
        XCTAssertThrowsError(try AudioFrame.unpack(Data([1, 2]))) { XCTAssertEqual($0 as? ProtocolError, .shortFrame) }
        XCTAssertThrowsError(try AudioFrame.unpack(Data([9, 0, 0, 0]))) { XCTAssertEqual($0 as? ProtocolError, .unknownKind(9)) }
        XCTAssertThrowsError(try AudioFrame.unpack(Data([2, 0, 0, 0, 1]))) { XCTAssertEqual($0 as? ProtocolError, .oddLength) }
    }

    func testFramerMakes20msFramesAndKeepsTheRest() {
        var f = MicFramer()
        XCTAssertEqual(f.push(Data(count: 500)).count, 0)
        let out = f.push(Data(count: 1000))                  // 1500 bytes: two frames, 220 left over
        XCTAssertEqual(out.map(\.count), [640, 640])
        XCTAssertEqual(f.push(Data(count: 420)).count, 1)
    }

    func testLevelAndPCMConversions() {
        XCTAssertEqual(levelDB(Data(count: 640)), -120)
        let full = pcm16([Float](repeating: 1, count: 320))
        XCTAssertEqual(levelDB(full), 0, accuracy: 0.01)
        XCTAssertEqual(floats(pcm16([0.5, -0.5, 0])), [0.5, -0.5, 0])
        XCTAssertEqual([UInt8](pcm16([-1])), [0x00, 0x80])
    }

    func testParseRequiresAType() {
        XCTAssertThrowsError(try JSONText.parse("nope")) { XCTAssertEqual($0 as? ProtocolError, .badJSON) }
        XCTAssertThrowsError(try JSONText.parse("{\"x\":1}")) { XCTAssertEqual($0 as? ProtocolError, .noType) }
        XCTAssertEqual(try ServerMessage.parse("{\"t\":\"something_new\",\"a\":1}"), .unknown("something_new"))
    }

    func testDecodeServerMessages() throws {
        let w = try ServerMessage.parse("""
            {"t":"welcome","server_time":1000.5,"config":{"follow_up_s":5,"duck_db":18,"max_turn_s":20},
             "timers":[{"id":"a1","kind":"alarm","label":"","name":"8 AM alarm","clock":"8 AM","duration_s":60,
                        "ends_at":1060,"ringing":false}]}
            """)
        XCTAssertEqual(w, .welcome(serverTime: 1000.5, followUpS: 5, duckDB: 18, timers: [
            TimerInfo(id: "a1", kind: "alarm", name: "8 AM alarm", clock: "8 AM", durationS: 60, endsAt: 1060)]))
        XCTAssertEqual(try ServerMessage.parse(#"{"t":"turn_start","turn":3,"alert":true}"#),
                       .turnStart(turn: 3, alert: true, tap: false))
        XCTAssertEqual(try ServerMessage.parse(#"{"t":"turn_end","turn":3,"reason":"done"}"#), .turnEnd(turn: 3, reason: "done"))
        XCTAssertEqual(try ServerMessage.parse(#"{"t":"sound.fetch","id":"rain","url":"http://h:8765/sounds/rain.nsnd","size":10,"hash":"ab","then_play":{"sound":"rain","minutes":30}}"#),
                       .soundFetch(id: "rain", url: "http://h:8765/sounds/rain.nsnd", size: 10, hash: "ab",
                                   thenPlay: SoundPlay(sound: "rain", minutes: 30)))
        XCTAssertEqual(try ServerMessage.parse(#"{"t":"sound.fetch","id":"rain","url":"https://h:8766/sounds/rain.nsnd","hash":"ab","sha256":"abcd"}"#),
                       .soundFetch(id: "rain", url: "https://h:8766/sounds/rain.nsnd", size: nil, hash: "ab", sha256: "abcd",
                                   thenPlay: nil))
        XCTAssertEqual(try ServerMessage.parse(#"{"t":"sound.play","sound":"fan","volume":4}"#),
                       .soundPlay(SoundPlay(sound: "fan", volume: 4)))
        XCTAssertEqual(try ServerMessage.parse(#"{"t":"heard","text":"turn off","final":false}"#), .heard(text: "turn off", final: false))
        XCTAssertEqual(try ServerMessage.parse(#"{"t":"refused","reason":"safe_mode","text":"Safe mode is on."}"#),
                       .refused(reason: "safe_mode", text: "Safe mode is on."))
        XCTAssertEqual(try ServerMessage.parse(#"{"t":"sound","playing":true,"sound":"rain","volume":3,"ends_at":null}"#),
                       .sound(SoundStatus(playing: true, sound: "rain", volume: 3, endsAt: nil)))
        XCTAssertEqual(try ServerMessage.parse(#"{"t":"sounds","catalog":[{"id":"rain","display":"Rain","icon":"x","offline":false}],"default":"ocean","last":null}"#),
                       .sounds(catalog: [CatalogEntry(id: "rain", display: "Rain", offline: false)], defaultID: "ocean", last: nil))
    }

    func testEncodeClientMessages() throws {
        func obj(_ m: ClientMessage) throws -> JSONObject { try JSONText.parse(m.text) }
        let hello = try obj(.hello(fw: "mac-0.1.0", mute: false, wakeWords: ["push_to_talk"],
                                   sounds: [HeldSound(id: "rain", hash: "0123456789abcdef")], generated: ["fan"],
                                   aec: true, display: true, sound: SoundReport(playing: false, sound: nil, volume: 3, endsAt: nil)))
        XCTAssertEqual(hello["t"] as? String, "hello")
        let proto = try XCTUnwrap(hello["proto"] as? JSONObject)
        XCTAssertEqual(num(proto["major"]), 1)
        XCTAssertEqual(num(proto["minor"]), 0)
        let caps = try XCTUnwrap(hello["caps"] as? JSONObject)
        XCTAssertEqual(bool(caps["display"]), true)
        XCTAssertEqual(bool(caps["aec"]), true)
        XCTAssertEqual(bool(caps["speaker"]), true)
        XCTAssertEqual((caps["sounds"] as? [JSONObject])?.first?["hash"] as? String, "0123456789abcdef")
        XCTAssertTrue((hello["sound"] as? JSONObject)?["ends_at"] is NSNull)
        let wake = try obj(.wake(word: "push_to_talk", score: 1, atMS: 1_700_000_000_123))
        XCTAssertEqual(wake["word"] as? String, "push_to_talk")
        XCTAssertEqual(num(wake["at"]), 1_700_000_000_123)
        XCTAssertEqual(try obj(.timerStop(ids: nil)).count, 1)
        XCTAssertEqual(try obj(.timerStop(ids: ["a", "b"]))["ids"] as? [String], ["a", "b"])
        XCTAssertEqual(try obj(.timerSnooze)["t"] as? String, "timer.snooze")
        XCTAssertEqual(try obj(.turnEnd(turn: 4, reason: "cancelled"))["reason"] as? String, "cancelled")
        let st = try obj(.soundState(SoundReport(playing: true, sound: "rain", volume: 5, endsAt: 99)))
        XCTAssertEqual(st["t"] as? String, "sound.state")
        XCTAssertEqual(num(st["ends_at"]), 99)
    }
}

final class TimerDisplayTests: XCTestCase {
    func testCountdownFormatting() {
        XCTAssertEqual(TimerDisplay.countdown(299.2), "5:00")
        XCTAssertEqual(TimerDisplay.countdown(59), "0:59")
        XCTAssertEqual(TimerDisplay.countdown(0.1), "0:01")
        XCTAssertEqual(TimerDisplay.countdown(-4), "0:00")
        XCTAssertEqual(TimerDisplay.countdown(3723), "1:02:03")
    }

    func testRowsRingingFirstThenSoonest() {
        let ts = [TimerInfo(id: "a", name: "8 AM alarm", durationS: 0, endsAt: 5000),
                  TimerInfo(id: "b", name: "pasta timer", durationS: 600, endsAt: 1300),
                  TimerInfo(id: "c", name: "tea timer", durationS: 60, endsAt: 1100, ringing: true)]
        let rows = TimerDisplay.rows(ts, serverNow: 1000)
        XCTAssertEqual(rows.map(\.id), ["c", "b", "a"])
        XCTAssertEqual(rows[0].detail, "Ringing")
        XCTAssertEqual(rows[1].title, "Pasta timer")
        XCTAssertEqual(rows[1].detail, "5:00")
        XCTAssertEqual(TimerDisplay.rows(ts, serverNow: 1300).filter(\.ringing).map(\.id), ["c", "b"])   // due rings
        XCTAssertEqual(TimerDisplay.rows(ts, serverNow: 1000, rang: ["a"]).filter(\.ringing).map(\.id), ["c", "a"])
    }

    func testSoundLine() {
        XCTAssertEqual(TimerDisplay.soundLine(name: "Rain", endsAtLocal: nil, now: 0), "Rain")
        XCTAssertEqual(TimerDisplay.soundLine(name: "Rain", endsAtLocal: 1800, now: 0), "Rain · 30:00 left")
    }
}

final class PinTests: XCTestCase {
    func testCertPin() {
        let hex = String(repeating: "ab", count: 32)
        let pretty = stride(from: 0, to: 64, by: 2).map { i -> String in
            let a = hex.index(hex.startIndex, offsetBy: i)
            return String(hex[a..<hex.index(a, offsetBy: 2)]).uppercased()
        }.joined(separator: ":")
        XCTAssertEqual(CertPin.normalize(hex), hex)
        XCTAssertEqual(CertPin.normalize(pretty), hex)
        XCTAssertEqual(CertPin.normalize(" sha256:" + hex.uppercased() + "\n"), hex)
        XCTAssertNil(CertPin.normalize("abc"))
        XCTAssertNil(CertPin.normalize(String(repeating: "zz", count: 32)))
        XCTAssertTrue(CertPin.matches(sha256Hex: hex, pin: pretty))
        XCTAssertFalse(CertPin.matches(sha256Hex: String(repeating: "cd", count: 32), pin: hex))
        XCTAssertFalse(CertPin.matches(sha256Hex: hex, pin: ""))
    }

    func testServerDefaults() {
        let pin = String(repeating: "0123456789abcdef", count: 4)
        // never saved: no server and no pin, and the app says to set them
        XCTAssertTrue(ServerDefaults.resolve(server: nil, pin: nil, allowPlain: false) == ("", ""))
        XCTAssertNotNil(ServerDefaults.problem(server: "", pin: "", allowPlain: false))
        // an update with a saved server but no saved pin: Settings asks for the pin
        XCTAssertTrue(ServerDefaults.needsSetup(server: "", pin: ""))
        XCTAssertTrue(ServerDefaults.needsSetup(server: "wss://hs.example.lan:8766", pin: " "))
        XCTAssertFalse(ServerDefaults.needsSetup(server: "wss://hs.example.lan:8766", pin: pin))
        XCTAssertFalse(ServerDefaults.needsSetup(server: "ws://hs.example.lan:8765", pin: ""))
        // a saved pre-0.3.0 ws://host:8765 moves to wss://host:8766, keeping the saved pin
        XCTAssertTrue(ServerDefaults.resolve(server: "ws://hs.example.lan:8765/", pin: pin, allowPlain: false)
                      == ("wss://hs.example.lan:8766", pin))
        XCTAssertNil(ServerDefaults.upgradedLegacy("ws://h:9000"))
        XCTAssertNil(ServerDefaults.upgradedLegacy("wss://h:8766"))
        // kept as is when plain is allowed; a custom server and pin kept
        XCTAssertEqual(ServerDefaults.resolve(server: "ws://hs.example.lan:8765", pin: nil, allowPlain: true).server,
                       "ws://hs.example.lan:8765")
        XCTAssertTrue(ServerDefaults.resolve(server: "wss://hs.example.lan:8766", pin: "AB", allowPlain: false)
                      == ("wss://hs.example.lan:8766", "AB"))
        XCTAssertNil(ServerDefaults.problem(server: ServerDefaults.example, pin: pin, allowPlain: false))
        XCTAssertNotNil(ServerDefaults.problem(server: ServerDefaults.example, pin: "", allowPlain: false))
        XCTAssertNotNil(ServerDefaults.problem(server: "wss://h:8766", pin: "AB", allowPlain: false))
        XCTAssertNotNil(ServerDefaults.problem(server: "ws://h:8765", pin: pin, allowPlain: false))
        XCTAssertNil(ServerDefaults.problem(server: "ws://h:8765", pin: "", allowPlain: true))
        XCTAssertNotNil(ServerDefaults.problem(server: "http://h:8766", pin: pin, allowPlain: true))
    }

    func testCloseDescription() {
        XCTAssertEqual(closeDescription(code: 4001, reason: "protocol 2.0 not supported; server speaks 1.0"),
                       "the server speaks another protocol version; update the app: protocol 2.0 not supported; server speaks 1.0")
        XCTAssertNotNil(closeDescription(code: 4003, reason: ""))
        XCTAssertNil(closeDescription(code: 1000, reason: ""))
    }
}
