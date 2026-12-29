# The Satellite1 as a Homespeak voice device

Firmware that turns a [FutureProofHomes Satellite1](https://futureproofhomes.net) (ESP32-S3 with the XMOS XU316
audio HAT) into a Homespeak voice device: it pairs on the Devices page like the screens, talks to Homespeak over
wss:// with the server's certificate pin built in, and does wake words, turns, replies, timers, the wake chime and
sleep sounds through its own speaker. Not tried on the hardware yet (see [Status](#status)).

The Home Assistant Voice PE is built the same way from the same component: [README-voice-pe.md](README-voice-pe.md).

How it is put together (path B of the Satellite1 research, #49): FutureProofHomes' own ESPHome config,
pinned to a release, drives the hardware (and flashes the XMOS firmware on first boot); their Home Assistant voice
assistant is taken out; and our ESPHome component, `components/homespeak`, speaks Homespeak's protocol
([docs/protocol.md](../docs/protocol.md)).

| File | What it is |
|---|---|
| `satellite1.yaml` | The device: FutureProofHomes' config as a package (`satellite1_ref`, now `v0.2.2`), then ours |
| `homespeak/strip_ha_voice.yaml` | Takes out `voice_assistant:` and the automations that used it |
| `homespeak/homespeak.yaml` | The homespeak component, its speaker input on their mixer, the wake words, buttons and LED ring |
| `components/homespeak/` | The component. `homespeak.*` and `ws_link.*` are the ESP-IDF side (the link, pairing, mic, speaker, a worker task); the rest is portable C++ (protocol, mixer, sounds, pairing rules) |
| `components/homespeak/assets/` | Clips built into the firmware: the three wake chimes, and "Homespeak pairing code:" and the digits (`tools/satellite1/make_assets.py`) |
| `tests/` | Host tests of the portable part (`tests/run.sh`, g++ with ASan and UBSan); `fixtures/` are the hellos it sends, replayed against the server by `tests/test_pairing.py` |

## Build

ESPHome 2026.10.2 (the version FutureProofHomes' v0.2.2 pins). From this directory:

```bash
pip install esphome==2026.10.2
esphome compile satellite1.yaml
```

### OTA

No build has ESPHome native OTA unless you ask for it, and CI never does (`ota/off.yaml`, the default
`homespeak_ota`): a password built into a published image could be read by anyone who downloads it and used to push
firmware to the device over the LAN. CI checks every image for that (`tools/firmware/check_no_ota.py`: a canary
password, and ESPHome's OTA code). Updates move to the signed pull path
([docs/plans/firmware-updates.md](../docs/plans/firmware-updates.md)); until then a device on a CI build is updated
over USB. For a build of your own with native OTA, the password comes from the environment, and the image is then
yours alone (never publish it):

```bash
HOMESPEAK_OTA_PASSWORD='<a long random string>' esphome -s homespeak_ota ota/local.yaml run satellite1.yaml
```

USB flashing doesn't use OTA (it goes through the ESP32-S3's ROM bootloader), so it works the same with or without
it.

The firmware is `.esphome/build/satellite1/build/firmware.factory.bin` (first flash) and `firmware.ota.bin`
(updates). CI builds it on every change under `esphome/` (`.github/workflows/satellite1.yml`, GitHub-hosted runners
only) and keeps both as the `satellite1-homespeak-firmware` artifact.
On main it also publishes the OTA image as a signed GitHub release (`firmware-<run>-<attempt>`, the newest 10 kept)
that Homespeak's Devices page compares each device's firmware with
([docs/plans/firmware-updates.md](../docs/plans/firmware-updates.md)). CI builds with the commit as the version, so the
device says `fw: satellite1-<commit>` and `board: satellite1` in its hello (protocol 1.3); a local build says
`satellite1-dev` (`-s homespeak_fw_version <v>` to set it). CI also builds in its run number
(`-s homespeak_fw_build <n>`, 0 locally): an update from Homespeak must come from a later build.

**Updates from Homespeak** (Devices page → Firmware → Update, approved by Ryan; [protocol](../docs/protocol.md#firmware-updates)):
- **The offer.** Homespeak sends `fw.offer` on the device link. `fw_offer.cpp` checks the release manifest's
  Ed25519 signature with the release key in the firmware (Monocypher, vendored), finds the `satellite1`/`std`
  image in it, and requires the offer to name exactly that image.
- **When it refuses.** During a turn or a ringing timer, while the running image is on trial, and for a build at or
  below the last one written or this image's own (NVS `hs_fw`).
- **The download.** The worker fetches the image from the link's own server over the same pinned TLS, with the
  device's token. It writes the image into the other OTA slot with ESP-IDF's `esp_ota_*`, not ESPHome's `ota:`, so
  it needs no OTA password. It checks the signed sha256 before the image becomes bootable. A turn, a ringing timer,
  `fw.cancel` or the link dropping stops it.
- **The trial.** The new image boots unconfirmed: the component turns on the bootloader's rollback itself
  (`CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE`). It confirms the image after 60 s connected to Homespeak, and rolls it
  back at 5 minutes if that hasn't happened. A crash before then also rolls back. `fw.state` tells Homespeak which
  happened. ESPHome's safe_mode is told to wait 6 minutes and not to count a clean restart as a good boot, so it
  never confirms an image that can't reach Homespeak.
- **Older bootloaders.** A Satellite1 whose bootloader was built without rollback needs one USB flash of a build
  with this component first.

- **The certificate pin** (`homespeak_pin`) is the full SHA-256 of Homespeak's certificate, the one every client
  pins. It is not secret (the server logs it and `/healthz` shows it). To build for another Homespeak:
  `esphome -s homespeak_pin <64 hex digits> compile satellite1.yaml`.
- **The server**: found by its mDNS advert (`_homespeak._tcp`, only one whose `pin` TXT matches the built-in pin).
  If the device can't see the advert (another VLAN), build with `-s homespeak_server wss://<host>:8766`.
- **The device ID** is `satellite1-` and the last six hex digits of the Wi-Fi MAC (as ESPHome's own name suffix).
  It is never configured: the prefix comes from the board.

## First flash and Wi-Fi

1. **Back up what's on it** first: `esptool.py --chip esp32s3 --port /dev/ttyACM0 read_flash 0 0x1000000
   satellite1-backup.bin` (16 MB, a few minutes).
2. Flash by USB-C: `esphome run satellite1.yaml --device /dev/ttyACM0` (or `esptool.py write_flash 0x0
   firmware.factory.bin`). On first boot the ESP32 flashes the XMOS firmware that comes with FutureProofHomes'
   release (the ring shows it); leave it powered.
3. **Wi-Fi first, nothing else**: give it Wi-Fi with Improv, over USB serial right after flashing
   (`esphome run` asks) or over Bluetooth (the ring breathes blue; press the Action button to allow it). No Wi-Fi
   is in the YAML.
4. Then pairing ([below](#pairing)). Updates after that: over USB the same way (`--device /dev/ttyACM0`; without
   `--device`, `esphome run` would try OTA, which a CI build doesn't have), or OTA with a local build ([OTA](#ota)).

FutureProofHomes' Sendspin (Music Assistant's streaming) is taken out: it let anything on the network play through
the speaker with no pairing. Home Assistant can still play through the media player over the API.

ESPHome's native API stays on (FutureProofHomes' sensors, the radar, Home Assistant if you want them there). Its key
can be provisioned at runtime only in the first 15 minutes after a boot (`provisioning:`), since on a build with
native OTA it also guards OTA.

## Pairing

Once on Wi-Fi with no token, the device finds Homespeak and opens `/v1/pair` (kind `voice`, model `satellite1`).
It **says the code through its speaker** ("Homespeak pairing code: 1 2 3 4 5 6") and logs it with the server's
short pin; the ring twinkles amber while it waits. On the Devices page the banner says "A new Satellite1 wants to
join"; check the code it said, and that the pin the page shows is the server's (the device only connects to the
built-in pin anyway), then approve. Hold the Action button for a second to hear the code again.

The device keeps the token only if it is for its own ID and the server's full pin is the built-in one; it keeps the
token in flash (NVS). If Homespeak refuses the token three times in a row, or the device is removed on the Devices
page, it forgets the token and pairs again. A rejected request waits for a press of the Action button. A factory
reset (hold the Action button 22 s) erases the token too; the device ID stays.

## Using it

| | What happens |
|---|---|
| Wake word | "Hey Jarvis" or "Okay Nabu", on the device (microWakeWord on the XMOS's wake-word channel). The chime is the one set on the Devices page (Activation sound), played at once from the firmware's own copy. While a timer or alarm rings, the wake word holds the ring so what follows reaches it ("Hey Jarvis, add a minute", "Hey Jarvis, snooze", "Hey Jarvis, stop"); nothing said and it rings again (D143) |
| "Stop" | While a timer rings or a reply plays: stops it, no wake word |
| Action button, once | Stops a ring, or ends the turn, or (idle) starts a turn with no wake word |
| Action button, twice | Snooze (alarms come back in 9 minutes) |
| Action button, held 1 s | Says the pairing code again (while pairing); logs the device ID |
| Hardware mute switch | Mutes the mics in the XMOS; the device tells Homespeak (`mute`) |
| Volume buttons | FutureProofHomes' volume, for everything |

The speech channel (XMOS channel 0, echo cancelled) runs whenever the link is up and the device isn't muted: the last
1.5 s is kept in a 48 KB ring in PSRAM and sent with a wake, then the live mic, before the server opens the turn, so
"hey Jarvis, what time is it?" works in one breath (protocol 1.4, [the pre-roll](../docs/protocol.md#the-pre-roll),
#82). Nothing leaves the device until a wake. The ring is taken from PSRAM once, before the first hello
(`heap_caps_malloc(MALLOC_CAP_SPIRAM)`; internal RAM has about 38 KB free once linked, and build d1d1b49, which took
it from there, aborted at every boot). The log says which: "pre-roll on: a 1.5 s ring (48 KB) in PSRAM", or
"pre-roll off: no PSRAM for its 48 KB ring", and then the device sends no `caps.preroll` and opens the mic only at
`turn_start`, as before 1.4. The same holds for the Voice PE (the same component).

Timers ring on the device from their end time (offline too) and are reported with `timer.rang`. The last timers
list, the timers stopped on the device, and the server's clock (as an offset from the wall clock) are kept in NVS
(`hs_state`, #28), so after a restart with Homespeak down the device still rings them, as soon as it has a wall
clock: SNTP (`time: sntp` in homespeak.yaml: the LAN gateway first, which most home routers answer and which
stays reachable when the internet is down, then pool.ntp.org), or the RTC, which keeps the time it took from
Homespeak through a software, panic or watchdog restart. With neither (a power cut, no NTP, Homespeak down) the
timers wait for Homespeak, never ringing against a guessed time. Sleep sounds come
from `sound.fetch` (same origin, same pinned TLS, the full SHA-256 checked) or are generated on the device (surf, fan, brown,
pink); they are kept in PSRAM only (no free partition), so a restart fetches them again. Downloads share 3 MB: the
least recently played go first (never the one playing), and the device tells the server (`sound.dropped`), which
fetches one again when it is wanted. A timer nobody stops rings for 5 minutes (an alarm 10), as on the server, and
then stops showing on the ring too.

**Music** (protocol 1.9, [Music](../docs/protocol.md#music), D120). The device says `caps.media` in its hello
(`media:` in homespeak.yaml: FLAC, MP3 and WAV, 44.1 and 48 kHz, stereo, 7 s of buffer), and Homespeak plays its
music on FutureProofHomes' HTTP media player: `media.play` gives a URL on the host the link came in on
(`media_url_ok`: `/media/<id>`, any port, no other host), fetched over plain http on the server's plain port, so the
board opens no second TLS session. Plain http isn't authenticated, and ESPHome's media source follows redirects
(the server never sends one): someone on the LAN could change the music, nothing else. The stream's buffer is 1 MB in PSRAM, its task's stack too. The music's volume
(`media.volume`, 0-10) is not the player's (that is the DAC's, shared with replies and sleep sounds): it turns the
music's own mixer input down, 3 dB a step from 10, and only while Homespeak's music plays. A turn, a reply, a cue or
a ring ducks it 20 dB more; it isn't paused. The player's state goes back as `media.state`; a stream that hasn't
started 15 s after `media.play` is an error, and the link going stops the music (the next link plays nothing until
told). Home Assistant can still play on the player as before, and its music is ducked during a turn.

### The LED ring

FutureProofHomes' effects, mapped from Homespeak's state (`control_leds` in `homespeak/homespeak.yaml`):

| State | Ring |
|---|---|
| XMOS flashing, Improv | FutureProofHomes' own |
| Starting, or no Wi-Fi | a dim blue twinkle (8%), so a restart in the night doesn't light a dark room |
| Pairing (waiting for approval) | amber twinkle |
| Offline (no link to Homespeak) | a dim purple twinkle (10%) |
| Woken, waiting for the turn | their "waiting for command" |
| Listening | their listening |
| Thinking | their thinking |
| Speaking | their replying |
| Timer ringing | their timer ring |
| Error (turn failed, or a wake with no link) | their error, 2 s |
| Doorbell (protocol 1.7 `doorbell`, #95) | one white sweep round the ring, 1.2 s, with the bell twice |
| Urgent alert up (1.7 `notice`, #95) | a slow red glow until "OK" or the Action button (one press acknowledges it everywhere; a ring is stopped first). Normal and info alerts show nothing |
| Timer running | their timer tick (the first timer's progress); its last minute, the arc pulsing |
| Muted | their muted |

## Decisions

- **Wake word on the device (microWakeWord), not on the server.** Nothing leaves the room until a wake word is
  heard, which is how every Homespeak device works; the models FutureProofHomes ships are already tuned for the
  XMOS's dedicated wake-word channel; and server-side detection would mean streaming every room's audio all the time
  over Wi-Fi. microWakeWord gives no score, only a detection above its own cutoff, so the device reports a fixed
  0.9: above the server's floor (0.5), and a confident wake when two devices hear the same one.
- **Echo cancellation is not reported** (`aec: false` in `hello`) until it has been tried in the room: the XMOS
  cancels echo of what plays through the Satellite1's own speaker, which should be enough, but it is unmeasured.
- **The mic is boosted x4 (+12 dB) by the component, with a limiter** (`mic_gain`, `components/homespeak/micgain.*`),
  not by ESPHome's `gain_factor`. Channel 0 (the XMOS's processed speech) comes out quiet: in the room on Dec 20 the
  misheard turns peaked at -33 to -54 dBFS, and a loud one at -8 dBFS was heard perfectly. `gain_factor` clamps, so at
  x4 that loud turn (+4 dBFS) would have been clipped; the limiter instead turns a loud word down as a whole (no
  look-ahead: it drops the gain at the sample that would pass -1 dBFS and recovers over 150 ms), so nothing passes
  -1 dBFS and nothing clips. FutureProofHomes boosts only the wake-word channel (`gain_factor: 6`), which stays theirs.
- **Its health goes in every hello** (`diag`: Wi-Fi RSSI, the access point's BSSID and channel, the reset reason,
  uptime, free internal RAM, its low point and its largest free block, free PSRAM, Wi-Fi drops and links since
  boot). The server logs it in one line at each connect and the Devices page shows it under Hardware. While linked
  the device also sends it as a `diag` message (protocol 1.10, #166) every 10 minutes and 5 s after a sleep sound
  starts or stops or a sound download ends, so the server's log shows where internal RAM goes.
- **Why a link ended** (protocol 1.13, Dec 25 2026): the next hello's `diag.drop` has the reason (the WebSocket client's error type, the socket's errno and the TLS error, or `wifi`, `server <code>`, `silent`), internal RAM at that moment and what was going on (a turn, a reply, music, a sleep sound). `diag.heap_min_during` says what was going on when internal RAM hit its lowest since boot.
- **Network buffers and audio stacks in PSRAM** (#166, Dec 26 2026): `CONFIG_SPIRAM_TRY_ALLOCATE_WIFI_LWIP`, so
  Wi-Fi's dynamic RX buffers and lwIP's pbufs come from PSRAM first (with Wi-Fi's static pools kept small: 10 RX, a BA
  window of 6, 8 TX; the option's own defaults would put about 36 kB more in internal RAM for good), and `task_stack_in_psram` on the mixer and the three
  resamplers (FutureProofHomes' two and ours). Typed on the bench, music starting as a sleep sound stopped took internal
  RAM's low point to 1 kB (`heap_min_during` `turn,music`); the #137 TLS and send failures came at 9 kB.
- **What ended a turn** (protocol 1.14, Dec 25 2026): the device's `turn_end` says `by`, `stop_word` (the stop word heard while a reply played) or `button`, so the server's log and the turn log say why a turn was cut short. A typed `turn it down` came back `ok: false` with its reply played and no reason anywhere: the turn had ended while the reply's last part still played.
- **A stricter stop word over music** (Dec 25 2026): while Homespeak's music plays, ducked under a reply or not, the stop model's probability cutoff is 0.85 instead of its own 0.5 (playing or buffering: on a skip the old track can still be heard) (`Satellite::kStrictStopCutoff`, set from `stop_word_cutoff` in the YAML's `on_state_change`). At 0.5 a song, or a reply over it, set it off about once in 25 typed turns; with no music it is as before.
- **The stop word while it thinks** (Dec 26 2026): the stop model also listens while the device is thinking, before the reply's first audio, so a "stop" said then cancels the turn as one during the reply does. A bare "stop" 0.3 s before the reply went unheard. Over music it still needs 0.85.
- **Sends never wait on the main loop** (Dec 25 2026): what goes to Homespeak is queued (24 kB, about 0.6 s of mic audio) and a task of its own sends it, with 3 s for each send. esp_websocket_client gives the whole link up when a send can't get room on the socket in time, and the main loop's 50 ms for mic audio was short enough for a busy Wi-Fi link (music streaming in) to end the link. A stall now drops the oldest mic audio instead, and the wake's pre-roll goes out no faster than the queue takes it.
- **Reply audio up to 2 s ahead.** The device holds 4 s of reply speech (128 kB of PSRAM, already allocated) and says
  so (`caps.playout_s`); the server sends up to half of that ahead instead of the 400 ms every other device gets, so a
  Wi-Fi stall shorter than about 2 s no longer breaks a reply up. No extra RAM.
- **The pin is built in**, so there is no trust on first use: the device can't be paired to another server.
- **FutureProofHomes' config as a package, not a fork**, pinned to a release: their XMOS firmware, pins and fixes
  come with a bump of `satellite1_ref`. Their full `satellite1.yaml` is not used (it would let their update
  server replace this firmware).

## The v1 hardware

FutureProofHomes' config has one build for every revision: the same pins and the same XMOS firmware (v1.1.0 in
v0.2.2). Nothing is v1-only. What differs on v1:

- the radar: the first Satellite1 has its LD2410 or LD2450 mounted directly (the config detects which); only the
  Satellite1.1 HAT has the 4-pin cable;
- the speaker crossover: FutureProofHomes' newer releases add an EQ profile ("Red Crossover (before 9/26)") for the
  first enclosures; v0.2.2 has no profile choice;
- the temperature and light sensors sit where the board's heat reaches them on early units (FutureProofHomes' FAQ).

## Status

Built and tested on the host; **not yet flashed or tried on the hardware** (Ryan's v1 dev kit). Next: back up and
flash it, Wi-Fi, pair, then a wake word, a full turn, a timer, the chime, a sleep sound and the LED states.
