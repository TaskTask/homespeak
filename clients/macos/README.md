# Nightstand Voice for macOS (voice-mac)

A menu bar app that is a voice satellite and a small screen for the voice server, so every capability can be
tried from a MacBook's own mic and speakers, without the nightstand hardware (#18). It speaks the same device
protocol as the laptop client ([docs/protocol.md](../../docs/protocol.md)) as its own device, `voice-mac`, and
asks for the screen's messages too (`caps.display`), so it shows what the nightstand screen would.

- **Talk:** a global hotkey (⌥ Space by default; push-to-talk or press-to-toggle, in Settings), a click on the
  menu bar icon (opens the popover and starts listening; right-click only opens it), or Talk in the popover.
  In toggle mode a second press stops listening (or stops a reply that's playing) and the follow-up listens
  hands-free; in push-to-talk mode the mic is only open while the key is held, follow-up included.
- **Audio:** AVAudioEngine with Apple's voice processing (echo cancellation and noise suppression) on by default,
  so the mic stays open over the built-in speakers (`caps.aec: true`); turn it off in Settings to fall back to the
  laptop client's mic gating. The mic is resampled to 16 kHz mono PCM; replies, timer and alarm rings, reminder
  chimes, announcements and sleep sounds play through one mixer with the same fades, ducking (18 dB under a turn or
  a ring) and sleep timer as the laptop client. Sleep sounds are fetched from the server as `.nsnd` files (checked
  against the server's hash, only from the server's own address) and cached in `~/Library/Caches/NightstandVoice`;
  surf, fan, brown and pink noise are generated locally from the same recipes as `sounds.yaml`.
- **Popover:** connection, the mic level, what was heard as it streams, the reply, safe-mode refusals, running
  timers and alarms with countdowns (Stop on a ringing one, Snooze 9 min on a ringing alarm), and the sleep sound
  with its sleep timer (Stop).
- **Settings** (gear in the popover): Pair with Homespeak (below); under Advanced, the server URL, certificate pin,
  "Allow plain ws://" (off) and a typed-in device token, for setting it up by hand; the hotkey and its mode,
  click-to-talk, and echo cancellation. The token is kept in the login Keychain, never in a file or a log.
- **Protocol:** its hello says protocol 1.0 (`proto`); if the server speaks another major it closes the link and
  the popover says to update the app.

## TLS (wss://) and the certificate pin

From 0.3.0 the app connects over `wss://` and accepts only the certificate whose SHA-256 is the pin in Settings,
for the link and for sound downloads, and nothing else; with a wrong pin it doesn't connect and logs the
certificate it saw. The pin isn't a secret. The app has no built-in server or pin: until both are set, the popover
says to set them. Set Server to the server's `wss://` address (e.g. `wss://homespeak.example.lan:8766`) and
Certificate pin to the SHA-256 that `voice-server tls` prints there (or the `tls:` line in its log; the `AB:CD:…`
or the plain hex form). See
[docs/protocol.md](../../docs/protocol.md#tls-and-the-certificate-pin).

**Updating from 0.2.x:** a saved Server of `ws://<host>:8765` moves to `wss://<host>:8766` by itself; if Settings has no pin, the popover opens Settings
and asks for it. Then check that the popover says Connected. Any other `ws://` address is refused until it is changed to `wss://` (or "Allow plain ws://" is turned
on, which only works while the server keeps plain ws:// open and sends the token and audio in clear).

## Install

1. Download `NightstandVoice-<version>.zip` from the
   repo's `macos-v<version>` release (or a CI run's
   artifact), unzip, and move `NightstandVoice.app` to Applications.
2. It is ad-hoc signed, not notarized: the first open needs right-click › Open, or System Settings › Privacy &
   Security › Open Anyway. (Or `xattr -dr com.apple.quarantine /Applications/NightstandVoice.app`.)
3. Allow the microphone when asked. Each new build has a new ad-hoc signature, so macOS asks again for the mic and
   the Keychain ("Always Allow") after an update.
4. Pair it (below), in the popover's Settings.

## Updates (0.4.1)

From 0.4.1 the app updates itself with [Sparkle 2](https://sparkle-project.org), as the ASB Approver app does. Once
a day it reads the latest `macos-v*` release's `appcast.xml`, downloads a newer build, and installs it and relaunches
as soon as nothing is going on (no turn, no ringing timer or alarm, no sleep sound). Settings shows the version and
**Check for Updates…** to look now. 0.4.0 and older have no updater: install 0.4.1 by hand once (above).

The app is ad-hoc signed, so the update's trust is its EdDSA signature: Sparkle installs a zip only when it is
signed with the key whose public half is `SUPublicEDKey` in `Support/Info.plist`. CI signs each published zip with
the `SPARKLE_ED_PRIVATE_KEY` repo secret (a backup is in the secret broker as `homespeak-sparkle-ed-key`); a main
build without the secret publishes nothing. The private key is as sensitive as the release itself: whoever holds it
can push code to every installed app. After an update macOS still asks again for the mic and the Keychain (a new
ad-hoc signature). A build from `scripts/bundle.sh` without `BUILD_NUMBER` is `<version>-dev` and never updates.

The mic stays open (the orange dot shows) while the app runs, so voice processing can keep its echo model; audio
only goes to the server while a turn is open.

## Pairing (0.4.0, #38)

Like the firmware ([docs/adding-a-device.md](../../docs/adding-a-device.md)), the app finds the server and pairs
with a code; no address, pin or token to type:

1. Settings lists the Homespeak servers advertising `_homespeak._tcp` on the network (macOS asks once for Local
   Network access: allow it). Click **Pair** beside one. If none shows up (the server's advert is off, e.g.
   `HOMESPEAK_MDNS=off`, or doesn't reach this network), type its address (`homespeak.lan`, `192.168.1.20` or
   `host:port`; port 8766 by default) and click **Pair**; the pin field is optional.
2. The app reads the server's certificate. It must match the advert's short pin (or the pin typed in); with
   neither, the app takes it on first use. It then shows a 6-digit code and Homespeak's short pin.
3. On Homespeak's Devices page, check the page shows the same pin, then approve the request ("*Mac name* wants to
   pair") with that code as a voice device (a new one, or an existing device's voice slot).
4. The app asks whether you approved it yourself and the page showed the same pin; **Yes, keep it** (a server
   that answered in Homespeak's place could send a token nobody approved, so nothing is kept without this; a full
   pin typed in skips it).
5. The app keeps the token in the Keychain and the server and full pin in Settings, and connects as its hardware
   id: `mac-` and the last six hex digits of the Mac's hardware UUID. Nobody types or changes that ID.

Pairing again replaces the token. A typed-in token (Advanced) is the older `voice-mac` device's and ends the
pairing.

## Typing it in by hand (before 0.4.0)

`voice-mac` is a device in `voice.yaml` (room bedroom, no screen paired). It has its own token; never
give it another device's.

```bash
voice-server token voice-mac      # prints the token and its voice-mac=<sha256> entry
```

Keep the token somewhere safe, add the `voice-mac=<sha256>` entry to the server's `DEVICE_TOKENS`
(comma-separated with the others), restart the server, and paste the
token into the app's Settings. Until then the popover says the server refused the token (401); without the
voice.yaml entry it says the server doesn't know voice-mac (404).

## Build and test

CI (`.github/workflows/macos.yml`, macOS 15 runner, Xcode 16.4) runs the unit tests, builds a universal
(arm64 + x86_64) ad-hoc-signed app with the hardened runtime and the audio-input entitlement, uploads the zip as
an artifact and, on main, to the release `macos-v<VERSION>` with the signed `appcast.xml` that installed apps update
from. Locally on a Mac:

```bash
cd clients/macos
swift test                 # protocol encode/decode, audio framing, mixer, .nsnd/ADPCM, timers display, satellite, pairing
scripts/bundle.sh          # build/NightstandVoice.app and build/NightstandVoice-<version>.zip
```

`NightstandCore` (everything but the AppKit/AVFoundation shell) is plain Foundation, so its tests also run on
Linux: `docker run --rm -v "$PWD":/src -w /src swift:6.0-jammy swift test`.

Layout: `Sources/NightstandCore` (Wire: frames and JSON; Messages; Satellite: the protocol state machine, ported
from `src/homespeak/voice/laptop/client.py`; Mixer: from `laptop/mixer.py`; Sounds: `.nsnd`, ADPCM, resampling,
generated noise, the sound cache; TimerDisplay; Pairing: the advert, a typed-in address, pins and the pair link's
messages), `Sources/NightstandVoice` (AppDelegate: menu bar and popover; AppModel; AudioIO: the engine; Connection:
the WebSocket; Pair: the Bonjour browser and the pair link; Hotkey; Prefs, Keychain and the hardware id;
PopoverView), `Support`
(Info.plist, entitlements), `scripts/bundle.sh` (it embeds Sparkle.framework), `scripts/make_appcast.py` (the update feed). Bump `VERSION` for a
new release tag; every main build of the macOS app is a new update (its CFBundleVersion is the run number).
