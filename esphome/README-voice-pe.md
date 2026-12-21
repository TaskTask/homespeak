# The Voice PE as a Homespeak voice device

Firmware that turns a [Home Assistant Voice Preview Edition](https://www.home-assistant.io/voice-pe/) (ESP32-S3 with
an XMOS XU316, like the Satellite1) into a Homespeak voice device, built the same way as the Satellite1's
([README.md](README.md)): Nabu Casa's own ESPHome config, pinned to a release, drives the hardware; their Home
Assistant voice assistant and Sendspin are taken out; and our `components/homespeak` speaks Homespeak's protocol.
Pairing, the link, timers, sleep sounds and the wake chime work as on the Satellite1. Not tried on the hardware yet.
The plan is [docs/plans/voice-pe.md](../docs/plans/voice-pe.md) (#29).

| File | What it is |
|---|---|
| `voice-pe.yaml` | The 16 MB unit (sold as `home-assistant-voice`): their config as a package (`voice_pe_ref`, now `26.11.0`), then ours |
| `voice-pe-8mb.yaml` | The 8 MB unit (`ha-voice-8mb`): the same build with the smaller flash, board `voice-pe-8mb` |
| `voice-pe/strip_ha_voice.yaml` | Takes out `voice_assistant:`, Sendspin and the automations that used them |
| `voice-pe/homespeak.yaml` | The homespeak component, its speaker input on their mixer, the wake words, the button, the dial, the jack and the LED ring |

## Build

The same ESPHome as the Satellite1 (2026.10.2). From this directory (no ESPHome native OTA unless you ask for it,
as on the Satellite1: [README.md, "OTA"](README.md#ota)):

```bash
esphome compile voice-pe.yaml          # or voice-pe-8mb.yaml
```

The firmware is `.esphome/build/voice-pe/build/firmware.factory.bin` (USB) and `firmware.ota.bin` (sent over the air to the stock firmware, below, or later by the signed pull path). CI builds
both sizes beside the Satellite1 (`.github/workflows/satellite1.yml`, artifacts `voice-pe-homespeak-firmware` and
`voice-pe-8mb-homespeak-firmware`), and on main puts them in the same signed release. The device says
`fw: voice-pe-<commit>` (or `voice-pe-8mb-<commit>`) and the same `board` in its hello.

- **Which unit?** The name it had in Home Assistant: `home-assistant-voice-xxxxxx` is 16 MB, `ha-voice-8mb-xxxxxx` is
  8 MB. Over USB, `esptool.py flash_id` says it too. The wrong one won't boot right: flash the matching file.
- **The device ID** is `voice-pe-` and the last six hex digits of the Wi-Fi MAC (both sizes), never configured.
- **The pin and the server**: as on the Satellite1 (`homespeak_pin`, `homespeak_server`).
- **Pinned**: their config, their sounds and their `voice_kit` component all come from `voice_pe_ref` (their own
  config takes `voice_kit` and the sounds from their dev branch). Their 26.11.0 also takes ESPHome's `api`,
  `micro_wake_word` and `voice_assistant` from an ESPHome dev commit (for Home Assistant's wake word verification),
  which needs a newer ESPHome than 2026.10.2; this build takes those back from ESPHome 2026.10.2 itself. Their
  26.12.0 needs ESPHome 2026.12: both boards move together when the ESPHome pin is bumped.

## First flash

Nothing is flashed without Ryan's approval.

- **Over the air from the stock firmware** (no hands needed): the stock firmware has ESPHome OTA with no password.
  ESPHome only uploads over the network with a config that has OTA, so send the CI image with the local OTA config
  (the password is only for the upload tool; stock asks for none): `HOMESPEAK_OTA_PASSWORD=unused esphome -s
  homespeak_ota ota/local.yaml upload voice-pe.yaml --device <its IP> --file firmware.ota.bin`. Wi-Fi is kept (ESPHome keeps Improv's Wi-Fi in its own slot),
  and the image (about 3.1 MB, smaller than stock's 3.2 MB) goes into the other app slot of the partition
  table already on the device. If Home Assistant set an API encryption key, it
  also authenticates OTA: upload with that key from Home Assistant's ESPHome Device Builder instead.
- **Over USB-C** (someone at the device): back it up first, `esptool.py --chip esp32s3 --port /dev/ttyACM0
  read_flash 0 0x1000000 voice-pe-backup.bin` (`0x800000` for 8 MB), then `esphome run voice-pe.yaml --device
  /dev/ttyACM0`. Hold the center button while plugging in if it won't enter the bootloader.
- **Wi-Fi** if it has none: Improv over USB serial, or over Bluetooth (press the center button to allow it).
- The XMOS keeps the stock FFVA firmware (v1.3.1, flashed by their `voice_kit` only when the version differs).

## Back to stock

- A CI build has no OTA, so going back is over USB (or by the signed pull path, once it exists). Only a local
  build with native OTA can be sent their `home-assistant-voice-esp32s3.ota.bin` (or `ha-voice-8mb-esp32s3.ota.bin`)
  from [their release](https://github.com/esphome/home-assistant-voice-pe/releases) over the air, with its password.
- USB: Nabu Casa's [web installer](https://esphome.github.io/home-assistant-voice-pe/) (Chrome or Edge), or
  `esptool.py write_flash 0 voice-pe-backup.bin`.
- The XMOS needs nothing: it is on their firmware already.

## Home Assistant too

The ESPHome API stays on: Home Assistant can keep the device for its entities (Mute, Wake sound, the LED ring, the
button events, the wake word sensitivity, the media player for music over HTTP). Its voice goes to Homespeak only;
Home Assistant's Assist satellite for it goes away. The API's key can be set only in the first 15 minutes after a
boot (`provisioning:`), as on the Satellite1.

## Using it

| | What happens |
|---|---|
| Wake word | "Okay Nabu", "Hey Jarvis" or "Hey Mycroft" (microWakeWord on the XMOS's wake-word channel); their "Wake word sensitivity" select sets the cutoffs |
| "Stop" | While a timer rings or a reply plays |
| Center button, once | Stops a ring, or acknowledges an urgent alert (#95), or ends the turn, or (idle) starts a turn with no wake word |
| Center button, twice | Snooze; also their `double_press` event |
| Center button, three times | Only their `triple_press` event |
| Center button, held 1 s | Says the pairing code again (while pairing); their `long_press` event |
| Center button, held 22 s | Factory reset on release (a warning at 10 s); erases the Homespeak token too |
| Dial | Volume; with the button held, the LED ring's colour |
| Side mute switch | Mutes the mics; the device tells Homespeak (`mute`) |
| 3.5 mm jack | Their DAC moves the sound to the jack; their LED flash and sound when plugged or unplugged |

### The LED ring

Their effects, mapped from Homespeak's state (`control_leds` in `voice-pe/homespeak.yaml`):

| State | Ring |
|---|---|
| XMOS failed to start | their red X |
| Improv, starting | their own |
| No Wi-Fi | their red twinkle ("no connection") |
| Button held, jack plugged or unplugged, dial turned | their own |
| Pairing | amber twinkle |
| Offline (no link to Homespeak) | purple twinkle |
| Woken, listening, thinking, speaking, error | their waiting, listening, thinking, replying, error |
| Timer ringing, timer running | their timer ring, timer tick (the last minute pulsing, #95) |
| Doorbell, urgent alert (protocol 1.7, #95) | one white sweep with the bell twice; a slow red glow until "OK" or the button |
| Muted (or volume 0) | their muted |

## Differences from the Satellite1

- No XMOS flasher of our own to wait for: their `voice_kit` updates the XMOS during setup and holds the rest of setup
  until it is done, so start-up ends once Homespeak has been tried.
- Their config started microWakeWord only when Home Assistant connected; here it starts at the end of start-up.
- Three wake words instead of two, and the sensitivity select.

## Status

Validated and built (CI); **not yet flashed or tried on the hardware**. Next: find which unit it is, flash it (with
approval), pair, then a wake word, a turn, a timer, the chime, a sleep sound, the jack, the dial and the LED states.
