// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import Carbon.HIToolbox
import Foundation
import NightstandCore
import os
import Security

let log = Logger(subsystem: "com.ryangregg.nightstand-voice", category: "app")

/// This app is its own device in voice.yaml, with its own token. Never another device's.
let deviceName = "voice-mac"
let exampleServer = ServerDefaults.example

/// A few global hotkeys to pick from (Carbon key code + modifiers).
enum HotkeyChoice: String, CaseIterable, Identifiable {
    case optionSpace, controlOptionSpace, controlOptionV, f13, none

    var id: String { rawValue }

    var label: String {
        switch self {
        case .optionSpace: return "⌥ Space"
        case .controlOptionSpace: return "⌃⌥ Space"
        case .controlOptionV: return "⌃⌥ V"
        case .f13: return "F13"
        case .none: return "None"
        }
    }

    var key: (code: UInt32, modifiers: UInt32)? {
        switch self {
        case .optionSpace: return (UInt32(kVK_Space), UInt32(optionKey))
        case .controlOptionSpace: return (UInt32(kVK_Space), UInt32(controlKey | optionKey))
        case .controlOptionV: return (UInt32(kVK_ANSI_V), UInt32(controlKey | optionKey))
        case .f13: return (UInt32(kVK_F13), 0)
        case .none: return nil
        }
    }
}

/// Settings in UserDefaults; the token is in the Keychain.
struct Prefs: Equatable {
    var server: String
    /// For wss://: the SHA-256 of the server's certificate (from `voice-server tls` or the server log). Not secret.
    var tlsPin: String
    /// Plain ws:// (unencrypted) is refused unless this is on; only while the server still has it (#19).
    var allowPlain: Bool
    var hotkey: HotkeyChoice
    var talkMode: TalkMode
    var clickToTalk: Bool
    var voiceProcessing: Bool

    static func load() -> Prefs {
        let d = UserDefaults.standard
        let allowPlain = d.object(forKey: "allowPlain") as? Bool ?? false
        let link = ServerDefaults.resolve(server: d.string(forKey: "server"), pin: d.string(forKey: "tlsPin"),
                                          allowPlain: allowPlain)
        return Prefs(server: link.server, tlsPin: link.pin, allowPlain: allowPlain,
                     hotkey: HotkeyChoice(rawValue: d.string(forKey: "hotkey") ?? "") ?? .optionSpace,
                     talkMode: TalkMode(rawValue: d.string(forKey: "talkMode") ?? "") ?? .pushToTalk,
                     clickToTalk: d.object(forKey: "clickToTalk") as? Bool ?? true,
                     voiceProcessing: d.object(forKey: "voiceProcessing") as? Bool ?? true)
    }

    func save() {
        let d = UserDefaults.standard
        d.set(server, forKey: "server")
        d.set(tlsPin, forKey: "tlsPin")
        d.set(allowPlain, forKey: "allowPlain")
        d.set(hotkey.rawValue, forKey: "hotkey")
        d.set(talkMode.rawValue, forKey: "talkMode")
        d.set(clickToTalk, forKey: "clickToTalk")
        d.set(voiceProcessing, forKey: "voiceProcessing")
    }

    var isTLS: Bool { server.trimmingCharacters(in: .whitespaces).hasPrefix("wss://") }

    /// No server, or wss:// with no pin: Settings must be filled in first.
    var needsSetup: Bool { ServerDefaults.needsSetup(server: server, pin: tlsPin) }

    /// Why the app won't connect with these settings, or nil.
    var problem: String? { ServerDefaults.problem(server: server, pin: tlsPin, allowPlain: allowPlain) }

    /// The pin to check, for a wss:// server; nil for ws://.
    var pin: String? { isTLS ? CertPin.normalize(tlsPin) : nil }

    /// The device endpoint, or nil if the server URL isn't ws:// or wss://.
    var deviceURL: URL? {
        let base = server.trimmingCharacters(in: .whitespaces).trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        guard base.hasPrefix("ws://") || base.hasPrefix("wss://"),
              var c = URLComponents(string: base + "/v1/device"), c.host != nil else { return nil }
        c.queryItems = [URLQueryItem(name: "name", value: deviceName)]
        return c.url
    }
}

/// The device token, as a generic password in the login keychain. Its value never goes to a log.
enum Keychain {
    static let service = "com.ryangregg.nightstand-voice"

    private static var query: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
         kSecAttrAccount as String: deviceName]
    }

    static func token() -> String? {
        var q = query
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess, let d = out as? Data else { return nil }
        let s = String(decoding: d, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        return s.isEmpty ? nil : s
    }

    @discardableResult
    static func setToken(_ token: String) -> Bool {
        let t = token.trimmingCharacters(in: .whitespacesAndNewlines)
        SecItemDelete(query as CFDictionary)
        guard !t.isEmpty else { return true }
        var q = query
        q[kSecValueData as String] = Data(t.utf8)
        q[kSecAttrLabel as String] = "Nightstand Voice device token (\(deviceName))"
        let status = SecItemAdd(q as CFDictionary, nil)
        if status != errSecSuccess { log.error("keychain: could not save the token (status \(status))") }
        return status == errSecSuccess
    }
}
