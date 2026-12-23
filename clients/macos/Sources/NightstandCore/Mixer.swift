// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import Foundation

/// What the satellite plays, mixed to one mono stream: reply speech, a looping sleep sound (fades, ducking, sleep
/// timer) and the timer/alarm ring. A port of src/nightstand_voice/laptop/mixer.py; the audio thread calls render().
public enum MixerConst {
    public static let fadeInS = 2.0
    public static let fadeOutS = 3.0
    public static let sleepFadeS = 30.0      // the sleep timer fades out over the last 30 s
    public static let duckS = 0.15
    public static let ringMaxS = 300.0       // as the server: a timer nobody stops rings for 5 minutes
    public static let alarmRingMaxS = 600.0
    public static let ringPeriodS = 4.0      // a burst of notes, then quiet, every 4 s
    public static let ringBurstS = 1.2
    public static let maxVolume = 8
}

struct RingSound {
    let notes: [(hz: Double, start: Double)]
    let noteS: Double
    let gain: Double

    static let timer = RingSound(notes: [(1319, 0), (988, 0.4), (1319, 0.8)], noteS: 0.3, gain: 0.35)
    static let alarm = RingSound(notes: [(784, 0), (988, 0.15), (1175, 0.3), (1568, 0.45),
                                         (784, 0.7), (988, 0.85), (1175, 0.95), (1568, 1.05)], noteS: 0.14, gain: 0.45)
}

/// 0...8 -> linear gain. 8 is full scale; each step below is 4 dB; 0 is silent.
public func volumeGain(_ level: Int) -> Float {
    let l = max(0, min(MixerConst.maxVolume, level))
    return l == 0 ? 0 : Float(pow(10, Double(l - MixerConst.maxVolume) * 4 / 20))
}

/// Make a rendered noise loop seamless with an equal-power crossfade of its tail into its head.
public func seamless(_ x: [Float], rate: Int, xfadeS: Double = 1.0) -> [Float] {
    let n = Int(xfadeS * Double(rate))
    guard x.count > 2 * n, n > 1 else { return x }
    var out = Array(x[n..<(x.count - n)])
    var head = [Float](repeating: 0, count: n)
    for i in 0..<n {
        let t = Double.pi / 2 * Double(i) / Double(n - 1)
        head[i] = x[i] * Float(sin(t)) + x[x.count - n + i] * Float(cos(t))
    }
    out.insert(contentsOf: head, at: 0)
    return out
}

/// A gain that moves linearly towards a target, full scale per `seconds`.
struct Ramp {
    var value: Float
    var target: Float
    var seconds: Double = 0.1

    init(_ v: Float) { value = v; target = v }

    mutating func go(_ t: Float, _ s: Double) {
        target = t
        seconds = max(s, 1e-3)
    }

    mutating func step(rate: Int) -> Float {
        if value != target {
            let st = Float(1.0 / (seconds * Double(rate)))
            value = value < target ? min(target, value + st) : max(target, value - st)
        }
        return value
    }
}

public final class Mixer {
    public let rate: Int
    public var now: () -> Double
    private let lock = NSLock()

    private var _duckDB: Double
    private var speech: [[Float]] = []
    private var speechOff = 0
    private var loop: [Float]?
    private var loopPos = 0
    private var _soundID: String?
    private var _volume = 6  // about as loud as speech (#144); the server's DEFAULT_VOLUME
    private var _endsAt: Double?
    private var fade = Ramp(0)
    private var duck = Ramp(1)
    private var duckOn = false
    private var ringUntil = 0.0
    private var ringPhase = 0
    private var ringHeld = false
    private var _ringSound = "timer"

    public init(rate: Int, now: @escaping () -> Double = { Date().timeIntervalSince1970 }, duckDB: Double = 18) {
        self.rate = rate
        self.now = now
        self._duckDB = duckDB
    }

    private func locked<T>(_ f: () -> T) -> T {
        lock.lock()
        defer { lock.unlock() }
        return f()
    }

    public var duckDB: Double {
        get { locked { _duckDB } }
        set { locked { _duckDB = newValue } }
    }

    // MARK: speech
    public func addSpeech(_ x: [Float]) { locked { speech.append(x) } }

    public func clearSpeech() {
        locked {
            speech.removeAll()
            speechOff = 0
        }
    }

    /// Seconds of reply speech still queued.
    public func speechPending() -> Double {
        locked { Double(speech.reduce(0) { $0 + $1.count } - speechOff) / Double(rate) }
    }

    // MARK: sleep sound
    public var soundID: String? { locked { _soundID } }
    public var volume: Int { locked { _volume } }
    /// Local clock time the sleep timer ends, or nil.
    public var endsAt: Double? { locked { _endsAt } }
    public var playing: Bool { locked { _soundID != nil && fade.target > 0 } }

    public func play(_ id: String, loop newLoop: [Float], volume: Int? = nil, minutes: Double? = nil) {
        locked {
            if _soundID != id || loop == nil || fade.target == 0 {
                loop = newLoop
                loopPos = 0
                fade = Ramp(0)
            }
            _soundID = id
            if let v = volume { _volume = max(0, min(MixerConst.maxVolume, v)) }
            if let m = minutes, m > 0 { _endsAt = now() + m * 60 } else { _endsAt = nil }
            fade.go(1, MixerConst.fadeInS)
        }
    }

    public func stop() {
        locked {
            fade.go(0, MixerConst.fadeOutS)
            _endsAt = nil
        }
    }

    public func setVolume(_ level: Int) { locked { _volume = max(0, min(MixerConst.maxVolume, level)) } }

    /// Duck the sleep sound for a turn. It is also ducked while a timer rings.
    public func setDuck(_ on: Bool) {
        locked {
            duckOn = on
            duck.go(duckTarget(), MixerConst.duckS)
        }
    }

    private func duckTarget() -> Float {
        (duckOn || now() < ringUntil) ? Float(pow(10, -_duckDB / 20)) : 1
    }

    // MARK: ring
    public var ringSound: String { locked { _ringSound } }

    /// Ring for `seconds`. An alarm's sound wins over a timer's while both ring.
    public func ring(seconds: Double = MixerConst.ringMaxS, sound: String = "timer") {
        locked {
            if now() >= ringUntil {
                ringPhase = 0
                _ringSound = sound
            } else if sound == "alarm" {
                _ringSound = "alarm"
            }
            ringUntil = max(ringUntil, now() + seconds)
        }
    }

    public func stopRing() { locked { ringUntil = 0 } }

    /// Keep the ring quiet (while someone talks or a reply plays) without stopping it.
    public func holdRing(_ held: Bool) { locked { ringHeld = held } }

    public var ringing: Bool { locked { now() < ringUntil } }

    /// A ring burst is being rendered now or starts within the next ~100 ms.
    public func ringAudible() -> Bool {
        locked {
            if ringHeld || now() >= ringUntil { return false }
            let period = Int(MixerConst.ringPeriodS * Double(rate))
            let pos = ringPhase % period
            return pos < Int(MixerConst.ringBurstS * Double(rate)) || pos > period - Int(0.1 * Double(rate))
        }
    }

    private func ringSample(_ t: Int) -> Float {
        let snd = _ringSound == "alarm" ? RingSound.alarm : RingSound.timer
        let period = Int(MixerConst.ringPeriodS * Double(rate))
        let pos = Double(t % period) / Double(rate)
        var out = 0.0
        for n in snd.notes where pos >= n.start && pos < n.start + snd.noteS {
            let u = pos - n.start
            let env = min(1, min(u, snd.noteS - u) / 0.01) * exp(-3 * u)
            out += snd.gain * env * sin(2 * Double.pi * n.hz * Double(t) / Double(rate))
        }
        return Float(out)
    }

    // MARK: output
    public func render(_ n: Int) -> [Float] {
        var out = [Float](repeating: 0, count: n)
        out.withUnsafeMutableBufferPointer { render(into: $0.baseAddress!, count: n) }
        return out
    }

    /// Fill `buf` with `n` samples (overwrites).
    public func render(into buf: UnsafeMutablePointer<Float>, count n: Int) {
        lock.lock()
        defer { lock.unlock() }
        for i in 0..<n { buf[i] = 0 }
        // speech
        var i = 0
        while i < n, let a = speech.first {
            let k = min(n - i, a.count - speechOff)
            for j in 0..<k { buf[i + j] += a[speechOff + j] }
            i += k
            speechOff += k
            if speechOff >= a.count {
                speech.removeFirst()
                speechOff = 0
            }
        }
        // sleep sound, ducked during a turn and while a timer rings
        let t = now()
        let ringOn = t < ringUntil
        let want = duckTarget()
        if want != duck.target { duck.go(want, MixerConst.duckS) }
        if let e = _endsAt, t >= e - MixerConst.sleepFadeS, fade.target > 0 {
            fade.go(0, max(e - t, 0.5))
            _endsAt = nil
        }
        if let lp = loop, !lp.isEmpty, fade.value > 0 || fade.target > 0 {
            let vg = volumeGain(_volume)
            for j in 0..<n {
                buf[j] += lp[loopPos] * fade.step(rate: rate) * duck.step(rate: rate) * vg
                loopPos += 1
                if loopPos >= lp.count { loopPos = 0 }
            }
            if fade.value == 0 && fade.target == 0 {
                loop = nil
                _soundID = nil
            }
        } else {
            for _ in 0..<n { _ = duck.step(rate: rate) }
        }
        // ring (keeps its rhythm while held quiet)
        if ringOn {
            if !ringHeld {
                for j in 0..<n { buf[j] += ringSample(ringPhase + j) }
            }
            ringPhase += n
        }
        for j in 0..<n { buf[j] = max(-1, min(1, buf[j])) }
    }
}
