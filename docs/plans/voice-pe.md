# The Home Assistant Voice PE as a Homespeak voice device (plan, #29)

Status: built (esphome/README-voice-pe.md); not flashed. Decided Dec 20 2026: go ahead; Voice PE 26.11.0 on
ESPHome 2026.10.2; both flash sizes built (which one Ryan has isn't known yet); no flashing or OTA until confirmed.

What the build found that the plan didn't: their 26.11.0 takes `api`, `micro_wake_word` and `voice_assistant` from
an ESPHome dev commit that ESPHome 2026.10.2 can't load, so the build takes those three back from ESPHome 2026.10.2
(external_components, the last source wins); and their config starts microWakeWord only when Home Assistant connects,
so ours starts it itself.

The Voice PE is built like the Satellite1: an ESP32-S3 (16 MB flash, 8 MB octal PSRAM) and an XMOS XU316 doing the
audio processing. So it gets the same treatment as the Satellite1 (esphome/README.md): the vendor's own ESPHome config
pinned to a release as a package, their Home Assistant voice assistant taken out, and our `homespeak` component put in.

## What carries over unchanged

- **The whole `homespeak` component** (`esphome/components/homespeak`). It only uses ESPHome's generic
  `microphone::MicrophoneSource` and `speaker::Speaker`, so nothing in it is Satellite1-only: the wss:// link with
  the certificate pin built in, mDNS discovery, pairing on `/v1/pair` with the code spoken through the speaker, the
  token in flash, wake words reported to the server, replies, the wake chime, timers on the device, sleep sounds in
  PSRAM, ducking, and its host tests.
- **The way it's put together**: the vendor's YAML as a package at a pinned tag, a `strip_ha_voice.yaml`, then a
  `homespeak.yaml` that wires it in. Sendspin gets removed for the same reason as on the Satellite1: the Voice PE
  config has Sendspin too (`sendspin:`, a Sendspin media source and a group media player), so anything on the network
  could play through it with no pairing.
- **CI and releases**: a sibling of `.github/workflows/satellite1.yml` (GitHub-hosted runners), the same signed
  release feed (`tools/firmware/release.py`), and the device reports `board: voice-pe` in its hello (protocol 1.3).

## What differs

| Part | Satellite1 | Voice PE (stock 26.12.0) | What we do |
|---|---|---|---|
| XMOS firmware | FutureProofHomes' XMOS image, flashed by their `memory_flasher` | Nabu Casa's `voice_kit` component (I2C, reset on GPIO4) flashes `ffva_v1.3.1` (esphome/voice-kit-xmos-firmware) when the version differs | Keep their `voice_kit` as is, so the XMOS stays on the stock FFVA image. The start-up gate waits on `voice_kit` instead of `xflash`. Their config pulls `voice_kit` from `ref: dev` with `refresh: 0s` (unpinned); we override it to the release tag. |
| Mic channels | 0 = processed, 1 = wake word | `i2s_mics`, 16 kHz, 32-bit stereo: channel 0 = XMOS processed (AEC, noise suppression, AGC); channel 1 = the wake-word tap (no AGC; mWW uses `gain_factor: 4`) | Same as the Satellite1: `homespeak.microphone: i2s_mics, channels: 0`; microWakeWord stays on channel 1. |
| Speaker / DAC | Their mixer at 48 kHz | AIC3204 DAC (I2C), I2S out at 48 kHz 32-bit stereo, `mixing_speaker` with announcement and media inputs, internal amp enabled on GPIO47 | One more resampler (16 kHz mono to 48 kHz) and a third mixer input, as on the Satellite1. |
| 3.5 mm out | Line out + jack detect | Jack detect on GPIO17 (`jack_plugged`), the AIC3204 drives the jack; the stock jack actions also toggle Sendspin's delay | Keep the detect and the jack-plugged LED flash and chime; strip the Sendspin actions. Homespeak audio follows whatever the DAC routes to. |
| LED ring | FutureProofHomes' effects | 12 WS2812 on GPIO21 (`voice_assistant_leds`, a remapped partition), power on GPIO45; effects named "Waiting for Command", "Listening For Command", "Thinking", "Replying", "Error", "Timer Ring", "Timer Tick", "Muted or Silent", "Twinkle", ... | The same `control_leds` mapping from Homespeak's state (pairing: amber twinkle, offline: purple twinkle). Their "no HA connection" state checks `api_id.is_connected()`, which we drop: Home Assistant is optional. `first_active_timer` becomes `homespeak::LedTimer` as on the Satellite1. |
| Rotary dial | (volume buttons) | `rotary_encoder` on GPIO16/18: volume; with the button held, the LED hue; Sendspin group volume when that plays | Keep volume and hue; strip the Sendspin group branch. |
| Mute switch | Hardware mute through `satellite1_id` | Side slide switch on GPIO3 (`hardware_mute_switch`) plus a `master_mute_switch` template that also covers software mute (`i2s_mics` mute) | `muted: !lambda return id(master_mute_switch).state;`, and the device tells Homespeak (`mute`). |
| Button | Action button, `on_multi_click` | Center button GPIO0, `on_multi_click` (single, double, triple, long, easter egg), factory reset on a long hold | Same mapping as the Satellite1: one press = stop a ring, else cancel the turn, else talk; two = snooze; long = say the pairing code again; keep their factory reset (it erases the token too) and the `button_press_event` for HA. |
| Wake words | hey_jarvis, okay_nabu | okay_nabu, hey_jarvis, hey_mycroft, plus the internal stop word; a "Wake word sensitivity" select | Keep all three plus stop; keep the sensitivity select (the `id(va)` branch removed). |
| Voice assistant references | a few | More: `va` is used in the center button, the wake word, `apply_wake_word_sensitivity`, `activate_stop_word_once`, `timer_ringing`, `play_sound` and the media player's `on_state` | A bigger `strip_ha_voice.yaml` than the Satellite1's, the same `!remove` / `!extend` approach. |
| Flash variants | one | Two SKUs: 16 MB (`home-assistant-voice-xxxxxx`) and 8 MB (`ha-voice-8mb-xxxxxx`) | Build the 16 MB one; add 8 MB if Ryan's is that one (the name in Home Assistant tells). |
| ESPHome version | 2026.10.2 (FutureProofHomes v0.2.2) | 26.12.0 needs ESPHome >= 2026.12.0; 26.11.0 needs >= 2026.9.0 | Recommended: Voice PE 26.11.0 on ESPHome 2026.10.2, one toolchain for both boards; bump both together later. |

Server side (small): `voice-pe` added to the component's boards (`voice-pe-` + the last six hex digits of the Wi-Fi
MAC, never configured), to the release feed's boards for TaskTask/homespeak (`core/firmware.py`, `parse_fw`,
`board_from_fw`, `tools/firmware/release.py`), and to `MODELS` in the pairing page ("A new Voice PE wants to join").

## Licence

esphome/home-assistant-voice-pe is under the ESPHome License: its C++ (the `voice_kit` component) is GPL v3, its YAML
and Python are MIT (Copyright (c) 2019 ESPHome). As with FutureProofHomes' config: we don't vendor it, the build
fetches it at a pinned tag; a firmware binary is a combined work under the GPL v3 (ESPHome's C++ already makes it so);
our component's sources stay MIT. Any YAML we copy from their config into ours (the button timings, for instance)
keeps its MIT notice in NOTICE. The XMOS FFVA image is fetched by the build from esphome/voice-kit-xmos-firmware and
not stored here; NOTICE gets an entry for it and for their wake-word models.

## Home Assistant as well

Yes, as the Satellite1: the ESPHome API stays on, so Home Assistant keeps the device's entities (mute, wake sound,
LED ring, the button events, the media player for music over HTTP), but voice goes to Homespeak only. HA Assist is
taken out: one wake word path can't serve two assistants cleanly. Homespeak still controls HA devices through its own
HA integration. After the flash, Ryan can drop the Voice PE's Assist satellite in HA; the device itself can stay.

## First flash and rollback

- **First flash, OTA from the stock firmware (recommended)**: the stock config has `ota: platform: esphome` with no
  password, so `esphome upload --device <its IP>` can push our image from this machine with nobody touching it.
  Wi-Fi survives (ESPHome keeps Improv-provisioned Wi-Fi in its own preferences slot), and the build keeps the same
  flash size and ESPHome-generated partition table, so the image fits the OTA slot (stock is 3.2 MB; ours is checked
  in CI). Needs your approval before it's sent.
- **USB-C alternative**: `esptool.py read_flash` backup first, then `esphome run --device /dev/ttyACM0`. Needs
  someone at the device; not 8 am-6 pm Tue-Thu.
- **Rollback to stock**: over USB with Nabu Casa's web installer, since CI builds have no ESPHome native OTA (it
  would put a readable password in every published image; decided Dec 20 2026 after review of #80). The signed
  pull path (docs/plans/firmware-updates.md) will update it over the air. The installer is at
  esphome.github.io/home-assistant-voice-pe (Chrome or Edge). The XMOS stays on the stock FFVA either way, so rollback is ESP32 only.

## Estimate

About 10 worker hours to a green, reviewed PR: config and strip file 4, component and server board additions with
tests 2, CI and release 1.5, docs and NOTICE 1, review rounds 1.5. Then 2-3 hours of bring-up with the device (flash,
pair, a wake, a turn, a timer, a sleep sound, the LED states, the jack, the dial).
