// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import Foundation

// MARK: - .nsnd files (64-byte header, then IMA ADPCM blocks; docs/protocol.md)

public struct NsndHeader: Equatable {
    public var version: Int
    public var codec: Int
    public var rate: Int
    public var samples: Int
    public var crc: UInt32
    public var blockBytes: Int
    public var channels: Int
    public var flags: Int
    public var id: String
}

public enum SoundError: Error, Equatable {
    case badHeader(String)
    case badID(String)
    case tooBig(Int)
    case hashMismatch(String)
    case noHash(String)
    case notSameOrigin(String)
}

public enum Nsnd {
    public static let maxBytes = 4 << 20

    static func u16(_ b: [UInt8], _ o: Int) -> Int { Int(b[o]) | Int(b[o + 1]) << 8 }
    static func u32(_ b: [UInt8], _ o: Int) -> UInt32 {
        UInt32(b[o]) | UInt32(b[o + 1]) << 8 | UInt32(b[o + 2]) << 16 | UInt32(b[o + 3]) << 24
    }

    public static func header(_ blob: Data) throws -> NsndHeader {
        let b = [UInt8](blob.prefix(64))
        guard b.count == 64 else { throw SoundError.badHeader("too short") }
        guard b[0..<4] == [0x4E, 0x53, 0x4E, 0x44] else { throw SoundError.badHeader("not an NSND file") }
        let idBytes = b[32..<64].prefix { $0 != 0 }
        let h = NsndHeader(version: u16(b, 4), codec: u16(b, 6), rate: Int(u32(b, 8)), samples: Int(u32(b, 12)),
                           crc: u32(b, 16), blockBytes: u16(b, 20), channels: Int(b[22]), flags: Int(b[23]),
                           id: String(decoding: idBytes, as: UTF8.self))
        guard h.codec == 1 else { throw SoundError.badHeader("codec \(h.codec)") }
        guard h.channels == 1 else { throw SoundError.badHeader("\(h.channels) channels") }
        guard h.blockBytes >= 8 else { throw SoundError.badHeader("block bytes \(h.blockBytes)") }
        // as the laptop client's check_header: a plausible rate and no more samples than the data can hold
        guard (8000...48000).contains(h.rate), h.samples > 0, h.samples <= (blob.count - 64) * 2 else {
            throw SoundError.badHeader("implausible: rate \(h.rate), \(h.samples) samples, \(blob.count) bytes")
        }
        return h
    }

    /// The whole file as float samples (-1...1) at the file's own rate.
    public static func decode(_ blob: Data) throws -> (NsndHeader, [Float]) {
        let h = try header(blob)
        let s = Adpcm.decode([UInt8](blob.dropFirst(64)), blockBytes: h.blockBytes, count: h.samples)
        return (h, s.map { Float($0) / 32768 })
    }
}

/// IMA ADPCM in independent blocks: int16 first sample, u8 step index, u8 0, then nibbles, low nibble first.
/// Must match src/nightstand_voice/sounds/adpcm.py bit for bit (tests carry its golden vector).
public enum Adpcm {
    static let steps: [Int] = [
        7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97,
        107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
        876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871,
        5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623,
        27086, 29794, 32767]
    static let index: [Int] = [-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8]

    public static func decode(_ data: [UInt8], blockBytes: Int = 512, count: Int? = nil) -> [Int16] {
        var out: [Int16] = []
        out.reserveCapacity(count ?? data.count * 2)
        var b = 0
        while b + 4 <= data.count {
            var pred = Int(Int16(bitPattern: UInt16(data[b]) | UInt16(data[b + 1]) << 8))
            var idx = min(88, Int(data[b + 2]))
            out.append(Int16(pred))
            let end = min(b + blockBytes, data.count)
            for i in (b + 4)..<end {
                for code in [Int(data[i] & 0x0F), Int(data[i] >> 4)] {
                    let step = steps[idx]
                    var diff = step >> 3
                    if code & 1 != 0 { diff += step >> 2 }
                    if code & 2 != 0 { diff += step >> 1 }
                    if code & 4 != 0 { diff += step }
                    pred = code & 8 != 0 ? pred - diff : pred + diff
                    pred = max(-32768, min(32767, pred))
                    idx = min(88, max(0, idx + index[code]))
                    out.append(Int16(pred))
                }
            }
            b += blockBytes
        }
        if let c = count, out.count > c { out.removeLast(out.count - c) }
        return out
    }
}

/// Streaming linear-interpolation resampler (for upsampling reply speech and sleep sounds to the output rate).
/// The read position is kept exactly, in units of 1/dst input samples, so chunked and whole input give the same output.
public struct Resampler {
    public let src: Int
    public let dst: Int
    private var pos = 0            // read position into (carried sample + input), times dst
    private var last: Float?

    public init(from src: Int, to dst: Int) {
        self.src = src
        self.dst = dst
    }

    public mutating func process(_ x: [Float]) -> [Float] {
        if src == dst { return x }
        let input = (last.map { [$0] } ?? []) + x
        guard input.count >= 2 else {
            last = input.last
            return []
        }
        var out: [Float] = []
        out.reserveCapacity(x.count * dst / src + 2)
        let limit = (input.count - 1) * dst
        while pos < limit {
            let i = pos / dst
            let f = Float(pos % dst) / Float(dst)
            out.append(input[i] * (1 - f) + input[i + 1] * f)
            pos += src
        }
        pos -= limit
        last = input.last
        return out
    }

    public static func once(_ x: [Float], from src: Int, to dst: Int) -> [Float] {
        var r = Resampler(from: src, to: dst)
        return r.process(x)
    }

    /// A loop resampled so it still loops: the tail interpolates into the head, and the length scales exactly.
    public static func loop(_ x: [Float], from src: Int, to dst: Int) -> [Float] {
        guard src != dst, let first = x.first else { return x }
        let out = once(x + [first], from: src, to: dst)
        return Array(out.prefix(x.count * dst / src))
    }
}

// MARK: - generated sounds

/// The generated sleep sounds this app can make itself. These mirror the `kind: generated` recipes in sounds.yaml
/// (tests/test_macos_client.py checks they match); the server only sends `sound.play` for ones listed here.
public struct Recipe: Equatable {
    public enum Noise: String { case white, pink, brown, surf }
    public var noise: Noise
    public var lowpassHz: Double?

    public static let all: [String: Recipe] = [
        "surf": Recipe(noise: .surf),
        "fan": Recipe(noise: .brown, lowpassHz: 1800),
        "brown": Recipe(noise: .brown),
        "pink": Recipe(noise: .pink),
    ]
}

/// Deterministic normal noise (xorshift64* + Box-Muller), so a generated loop is the same every time.
struct Noise {
    var state: UInt64
    var spare: Double?

    init(seed: UInt64) { state = seed == 0 ? 0x9E37_79B9_7F4A_7C15 : seed }

    mutating func uniform() -> Double {
        state ^= state >> 12
        state ^= state << 25
        state ^= state >> 27
        let v = state &* 2_685_821_657_736_338_717
        return (Double(v >> 11) + 0.5) / Double(1 << 53)
    }

    mutating func normal() -> Double {
        if let s = spare {
            spare = nil
            return s
        }
        let u = uniform(), v = uniform()
        let r = (-2 * log(u)).squareRoot()
        spare = r * sin(2 * .pi * v)
        return r * cos(2 * .pi * v)
    }
}

public enum Generate {
    public static let seconds = 40.0

    public static func render(_ r: Recipe, seconds: Double = Generate.seconds, rate: Int, seed: UInt64 = 1) -> [Float] {
        var rng = Noise(seed: seed)
        let n = Int(seconds * Double(rate))
        var x = [Double](repeating: 0, count: n)
        switch r.noise {
        case .white:
            for i in 0..<n { x[i] = rng.normal() }
        case .pink, .surf:
            // Paul Kellet's refined filter, as generate.py
            let b = [0.049922035, -0.095993537, 0.050612699, -0.004408786]
            let a = [1, -2.494956002, 2.017265875, -0.522189400]
            var x1 = 0.0, x2 = 0.0, x3 = 0.0, y1 = 0.0, y2 = 0.0, y3 = 0.0
            for i in 0..<n {
                let w = rng.normal()
                let y = b[0] * w + b[1] * x1 + b[2] * x2 + b[3] * x3 - a[1] * y1 - a[2] * y2 - a[3] * y3
                x3 = x2; x2 = x1; x1 = w
                y3 = y2; y2 = y1; y1 = y
                x[i] = y * 8
            }
            if r.noise == .surf {
                let env = swell(n: n, rate: rate, rng: &rng)
                for i in 0..<n { x[i] *= env[i] }
            }
        case .brown:
            var y = 0.0
            for i in 0..<n {
                y = rng.normal() + 0.995 * y
                x[i] = y / 10
            }
        }
        if let hz = r.lowpassHz { x = lowpass(x, hz: hz, rate: rate) }
        let peak = x.reduce(0) { max($0, abs($1)) } + 1e-9
        return seamless(x.map { Float($0 / peak * 0.5) }, rate: rate)
    }

    /// A slow, irregular 0.25...1 envelope: one wave every 7-13 s, rising fast and falling slowly.
    static func swell(n: Int, rate: Int, rng: inout Noise) -> [Double] {
        var env = [Double](repeating: 0, count: n)
        var t = 0
        while t < n {
            let length = Int((7 + 6 * rng.uniform()) * Double(rate))
            let rise = 0.25 + (rng.uniform() * 0.1 - 0.05)
            let amp = 0.55 + 0.45 * rng.uniform()
            let end = min(n, t + length)
            for i in t..<end {
                let k = Double(i - t) / Double(length)
                let shape = k < rise ? pow(sin(Double.pi / 2 * k / rise), 2) : exp(-(k - rise) * 3.5)
                env[i] = max(env[i], amp * shape)
            }
            t += max(1, Int(Double(length) * (0.75 + 0.25 * rng.uniform())))
        }
        return env.map { 0.25 + 0.75 * $0 }
    }

    /// Second-order Butterworth low-pass (bilinear, as scipy's butter(2, hz, fs=rate)).
    static func lowpass(_ x: [Double], hz: Double, rate: Int) -> [Double] {
        let k = tan(Double.pi * hz / Double(rate))
        let q = 1 / 2.0.squareRoot()
        let norm = 1 / (1 + k / q + k * k)
        let b0 = k * k * norm, b1 = 2 * b0, b2 = b0
        let a1 = 2 * (k * k - 1) * norm, a2 = (1 - k / q + k * k) * norm
        var y = [Double](repeating: 0, count: x.count)
        var x1 = 0.0, x2 = 0.0, y1 = 0.0, y2 = 0.0
        for i in 0..<x.count {
            let v = b0 * x[i] + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
            x2 = x1; x1 = x[i]; y2 = y1; y1 = v
            y[i] = v
        }
        return y
    }
}

// MARK: - the local sound store

/// Only fetch sounds from the voice server itself (same scheme, host and port).
public func sameOrigin(_ url: String, _ base: String) -> Bool {
    guard let a = URLComponents(string: url), let b = URLComponents(string: base),
          let s = a.scheme?.lowercased(), s == "http" || s == "https" else { return false }
    func port(_ c: URLComponents) -> Int? { c.port ?? (c.scheme?.lowercased() == "https" ? 443 : 80) }
    return s == b.scheme?.lowercased() && a.host?.lowercased() == b.host?.lowercased() && port(a) == port(b)
}

/// The ws:// or wss:// server URL as the http(s) base sounds are fetched from.
public func httpBase(_ server: String) -> String {
    var s = server.trimmingCharacters(in: .whitespaces)
    if s.hasPrefix("ws://") { s = "http://" + s.dropFirst(5) } else if s.hasPrefix("wss://") { s = "https://" + s.dropFirst(6) }
    while s.hasSuffix("/") { s.removeLast() }
    return s
}

public func validSoundID(_ id: String) -> Bool {
    !id.isEmpty && id.count <= 32 && id.allSatisfy { ("a"..."z").contains($0) || ("0"..."9").contains($0) || $0 == "_" || $0 == "-" }
}

/// Sleep sounds held locally: downloaded .nsnd files in a cache directory, plus the generated recipes.
/// `hash` is the file's sha256 as 64 lowercase hex (the app passes CryptoKit's); hello reports its first 16.
public final class SoundStore {
    public let dir: URL
    public let rate: Int
    let hash: (Data) -> String
    private var loops: [String: [Float]] = [:]
    private let lock = NSLock()

    public init(dir: URL, rate: Int, hash: @escaping (Data) -> String) {
        self.dir = dir
        self.rate = rate
        self.hash = hash
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    }

    public func held() -> [HeldSound] {
        let files = (try? FileManager.default.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil)) ?? []
        return files.filter { $0.pathExtension == "nsnd" }
            .sorted { $0.lastPathComponent < $1.lastPathComponent }
            .compactMap { u in (try? Data(contentsOf: u)).map { HeldSound(id: u.deletingPathExtension().lastPathComponent, hash: String(hash($0).prefix(16))) } }
    }

    public func generated() -> [String] { Recipe.all.keys.sorted() }

    /// Keeps a downloaded sound only if it is the file the server named: the full sha256 when sent (1.8), else
    /// the 16-hex `hash` of an older server. Neither: refused.
    public func save(id: String, blob: Data, wantHash: String?, wantSHA256: String? = nil) throws {
        guard validSoundID(id) else { throw SoundError.badID(id) }
        guard blob.count <= Nsnd.maxBytes else { throw SoundError.tooBig(blob.count) }
        let h = hash(blob)
        if let w = wantSHA256?.lowercased(), !w.isEmpty {
            if w != h { throw SoundError.hashMismatch("\(h) != \(w)") }
        } else if let w = wantHash?.lowercased(), !w.isEmpty {
            if w != String(h.prefix(16)) { throw SoundError.hashMismatch("\(h.prefix(16)) != \(w)") }
        } else {
            throw SoundError.noHash(id)
        }
        _ = try Nsnd.header(blob)
        try blob.write(to: dir.appendingPathComponent("\(id).nsnd"), options: .atomic)
        lock.lock()
        loops[id] = nil
        lock.unlock()
    }

    /// The sound as a loop at the output rate, or nil if it isn't held and can't be generated.
    public func loop(_ id: String) -> [Float]? {
        guard validSoundID(id) else { return nil }
        lock.lock()
        if let l = loops[id] {
            lock.unlock()
            return l
        }
        lock.unlock()
        var x: [Float]?
        let file = dir.appendingPathComponent("\(id).nsnd")
        if let blob = try? Data(contentsOf: file), let (h, s) = try? Nsnd.decode(blob) {
            x = Resampler.loop(s, from: h.rate, to: rate)
        } else if let r = Recipe.all[id] {
            x = Generate.render(r, rate: rate)
        }
        if let x {
            lock.lock()
            loops[id] = x
            lock.unlock()
        }
        return x
    }
}
