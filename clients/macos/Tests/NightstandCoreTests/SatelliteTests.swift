// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import Foundation
import XCTest
@testable import NightstandCore

final class Clock {
    var t: Double
    init(_ t: Double = 1000) { self.t = t }
}

/// A satellite wired to a fake link: `sent` collects text frames, `frames` the audio.
final class Rig {
    let clock = Clock()
    let mixer: Mixer
    let sat: Satellite
    var sent: [JSONObject] = []
    var frames: [AudioFrame] = []
    var connected = true
    var fetched: [URL] = []
    var fetchResult: Result<Data, Error> = .failure(URLError(.notConnectedToInternet))
    let dir: URL

    init(aec: Bool = true) {
        dir = FileManager.default.temporaryDirectory.appendingPathComponent("nsv-\(UUID().uuidString)")
        let c = clock
        mixer = Mixer(rate: 16000, now: { c.t })
        sat = Satellite(mixer: mixer, sounds: SoundStore(dir: dir, rate: 16000, hash: { String($0.count) }),
                        aec: aec, now: { c.t })
        sat.serverBase = "http://voice:8765"
        sat.send = { [unowned self] s in
            guard self.connected else { return false }
            self.sent.append(try! JSONText.parse(s))
            return true
        }
        sat.sendBinary = { [unowned self] d in
            self.frames.append(try! AudioFrame.unpack(d))
            return true
        }
        sat.fetch = { [unowned self] u, done in
            self.fetched.append(u)
            done(self.fetchResult)
        }
    }

    deinit { try? FileManager.default.removeItem(at: dir) }

    var types: [String] { sent.compactMap { $0["t"] as? String } }
    func last(_ t: String) -> JSONObject? { sent.last { $0["t"] as? String == t } }
    func server(_ json: String) { sat.handle(text: json) }
    func welcome(timers: String = "[]", at: Double = 1000) {
        server(#"{"t":"welcome","server_time":\#(at),"config":{"follow_up_s":5,"duck_db":18},"timers":\#(timers)}"#)
    }
    func speech(_ samples: Int = 320) -> Data { pcm16([Float](repeating: 0.25, count: samples)) }
}

final class SatelliteTests: XCTestCase {
    func testHelloSaysDisplayAndAEC() {
        let r = Rig()
        r.sat.hello()
        let caps = r.sent[0]["caps"] as! JSONObject
        XCTAssertEqual(bool(caps["display"]), true)
        XCTAssertEqual(bool(caps["aec"]), true)
        XCTAssertEqual(caps["wake_words"] as? [String], ["push_to_talk"])
        XCTAssertEqual(caps["generated"] as? [String], ["brown", "fan", "pink", "surf"])
        XCTAssertEqual(r.sent[0]["fw"] as? String, Satellite.fw)
    }

    func testToggleTurnStreamsMicThenSilenceThenFollowUpListensHandsFree() {
        let r = Rig()
        r.welcome()
        r.sat.talkDown(.toggle)
        XCTAssertEqual(r.last("wake")?["word"] as? String, "push_to_talk")
        r.sat.mic(r.speech())                                   // no turn yet: nothing sent
        XCTAssertTrue(r.frames.isEmpty)
        r.server(#"{"t":"turn_start","turn":7}"#)
        XCTAssertEqual(r.sat.phase, .listening)
        XCTAssertTrue(r.sat.display.micLive)
        r.sat.mic(r.speech(800))                                 // 2 frames + 160 samples kept
        XCTAssertEqual(r.frames.count, 2)
        XCTAssertEqual(r.frames.map(\.seq), [1, 2])
        XCTAssertEqual(r.frames[0].turn, 7)
        XCTAssertEqual(r.frames[0].kind, Wire.kindMic)
        XCTAssertNotEqual(r.frames[0].pcm, Data(count: 640))
        r.sat.talkDown(.toggle)                                  // second press: stop listening
        r.sat.mic(r.speech(320))
        XCTAssertEqual(r.frames.last?.pcm, Data(count: 640))     // the server hears silence and ends the utterance
        r.server(#"{"t":"thinking"}"#)
        r.server(#"{"t":"speaking"}"#)
        r.server(#"{"t":"reply_end","follow_up_s":5}"#)
        XCTAssertEqual(r.sat.phase, .followUp)
        r.sat.mic(r.speech(320))
        XCTAssertNotEqual(r.frames.last?.pcm, Data(count: 640))  // follow-up: open mic, no key
        r.server(#"{"t":"turn_end","turn":7,"reason":"done"}"#)
        XCTAssertNil(r.sat.turn)
        let n = r.frames.count
        r.sat.mic(r.speech(640))
        XCTAssertEqual(r.frames.count, n)                         // nothing after the turn
    }

    func testPushToTalkOpensMicOnlyWhileHeld() {
        let r = Rig()
        r.sat.talkDown(.pushToTalk)
        r.server(#"{"t":"turn_start","turn":1}"#)
        r.sat.mic(r.speech())
        XCTAssertNotEqual(r.frames.last?.pcm, Data(count: 640))
        r.sat.talkUp(.pushToTalk)
        r.sat.mic(r.speech())
        XCTAssertEqual(r.frames.last?.pcm, Data(count: 640))
        r.server(#"{"t":"reply_end","follow_up_s":5}"#)
        r.sat.mic(r.speech())
        XCTAssertEqual(r.frames.last?.pcm, Data(count: 640))      // follow-up needs the key again
        r.sat.talkDown(.pushToTalk)
        XCTAssertEqual(r.types.filter { $0 == "wake" }.count, 1) // no second wake inside a turn
        r.sat.mic(r.speech())
        XCTAssertNotEqual(r.frames.last?.pcm, Data(count: 640))
    }

    func testTogglePressWhileReplyingCancels() {
        let r = Rig()
        r.sat.talkDown(.toggle)
        r.server(#"{"t":"turn_start","turn":2}"#)
        r.server(#"{"t":"speaking"}"#)
        r.sat.handle(audio: AudioFrame(kind: Wire.kindSpeaker, turn: 2, seq: 1, pcm: r.speech()).packed())
        XCTAssertGreaterThan(r.mixer.speechPending(), 0)
        r.sat.talkDown(.toggle)
        XCTAssertEqual(r.last("turn_end")?["reason"] as? String, "cancelled")
        XCTAssertEqual(r.mixer.speechPending(), 0)
        XCTAssertEqual(r.sat.phase, .idle)
    }

    func testNotConnectedSaysSo() {
        let r = Rig()
        r.connected = false
        r.sat.talkDown(.toggle)
        XCTAssertFalse(r.sat.micHeld)
        XCTAssertNotNil(r.sat.display.notice)
    }

    func testSpeakerFramesForOtherTurnsAreDropped() {
        let r = Rig()
        r.server(#"{"t":"turn_start","turn":3}"#)
        r.sat.handle(audio: AudioFrame(kind: Wire.kindSpeaker, turn: 9, seq: 1, pcm: r.speech()).packed())
        XCTAssertEqual(r.mixer.speechPending(), 0)
        r.sat.handle(audio: AudioFrame(kind: Wire.kindSpeaker, turn: 0, seq: 1, pcm: r.speech()).packed())   // announcement
        XCTAssertGreaterThan(r.mixer.speechPending(), 0)
        r.server(#"{"t":"stop_playback","turn":3}"#)
        XCTAssertEqual(r.mixer.speechPending(), 0)
    }

    func testDisplayMessagesFillThePopoverAndClearAtTheNextTurn() {
        let r = Rig()
        r.server(#"{"t":"turn_start","turn":1}"#)
        r.server(#"{"t":"heard","text":"open the gar","final":false}"#)
        r.server(#"{"t":"heard","text":"open the garage","final":true}"#)
        r.server(#"{"t":"refused","reason":"safe_mode","text":"Safe mode is on: I can't open it."}"#)
        r.server(#"{"t":"reply","text":"I can't open the garage.","final":true}"#)
        XCTAssertEqual(r.sat.display.heard, "open the garage")
        XCTAssertTrue(r.sat.display.heardFinal)
        XCTAssertEqual(r.sat.display.refused, "Safe mode is on: I can't open it.")
        XCTAssertEqual(r.sat.display.reply, "I can't open the garage.")
        r.server(#"{"t":"turn_end","turn":1,"reason":"done"}"#)
        XCTAssertEqual(r.sat.display.reply, "I can't open the garage.")   // stays up after the turn
        r.server(#"{"t":"turn_start","turn":2}"#)
        XCTAssertEqual(r.sat.display.reply, "")
        XCTAssertNil(r.sat.display.refused)
    }

    func testTimerRingsFromEndsAtAndTheButtonStopsIt() {
        let r = Rig()
        r.welcome(timers: #"[{"id":"t1","kind":"timer","label":"tea","name":"tea timer","duration_s":60,"ends_at":1060,"ringing":false}]"#)
        r.sat.tick()
        XCTAssertFalse(r.mixer.ringing)
        r.clock.t = 1060
        r.sat.tick()
        XCTAssertTrue(r.mixer.ringing)
        XCTAssertEqual(r.mixer.ringSound, "timer")
        XCTAssertEqual(r.last("timer.rang")?["id"] as? String, "t1")
        XCTAssertEqual(r.sat.display.rang, ["t1"])
        r.sat.talkDown(.pushToTalk)                             // the talk key while ringing stops it, no wake
        XCTAssertFalse(r.mixer.ringing)
        XCTAssertEqual(r.last("timer.stop")?["ids"] as? [String], ["t1"])
        XCTAssertFalse(r.types.contains("wake"))
    }

    func testStopWhileOfflineIsResentAfterWelcome() {
        let r = Rig()
        r.welcome(timers: #"[{"id":"t1","name":"tea timer","duration_s":60,"ends_at":1000,"ringing":true}]"#)
        r.sat.tick()
        r.connected = false
        r.sat.stopAlert()
        r.connected = true
        r.welcome(timers: #"[{"id":"t1","name":"tea timer","duration_s":60,"ends_at":1000,"ringing":true}]"#)
        XCTAssertEqual(r.last("timer.stop")?["ids"] as? [String], ["t1"])
    }

    func testAlarmHasItsOwnSoundAndSnoozes() {
        let r = Rig()
        r.welcome(timers: #"[{"id":"a1","kind":"alarm","label":"","name":"8 AM alarm","clock":"8 AM","duration_s":60,"ends_at":1000}]"#)
        r.sat.tick()
        XCTAssertEqual(r.mixer.ringSound, "alarm")
        XCTAssertTrue(r.sat.display.alarmRinging)
        r.sat.snooze()
        XCTAssertFalse(r.mixer.ringing)
        XCTAssertEqual(r.types.last, "timer.snooze")
        // the server re-adds the alarm with a new id 9 minutes out; nothing rings until then
        r.server(#"{"t":"timers","list":[{"id":"a2","kind":"alarm","name":"8 AM alarm","duration_s":540,"ends_at":1540}]}"#)
        r.sat.tick()
        XCTAssertFalse(r.mixer.ringing)
        XCTAssertTrue(r.sat.display.rang.isEmpty)
    }

    func testRingStopsWhenTheServerDropsTheTimer() {
        let r = Rig()
        r.welcome(timers: #"[{"id":"t1","name":"tea timer","duration_s":60,"ends_at":1000}]"#)
        r.sat.tick()
        XCTAssertTrue(r.mixer.ringing)
        r.server(#"{"t":"turn_start","turn":4,"alert":true}"#)
        XCTAssertEqual(r.sat.phase, .alert)
        r.sat.mic(r.speech())
        XCTAssertNotEqual(r.frames.last?.pcm, Data(count: 640))   // alert turn: open mic, "stop" by voice
        r.server(#"{"t":"timers","list":[]}"#)                    // voice stop reached the server
        XCTAssertFalse(r.mixer.ringing)
    }

    func testStaleTimerDoesNotRing() {
        let r = Rig()
        r.welcome(timers: #"[{"id":"t1","name":"tea timer","duration_s":60,"ends_at":600}]"#)   // 400 s ago
        r.sat.tick()
        XCTAssertFalse(r.mixer.ringing)
    }

    func testWithoutAECTheMicIsGatedWhileReplyPlays() {
        let r = Rig(aec: false)
        r.sat.talkDown(.toggle)
        r.server(#"{"t":"turn_start","turn":1}"#)
        r.server(#"{"t":"reply_end","follow_up_s":5}"#)
        r.sat.handle(audio: AudioFrame(kind: Wire.kindSpeaker, turn: 1, seq: 1, pcm: r.speech()).packed())
        r.sat.mic(r.speech())
        XCTAssertEqual(r.frames.last?.pcm, Data(count: 640))
        let r2 = Rig(aec: true)
        r2.sat.talkDown(.toggle)
        r2.server(#"{"t":"turn_start","turn":1}"#)
        r2.server(#"{"t":"reply_end","follow_up_s":5}"#)
        r2.sat.handle(audio: AudioFrame(kind: Wire.kindSpeaker, turn: 1, seq: 1, pcm: r2.speech()).packed())
        r2.sat.mic(r2.speech())
        XCTAssertNotEqual(r2.frames.last?.pcm, Data(count: 640))  // echo cancellation: no gating
    }

    func testDuckingDuringATurn() {
        let r = Rig()
        r.server(#"{"t":"sound.play","sound":"brown","volume":8}"#)      // a generated sound plays
        XCTAssertEqual(r.last("sound.state")?["sound"] as? String, "brown")
        XCTAssertEqual(bool(r.last("sound.state")?["playing"]), true)
        let tone = (0..<1600).map { Float(sin(2 * Double.pi * 100 * Double($0) / 16000) * 0.5) }
        r.mixer.play("tone", loop: tone, volume: 8)                       // a steady loop to measure the duck
        r.clock.t += 5
        _ = r.mixer.render(16000 * 3)                             // past the fade-in
        let loud = rms(r.mixer.render(1600))
        r.server(#"{"t":"turn_start","turn":1}"#)
        _ = r.mixer.render(16000)
        let ducked = rms(r.mixer.render(1600))
        XCTAssertEqual(20 * log10(ducked / loud), -18, accuracy: 1.5)
        r.server(#"{"t":"turn_end","turn":1,"reason":"done"}"#)
        _ = r.mixer.render(16000)
        XCTAssertEqual(rms(r.mixer.render(1600)) / loud, 1, accuracy: 0.2)
    }

    func testSoundFetchChecksOriginAndHashThenPlays() throws {
        let r = Rig()
        let blob = Data(base64Encoded: SoundsTests.tinyNsnd)!
        r.fetchResult = .success(blob)
        r.server(#"{"t":"sound.fetch","id":"evil","url":"http://elsewhere:8765/sounds/x.nsnd","hash":"x"}"#)
        XCTAssertTrue(r.fetched.isEmpty)
        XCTAssertEqual(bool(r.last("sound.fetched")?["ok"]), false)
        r.server(#"{"t":"sound.fetch","id":"tst","url":"http://voice:8765/sounds/tst.nsnd","hash":"wrong","then_play":{"sound":"tst"}}"#)
        XCTAssertEqual(bool(r.last("sound.fetched")?["ok"]), false)
        r.server(#"{"t":"sound.fetch","id":"tst","url":"http://voice:8765/sounds/tst.nsnd","hash":"\#(blob.count)","then_play":{"sound":"tst","minutes":30}}"#)
        XCTAssertEqual(bool(r.last("sound.fetched")?["ok"]), true)
        XCTAssertEqual(r.mixer.soundID, "tst")
        XCTAssertEqual(r.last("sound.state")?["sound"] as? String, "tst")
        XCTAssertEqual(num(r.last("sound.state")?["ends_at"]) ?? 0, 1000 + 1800, accuracy: 0.01)
        XCTAssertEqual(r.sat.sounds.held().map(\.id), ["tst"])
    }

    func testClockOffsetIsUsedForEndsAt() {
        let r = Rig()
        r.welcome(timers: #"[{"id":"t1","name":"tea timer","duration_s":60,"ends_at":5060}]"#, at: 5000)  // server 4000 s ahead
        r.sat.tick()
        XCTAssertFalse(r.mixer.ringing)
        r.clock.t = 1060
        r.sat.tick()
        XCTAssertTrue(r.mixer.ringing)
        XCTAssertEqual(TimerDisplay.rows(r.sat.display.timers, serverNow: r.sat.serverNow, rang: r.sat.display.rang)[0].detail, "Ringing")
    }

    func testPingPong() {
        let r = Rig()
        r.server(#"{"t":"ping"}"#)
        XCTAssertEqual(r.types, ["pong"])
    }
}

func rms(_ x: [Float]) -> Float {
    (x.reduce(0) { $0 + $1 * $1 } / Float(max(1, x.count))).squareRoot()
}
