// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import Foundation

/// The device link's wire format (docs/protocol.md): JSON text frames with a string "t", and binary audio frames
/// with a 4-byte header (kind, turn low 8 bits, u16 LE sequence) and 16 kHz mono s16le PCM.
public enum Wire {
    public static let kindMic: UInt8 = 0x01
    public static let kindSpeaker: UInt8 = 0x02
    public static let sampleRate = 16000
    public static let frameSamples = 320            // 20 ms
    public static let frameBytes = frameSamples * 2 // 640
    public static let headerBytes = 4
}

public enum ProtocolError: Error, Equatable {
    case shortFrame
    case unknownKind(UInt8)
    case oddLength
    case badJSON
    case noType
}

public struct AudioFrame: Equatable {
    public var kind: UInt8
    public var turn: UInt8
    public var seq: UInt16
    public var pcm: Data

    public init(kind: UInt8, turn: Int, seq: Int, pcm: Data) {
        self.kind = kind
        self.turn = UInt8(truncatingIfNeeded: turn)
        self.seq = UInt16(truncatingIfNeeded: seq)
        self.pcm = pcm
    }

    public func packed() -> Data {
        var d = Data(capacity: Wire.headerBytes + pcm.count)
        d.append(kind)
        d.append(turn)
        d.append(UInt8(seq & 0xFF))
        d.append(UInt8(seq >> 8))
        d.append(pcm)
        return d
    }

    public static func unpack(_ data: Data) throws -> AudioFrame {
        let b = [UInt8](data.prefix(Wire.headerBytes))
        guard b.count == Wire.headerBytes else { throw ProtocolError.shortFrame }
        guard b[0] == Wire.kindMic || b[0] == Wire.kindSpeaker else { throw ProtocolError.unknownKind(b[0]) }
        let pcm = Data(data.dropFirst(Wire.headerBytes))
        guard pcm.count % 2 == 0 else { throw ProtocolError.oddLength }
        return AudioFrame(kind: b[0], turn: Int(b[1]), seq: Int(b[2]) | Int(b[3]) << 8, pcm: pcm)
    }
}

/// Splits a stream of 16 kHz s16le PCM into 20 ms frames, keeping the remainder for the next call.
public struct MicFramer {
    private var pending = Data()
    public init() {}

    public mutating func push(_ pcm: Data) -> [Data] {
        pending.append(pcm)
        var out: [Data] = []
        while pending.count >= Wire.frameBytes {
            out.append(Data(pending.prefix(Wire.frameBytes)))
            pending = Data(pending.dropFirst(Wire.frameBytes))
        }
        return out
    }

    public mutating func reset() { pending = Data() }
}

/// Mic level of a frame of s16le PCM in dBFS, as the server's level_db (-120 for silence).
public func levelDB(_ pcm: Data) -> Double {
    let n = pcm.count / 2
    guard n > 0 else { return -120 }
    var sum = 0.0
    pcm.withUnsafeBytes { raw in
        for i in 0..<n {
            let v = Double(Int16(littleEndian: raw.loadUnaligned(fromByteOffset: i * 2, as: Int16.self))) / 32768.0
            sum += v * v
        }
    }
    let rms = (sum / Double(n)).squareRoot()
    return rms > 1e-6 ? 20 * log10(rms) : -120
}

/// Float samples (-1...1) to s16le PCM.
public func pcm16(_ x: [Float]) -> Data {
    var d = Data(count: x.count * 2)
    d.withUnsafeMutableBytes { raw in
        for (i, v) in x.enumerated() {
            let s = Int16(max(-32768, min(32767, (v * 32768).rounded())))
            raw.storeBytes(of: s.littleEndian, toByteOffset: i * 2, as: Int16.self)
        }
    }
    return d
}

/// s16le PCM to float samples.
public func floats(_ pcm: Data) -> [Float] {
    let n = pcm.count / 2
    var out = [Float](repeating: 0, count: n)
    pcm.withUnsafeBytes { raw in
        for i in 0..<n {
            out[i] = Float(Int16(littleEndian: raw.loadUnaligned(fromByteOffset: i * 2, as: Int16.self))) / 32768
        }
    }
    return out
}

// MARK: - JSON helpers (JSONSerialization bridges numbers differently on Darwin and Linux)

public typealias JSONObject = [String: Any]

func num(_ v: Any?) -> Double? {
    switch v {
    case let d as Double: return d
    case let i as Int: return Double(i)
    case let n as NSNumber: return n.doubleValue
    default: return nil
    }
}

func int(_ v: Any?) -> Int? { num(v).map { Int($0) } }

func bool(_ v: Any?) -> Bool? {
    switch v {
    case let b as Bool: return b
    case let n as NSNumber: return n.boolValue
    default: return nil
    }
}

func str(_ v: Any?) -> String? { v as? String }

public enum JSONText {
    public static func encode(_ obj: JSONObject) -> String {
        let data = (try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys])) ?? Data("{}".utf8)
        return String(decoding: data, as: UTF8.self)
    }

    public static func parse(_ text: String) throws -> JSONObject {
        guard let obj = try? JSONSerialization.jsonObject(with: Data(text.utf8)), let m = obj as? JSONObject else {
            throw ProtocolError.badJSON
        }
        guard m["t"] is String else { throw ProtocolError.noType }
        return m
    }
}
