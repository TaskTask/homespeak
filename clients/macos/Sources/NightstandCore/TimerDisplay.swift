// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import Foundation

/// One line in the popover's timer list.
public struct TimerRow: Equatable, Identifiable {
    public var id: String
    public var title: String       // "Pasta timer", "8 AM alarm"
    public var detail: String      // "4:59", "1:02:03", "Ringing"
    public var ringing: Bool
    public var isAlarm: Bool
}

public enum TimerDisplay {
    /// Seconds left as m:ss or h:mm:ss, rounded up (a timer shows 0:01 until it rings, never 0:00 early).
    public static func countdown(_ seconds: Double) -> String {
        let s = max(0, Int(seconds.rounded(.up)))
        let h = s / 3600, m = (s % 3600) / 60, sec = s % 60
        func two(_ v: Int) -> String { v < 10 ? "0\(v)" : "\(v)" }
        return h > 0 ? "\(h):\(two(m)):\(two(sec))" : "\(m):\(two(sec))"
    }

    /// Ringing first, then soonest first. `rang` holds ids this device is ringing (it may ring before the server's
    /// list says so); `serverNow` is the local clock plus the welcome offset.
    public static func rows(_ timers: [TimerInfo], serverNow: Double, rang: Set<String> = []) -> [TimerRow] {
        timers.map { t in
            let ringing = t.ringing || rang.contains(t.id) || t.endsAt <= serverNow
            return TimerRow(id: t.id, title: capitalized(t.name), detail: ringing ? "Ringing" : countdown(t.endsAt - serverNow),
                            ringing: ringing, isAlarm: t.isAlarm)
        }
        .sorted { a, b in
            if a.ringing != b.ringing { return a.ringing }
            let ea = timers.first { $0.id == a.id }?.endsAt ?? 0, eb = timers.first { $0.id == b.id }?.endsAt ?? 0
            return ea < eb
        }
    }

    static func capitalized(_ s: String) -> String {
        guard let f = s.first else { return s }
        return f.uppercased() + s.dropFirst()
    }

    /// "Rain · 29:59 left" / "Rain" for the sleep sound line.
    public static func soundLine(name: String, endsAtLocal: Double?, now: Double) -> String {
        guard let e = endsAtLocal else { return name }
        return "\(name) · \(countdown(e - now)) left"
    }
}
