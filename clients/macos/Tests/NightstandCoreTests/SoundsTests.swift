// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import Foundation
import XCTest
@testable import NightstandCore

final class SoundsTests: XCTestCase {
    /// sounds/nsnd.py's write("tst", the golden vector, 24000): 64-byte header + one 512-byte block.
    static let tinyNsnd = "TlNORAEAAQDAXQAADAAAABLeUNMAAgEBAAAAAAAAAAB0c3QAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAB3d/f/l4AACIgAiIAAiAAIiACIgAAIiIAAiAAIiACIAIgACAgIiICAkAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"

    func testAdpcmGoldenVector() {
        // tests/test_sounds.py::test_adpcm_golden_vector, shared with the screen firmware
        let blob = Data(base64Encoded: SoundsTests.tinyNsnd)!
        let out = Adpcm.decode([UInt8](blob.dropFirst(64)), count: 12)
        XCTAssertEqual(out, [0, 11, 41, 104, 240, 533, -98, -1455, -4365, 1871, -803, 7])
    }

    func testNsndHeaderAndDecode() throws {
        let blob = Data(base64Encoded: SoundsTests.tinyNsnd)!
        let (h, s) = try Nsnd.decode(blob)
        XCTAssertEqual(h.rate, 24000)
        XCTAssertEqual(h.samples, 12)
        XCTAssertEqual(h.blockBytes, 512)
        XCTAssertEqual(h.id, "tst")
        XCTAssertEqual(h.flags & 1, 1)
        XCTAssertEqual(s.count, 12)
        XCTAssertEqual(s[3], 104 / 32768, accuracy: 1e-6)
    }

    func testNsndRejectsBadFiles() {
        var blob = Data(base64Encoded: SoundsTests.tinyNsnd)!
        XCTAssertThrowsError(try Nsnd.header(blob.prefix(10)))
        blob[0] = 0x58
        XCTAssertThrowsError(try Nsnd.header(blob))
        var big = Data(base64Encoded: SoundsTests.tinyNsnd)!
        big[12] = 0xFF; big[13] = 0xFF                   // more samples than the data holds
        XCTAssertThrowsError(try Nsnd.header(big))
    }

    func testStoreChecksIDSizeAndHash() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("nsv-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = SoundStore(dir: dir, rate: 48000, hash: { String($0.count) })
        let blob = Data(base64Encoded: SoundsTests.tinyNsnd)!
        XCTAssertThrowsError(try store.save(id: "../x", blob: blob, wantHash: nil))
        XCTAssertThrowsError(try store.save(id: "rain", blob: blob, wantHash: "nope"))
        XCTAssertThrowsError(try store.save(id: "rain", blob: Data(count: Nsnd.maxBytes + 1), wantHash: nil))
        XCTAssertThrowsError(try store.save(id: "rain", blob: blob, wantHash: nil))        // no hash at all: refused
        // 1.8: the full sha256 wins over the short hash when both come
        XCTAssertThrowsError(try store.save(id: "rain", blob: blob, wantHash: String(blob.count), wantSHA256: "nope"))
        try store.save(id: "rain", blob: blob, wantHash: "nope", wantSHA256: String(blob.count))
        try store.save(id: "rain", blob: blob, wantHash: String(blob.count))
        XCTAssertEqual(store.held(), [HeldSound(id: "rain", hash: String(blob.count))])
        XCTAssertEqual(store.loop("rain")?.count, 24)       // 12 samples at 24 kHz -> 48 kHz
        XCTAssertNil(store.loop("ocean"))
        XCTAssertEqual(store.loop("fan")?.count, 48000 * 39)   // 40 s generated, 1 s crossfaded into the head
    }

    func testSameOrigin() {
        XCTAssertTrue(sameOrigin("http://hs.example.lan:8765/sounds/rain.nsnd", httpBase("ws://hs.example.lan:8765/")))
        XCTAssertFalse(sameOrigin("http://hs.example.lan:9999/sounds/rain.nsnd", "http://hs.example.lan:8765"))
        XCTAssertFalse(sameOrigin("http://evil/sounds/rain.nsnd", "http://hs.example.lan:8765"))
        XCTAssertFalse(sameOrigin("file:///etc/passwd", "http://hs.example.lan:8765"))
        XCTAssertTrue(sameOrigin("https://voice.example/s.nsnd", httpBase("wss://voice.example")))
        XCTAssertEqual(httpBase("wss://h:1/"), "https://h:1")
    }

    func testResamplerIsContinuousAcrossChunks() {
        var r = Resampler(from: 16000, to: 48000)
        let x = (0..<320).map { Float($0) / 320 }
        let whole = Resampler.once(x + x.map { $0 + 1 }, from: 16000, to: 48000)
        let parts = r.process(x) + r.process(x.map { $0 + 1 })
        XCTAssertEqual(parts.count, whole.count)
        for (a, b) in zip(parts, whole) { XCTAssertEqual(a, b, accuracy: 1e-5) }
        XCTAssertEqual(Double(parts.count), 640 * 3, accuracy: 3)
    }

    func testGeneratedSoundsAreLoudEnoughAndBounded() {
        for (id, recipe) in Recipe.all {
            let x = Generate.render(recipe, seconds: 12, rate: 8000)
            let peak = x.reduce(0) { max($0, abs($1)) }
            XCTAssertLessThanOrEqual(peak, 0.75, id)
            XCTAssertGreaterThan(rms(x), 0.03, id)
        }
    }
}

final class MixerTests: XCTestCase {
    func testRingHasQuietGapsAndHolds() {
        let c = Clock()
        let m = Mixer(rate: 16000, now: { c.t })
        m.ring()
        XCTAssertTrue(m.ringAudible())
        let burst = m.render(Int(MixerConst.ringBurstS * 16000))
        XCTAssertGreaterThan(rms(burst), 0.05)
        let gap = m.render(16000 * 2)
        XCTAssertEqual(rms(gap), 0)
        XCTAssertFalse(m.ringAudible())
        m.holdRing(true)
        _ = m.render(16000)                              // into the next burst, held quiet
        XCTAssertEqual(rms(m.render(8000)), 0)
        m.stopRing()
        XCTAssertFalse(m.ringing)
    }

    func testSleepTimerFadesOut() {
        let c = Clock()
        let m = Mixer(rate: 1000, now: { c.t })
        m.play("x", loop: [Float](repeating: 0.5, count: 100), volume: 8, minutes: 1)
        XCTAssertEqual(m.endsAt, 1060)
        _ = m.render(3000)
        XCTAssertEqual(m.render(10).last ?? 0, 0.5, accuracy: 0.01)
        c.t = 1031                                        // inside the last 30 s
        _ = m.render(30000)
        XCTAssertLessThan(abs(m.render(10).last ?? 1), 0.05)
        XCTAssertFalse(m.playing)
    }

    func testVolumeSteps() {
        XCTAssertEqual(volumeGain(8), 1)
        XCTAssertEqual(volumeGain(0), 0)
        XCTAssertEqual(20 * log10(Double(volumeGain(7))), -4, accuracy: 0.01)
    }
}
