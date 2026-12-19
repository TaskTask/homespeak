// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
import Carbon.HIToolbox
import Foundation

/// A global hotkey through Carbon's RegisterEventHotKey: it works from any app without Accessibility permission
/// and reports both key down and key up, which push-to-talk needs.
final class Hotkey {
    var onDown: () -> Void = {}
    var onUp: () -> Void = {}
    private var ref: EventHotKeyRef?
    private var handler: EventHandlerRef?
    private var down = false

    func register(_ key: (code: UInt32, modifiers: UInt32)?) {
        unregister()
        guard let key else { return }
        var types = [EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed)),
                     EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyReleased))]
        let me = Unmanaged.passUnretained(self).toOpaque()
        InstallEventHandler(GetApplicationEventTarget(), { _, event, user in
            guard let event, let user else { return OSStatus(eventNotHandledErr) }
            let hk = Unmanaged<Hotkey>.fromOpaque(user).takeUnretainedValue()
            let pressed = GetEventKind(event) == UInt32(kEventHotKeyPressed)
            DispatchQueue.main.async { hk.fire(pressed) }
            return noErr
        }, 2, &types, me, &handler)
        let id = EventHotKeyID(signature: OSType(0x4E53_5643), id: 1)     // "NSVC"
        let status = RegisterEventHotKey(key.code, key.modifiers, id, GetApplicationEventTarget(), 0, &ref)
        if status != noErr { log.error("hotkey: could not register (\(status)); another app may own it") }
    }

    private func fire(_ pressed: Bool) {
        if pressed {
            guard !down else { return }      // ignore key repeat
            down = true
            onDown()
        } else {
            guard down else { return }
            down = false
            onUp()
        }
    }

    func unregister() {
        if let ref { UnregisterEventHotKey(ref) }
        if let handler { RemoveEventHandler(handler) }
        ref = nil
        handler = nil
        down = false
    }

    deinit { unregister() }
}
