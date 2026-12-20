# Device protocol: ours, ESPHome's or Wyoming?

A decision doc (Dec 13 2026). It compares the three protocols the voice satellite could speak to the server, so
we either have reasons for keeping our own ([protocol.md](protocol.md)) or a plan to switch. Sources are at the end,
with the versions read. Where something wasn't checked, it says so.

**Recommendation in one line:** keep our protocol on the device link; fix its security gaps (below); before writing
the XIAO firmware from scratch, spend two days trying ESPHome as the *firmware toolkit* (its wake word, audio, OTA
and provisioning) with our protocol on the wire; add a Wyoming `handle` endpoint only if HA devices should ever use
our brain. Don't move the device link to ESPHome's native API or Wyoming.

## What we're choosing for

The owner's decisions, which every option is measured against:

- Our own firmware on the XIAO ESP32-S3 + ReSpeaker Lite, and a server the owner controls. Not the HA Assist pipeline.
- Go straight to services where it makes sense (Fastmail CalDAV, OpenRouter, ElevenLabs); use HA for HA things.
- The brain is ours: web search, maths, general answers, model experiments through OpenRouter, safe mode, the evals.
- Sleep sounds that keep playing all night with the server, Wi-Fi or internet down.
- Timers and alarms that ring even if the server is down, and can be stopped by voice without a wake word.
- The nightstand screen (and the Mac app's popover) showing what is heard and said, timers, sounds and refusals.

## The three protocols, briefly

**1. ESPHome native API, `voice_assistant`** (ESPHome 2026.11.3, aioesphomeapi 46.34.0, HA 2026.12.2).
TCP port 6053, the *device is the server* and HA connects to it (since ESPHome's `outgoing_connection`, HA 2026.10+,
the device can also dial out). Frames are protobuf messages with a varint length and type; with an encryption key
the stream is wrapped in Noise (`Noise_NNpsk0_25519_ChaChaPoly_SHA256`, a 32-byte pre-shared key per device).
Password auth was removed in ESPHome 2026.1.0, so encryption is the only auth. Voice is one feature of a general
device API: HA subscribes (`SubscribeVoiceAssistantRequest`), the device asks to start a pipeline
(`VoiceAssistantRequest`), streams `VoiceAssistantAudio` (16 kHz/16-bit mono, optionally a second channel), and HA
sends back pipeline events (`VoiceAssistantEventResponse`: wake word, STT, intent, TTS start/end with the TTS URL).
Replies are either streamed back over the API (`speaker` mode) or given as a URL the device's media player fetches
(FLAC/MP3/WAV, the Voice PE path). Announcements (`VoiceAssistantAnnounceRequest`, with a pre-announce chime and
`start_conversation`), timers (`VoiceAssistantTimerEventResponse`: started, updated, cancelled, finished) and wake
word configuration (`VoiceAssistantConfigurationRequest`, downloadable models with URL and hash) are all messages.
Wake word (microWakeWord, plus a "stop" model) runs on the device. This is what the HA Voice PE (firmware 26.11.0)
and every current ESPHome satellite speak, and what OHF's own Linux satellite now speaks.

**2. Wyoming** (wyoming 1.12.0, Nov 30 2026; HA's integration pins 1.11.0). JSON Lines over TCP: a one-line JSON
header `{type, data, data_length, payload_length}`, then optional extra JSON, then an optional binary payload
(usually PCM). Events: `audio-start/chunk/stop` (rate, width, channels per chunk), `describe/info`, `detect/detection`,
`transcribe/transcript` (+ streaming chunks), `synthesize` (+ streaming), `voice-started/stopped`, `recognize/intent`,
`handled/not-handled` (with `continue_conversation` since 1.11, `acknowledge` since 1.12), satellite control
(`run-satellite`, `run-pipeline` with `announce_text`), and `timer-started/updated/cancelled/finished`. Zeroconf as
`_wyoming._tcp`. **No authentication or encryption, by design** (its README and SECURITY.md say so). It is the glue
HA uses to talk to *services* (Whisper, Piper, openWakeWord). **The Wyoming satellite is deprecated:**
`rhasspy/wyoming-satellite` was archived in Jan 2026 and its README points to Linux Voice Assistant, "that uses the
ESPHome protocol, which supports the newest features (e.g, media player, stop wake word, start/continue
conversation, and timers)".

**3. Ours** ([protocol.md](protocol.md), [protocol.py](../src/homespeak/voice/protocol.py),
[app.py](../src/homespeak/voice/app.py), [devices/hub.py](../src/homespeak/voice/devices/hub.py)). One WebSocket
per device, *device dials the server*, `Authorization: Bearer <token>` per device (server keeps SHA-256 hashes,
compared in constant time). JSON text frames `{"t": ...}`, unknown types ignored both ways; binary frames are a
4-byte header (kind, turn, seq) and 20 ms of 16 kHz mono PCM. Turns, phases, follow-up, alert turns, barge-in,
arbitration, timers and alarms the device rings itself, sleep sounds (`.nsnd` ADPCM, fetched with a hash), and the
screen's messages (on `/v1/screen`, or on the device link with `caps.display`). Spoken today by the laptop client
(`voice-laptop`, on the Surface with the ReSpeaker as a USB mic), the macOS app, and the screen; the XIAO firmware
is planned in [homespeak-hardware's design doc](https://github.com/TaskTask/homespeak-hardware/blob/main/docs/voice-assistant-design.md).

## Comparison

| | ESPHome native API | Wyoming | Ours |
|---|---|---|---|
| **Message model** | Protobuf over TCP, typed messages; voice is a sub-API of a general device API | JSONL header + optional data + binary payload over TCP; event per stage | JSON over WebSocket text frames + binary audio frames |
| **Who connects** | HA → device (device is server); device → HA with `outgoing_connection` (needs encryption) | HA → satellite/service (satellite listens on TCP 10700 by convention) | Device → server; reconnect 1 s doubling to 30 s |
| **Versioning** | `api_version_major/minor` in hello; major mismatch disconnects | None; unknown events dropped | None; unknown `t` ignored; `fw` string only |
| **Audio in** | 16 kHz/16-bit mono (+ optional 2nd channel) in `VoiceAssistantAudio`; UDP mode legacy | Any rate/width/channels, declared per chunk | 16 kHz/16-bit mono, 20 ms frames, turn + seq header |
| **Audio out** | Streamed over API (`speaker`) or a URL the media player fetches (FLAC/MP3/WAV, up to 48 kHz) | `audio-chunk` stream, any format, `played` at end | 16 kHz PCM frames, paced ≤ ~400 ms ahead, dropped by turn number |
| **Latency shape** | Low on the wire; the URL path adds an HTTP fetch and decoder start; HA's pipeline adds its stages | Low on the wire; HA's pipeline adds its stages | Low on the wire; server measured 2.5 s p50 end of speech → first audio, almost all of it STT/LLM |
| **Wake word** | On device (microWakeWord, up to N models, switchable from HA, downloadable); or streamed to HA (`USE_WAKE_WORD`) | Satellite-local or streamed to a server (`detect`) | On device; server only sees `wake{word, score}` |
| **Cross-device wake** | HA: first wake word wins, 2 s cooldown per phrase | Same (HA) | Best score in a 150 ms window, ties to the last room |
| **End of speech** | Device VAD flag or HA's VAD/STT | `voice-started/stopped`, or the ASR does it | Server: Scribe commit, plus 3 s no-speech and `max_turn_s` caps |
| **Barge-in / echo** | No speech barge-in; a "stop" wake word during TTS, timers and announcements. AEC is the hardware's (XMOS) | Nothing in the protocol | Server-side barge-in on sustained speech while speaking (off until the AEC bench test); `caps.aec`; mic gating fallback |
| **TTS, ducking, announcements** | Media player with announcement pipeline and ducking (`mixer_speaker`); `announce` with pre-announce chime; `start_conversation` | `run-pipeline` with `announce_text`; no ducking concept | Turn-0 audio (reminders, brief) with chime; ducking `duck_db`; alert turns |
| **Timers / alarms** | HA owns timers (only HA's intent timers); device keeps a list and ticks it for display, but **rings on HA's `finished` event**. No alarms | Same model as HA (events from HA); no alarms | Server owns the list; **device rings from `ends_at` even offline**; alarms, snooze, voice stop without wake word, ring cap |
| **Device-side state** | Entities (switches, numbers, media player) synced with HA; settings persisted on device | Little | Mute, sound state, timers; resynced on `hello`/`welcome` |
| **Display** | No display messages; event data carries STT/TTS text for an on-device LVGL UI | None | `state`, `level`, `heard`, `reply`, `refused`, `timers`, `sounds`, `sound`, `error` to the screen or a `caps.display` device |
| **Sleep sounds** | Media player can play URLs and files; no sleep-timer or ADPCM catalog concept | None | Catalog, hashes, fetch, generated noise, sleep timer with fade, volume steps |
| **Multi-device auth** | Per-device 32-byte PSK; mutual auth + encryption (Noise) | **None** | Per-device bearer token; **no encryption** (`ws://`, by v1 decision) |
| **Discovery** | mDNS `_esphomelib._tcp` | Zeroconf `_wyoming._tcp` | None: URL and token provisioned over USB |
| **Offline behaviour** | Device keeps running its automations; voice and timer rings need HA | Satellite does nothing useful without the server | Sleep sounds and timer rings continue; turns fail cleanly |
| **Reconnection** | HA reconnects; `reboot_timeout` reboots a device no client reaches | Client's job | Ping every 10 s, dead at 30 s, device backoff; a new link replaces the old one |
| **OTA / ecosystem** | Native OTA (now Noise-encrypted), HTTP OTA, web OTA; dashboard; HA update entities; Improv provisioning; large component library incl. ReSpeaker Lite configs | None (Linux satellites) | To build: HTTP `/update` with digest auth, rollback (design doc); unsigned |
| **Who else speaks it** | HA, openHAB's ESPHome binding (implements the voice side too), Linux Voice Assistant | HA, Rhasspy services | Only us |

## The strongest case for each

**ESPHome native API.** It is the de facto standard for DIY voice hardware, and OHF has consolidated on it (the
Wyoming satellite was retired in its favour). It has real security now: a per-device Noise PSK gives mutual
authentication *and* encryption, which our `ws://` link doesn't have. The firmware side is done and maintained by
people paid to do it: microWakeWord with a stop word, the XMOS-backed audio path, the mixer with ducking, OTA,
Improv provisioning, and community configs for this exact board. Our design doc's biggest single firmware job, porting
microWakeWord out of ESPHome ("no standalone library exists; the port is our work"), would disappear. A non-HA
client is possible: aioesphomeapi is MIT and Python, and openHAB already drives ESPHome voice devices without HA.

**Wyoming.** It is tiny and easy to implement (a JSON line and some bytes), format-agnostic, and HA treats a Wyoming
endpoint as a first-class STT, TTS, wake word or *conversation agent* (`handle`). That last part is its real value
to us: our server could become a Wyoming `handle` service and any HA Assist device (a Voice PE in another room, the
phone app, a watch) could use our brain, tools, safe mode and evals with no change to the device link.

**Ours.** It carries exactly what this product is about, and nothing in the other two does: timers and alarms that
ring on the device from `ends_at` with the server down, alert turns that stop a ring by voice without a wake word,
snooze, sleep sounds with a catalog, fetch-by-hash, generated noise and a sleep timer that fades, ducking under turns
and rings, server-side barge-in, wake arbitration by score, reminders and brief as turn-0 audio, and the screen's
whole view (`heard`, `reply`, `refused` for safe mode, countdowns). It is already spoken by three clients and covered
by unit tests, in-process hub tests and the eval harness. It costs one Python file and a few hundred lines of hub
code, and every change is a commit in one repo, not a negotiation with a monthly upstream release.

## What switching would cost us

**Device link on ESPHome's native API, our server as the API client.** The server would replace HA: connect to the
device (or accept its outgoing connection), subscribe, and map `VoiceAssistantRequest`/`Audio`/events onto our turn
loop. What bends or breaks:

- **Timers ring from the server.** ESPHome's device only rings on a `finished` event; to keep offline rings we'd
  write custom YAML/C++ that rings from its own list, which is our protocol's `ends_at` rule re-implemented inside
  ESPHome. Alarms, snooze and alert turns have no messages; they'd be custom API actions or entities.
- **Sleep sounds.** No `.nsnd`, catalog, hash fetch, generated noise or fading sleep timer. A custom component, or
  re-encode to FLAC files and drive the media player through entities.
- **The screen's view on the device** (`caps.display`) has no equivalent; the separate screen keeps its own
  `/v1/screen` link either way, so that part is unaffected.
- **Barge-in** becomes the stop word only; our server-side speech barge-in has no message (we could still detect
  speech in the mic stream, but there's no "stop playback for turn N" beyond ending the run).
- **One voice client per device**: ESPHome rejects a second voice subscriber ("Multiple API Clients attempting to
  connect to Voice Assistant"), so HA and our server can't both own voice on it. Fine for us, but HA's device page
  would show a satellite that doesn't work through HA.
- **Upstream churn.** ESPHome ships monthly and changes the API (password auth removed in 2026.1.0, UDP audio on its
  way out, `supports_pause` deprecated in 2026.9.0). HA moves in lockstep; we would be a second client chasing it.

Effort: server adapter on aioesphomeapi 1–2 weeks; ESPHome YAML plus custom components for offline rings, alarms,
sleep sounds and mute semantics 2–3 weeks; then ongoing upgrades. Net: it trades the firmware port for a second,
harder protocol mapping and gives up the features that justify the project.

**Device link on Wyoming.** No: the satellite side is deprecated, it has no security at all, and it has none of the
timer, sound or screen semantics. Its satellite model also has the server connect *to* the device.

## Hybrids

| Option | What it gives | What it costs | Verdict |
|---|---|---|---|
| **A. Server also speaks Wyoming `handle`** (a TCP listener with the `wyoming` library; HA adds it as a conversation agent) | Any HA Assist device can use our brain, tools, safe mode and evals; HA does STT/TTS for those devices | ~2–3 days with tests; small upkeep (the library is stable and HA pins it). Map HA's `device_id`/`satellite_id` to a room; no device timers, sounds or screen for those devices (HA's own timers stay HA's); **no auth**, so bind it to HA's host or a firewall rule | Good, cheap, optional. Do it when a second room wants voice |
| **B. Server also speaks Wyoming `asr`/`tts`** (ElevenLabs behind Wyoming) | HA pipelines could use our STT/TTS config | Same size as A; little value, HA already has cloud STT/TTS | Skip |
| **C. ESPHome as the firmware toolkit, our protocol on the wire** (ESPHome on ESP-IDF: `micro_wake_word`, `i2s_audio`, `mixer_speaker`, OTA, Improv; an external component that speaks our WebSocket protocol through IDF's `esp_websocket_client`) | Skips the microWakeWord port, the I2S/XMOS bring-up, OTA (encrypted) and provisioning; keeps the server and protocol unchanged | A spike of ~2 days to know; then the link, mixer glue, `.nsnd` player and timers as C++ components (about what we'd write anyway). Costs: ESPHome's build and YAML instead of the screen's PlatformIO layout, its release churn, and RAM on an S3 with audio + TLS | **Worth the spike** at XIAO bring-up |
| **D. ESPHome firmware + native API, our server as the client** | Stock firmware, encryption, OTA | The section above | No |
| **E. Our server accepts Wyoming satellites** | Stock Wyoming satellites could talk to us | A dying satellite ecosystem; no security; we'd still need our own semantics | No |

Stock ESPHome firmware on the board for a day is also the quickest way to run the **AEC bench test** (design doc,
phase 1 step 3), independent of what we pick.

## Risks of staying custom

1. **Security is behind both standards' best.** ESPHome has mutual-auth encryption per device; we send the bearer
   token and bedroom audio in clear on the LAN. (Wyoming is worse.) See the gaps below.
2. **Firmware is all ours.** The microWakeWord port, I2S with the XMOS, the mixer, OTA with rollback, provisioning:
   weeks of embedded work ESPHome already maintains. Hybrid C addresses exactly this.
3. **Bus factor and spec drift.** One server, three clients, a spec in a markdown file. The firmware's parser tests
   are planned to use protocol.md's examples; without a version field, a server change that a device doesn't know
   about is only caught by `t` being ignored.
4. **No ecosystem.** A stock satellite (Voice PE, an ESP32-S3 box) can't join without our firmware. Hybrid A covers
   the "use our brain from another room" case without changing that.
5. **Not reviewed by anyone else.** ESPHome's and HA's code paths get thousands of devices of testing. Ours gets the
   evals, the unit tests and the room.

None of these is a reason to switch; 1 and 3 are reasons to fix things, 2 is a reason to try hybrid C.

## Real gaps in our protocol

Each is a suggested issue with the `voice-assistant` label (filed as #19-#24). Not fixed here; 1 and 3 were built
afterwards (#19, #21: TLS with a pinned certificate and protocol 1.0, [protocol.md](protocol.md#tls-and-the-certificate-pin)).

1. **The device link is unencrypted** (`ws://`). The bearer token, every turn's audio, transcripts and the screen's
   `heard`/`reply` cross the LAN in clear; anyone on the segment can replay the token and become the device. The
   design doc accepted this for v1 (open question 8), but ESPHome now treats encryption as the only auth.
   *Issue:* "Device and screen links over TLS (`wss://` via the reverse proxy or in aiohttp) with the server's
   certificate pinned on the device". Include the admin page: its HTTP Basic password, which guards 14 days of
   bedroom audio, also travels in clear.
2. **A stolen or duplicated token silently takes over.** A new connection for a name closes the existing one
   (`hub.satellite_connected`), so two devices with one token (or an attacker with it) fight, each reconnecting
   every few seconds, with no alert. *Issue:* "Log and surface link takeovers; rate-limit reconnects per device".
3. **No protocol version.** `hello` carries `fw` only and the server never refuses a device. ESPHome has major/minor
   in its hello. *Issue:* "`proto` major/minor in `hello`/`welcome`; refuse a major mismatch with a clear close
   reason". Fold in: require `hello` before anything else, and reject mic frames that aren't 640 bytes (today any
   size is accepted, which skews the VAD's 20 ms assumption).
4. **Sound fetch integrity depends on the unencrypted link.** `sound.fetch` sends a URL and a 64-bit hash prefix
   over `ws://`, and the file comes over plain HTTP; a LAN attacker can change both and get arbitrary audio played in
   the bedroom (the Mac app limits URLs to the server's origin; the protocol doesn't require it).
   *Issue:* "`sound.fetch`: full SHA-256, same-origin URL required by the protocol". Mostly solved by 1.
5. **OTA is unsigned and its password may be the admin password.** The design's `/update` with digest auth (admin
   password in NVS) over plain HTTP lets anyone who learns that password flash the board, and ESPHome now encrypts
   OTA with the device key. *Issue:* "XIAO OTA: own per-device secret, never the server admin password; signed
   images or an encrypted upload".
6. **Offline rings don't survive a reboot.** The device rings from `ends_at`, but nothing says it keeps the list (and
   the server-clock offset) across a power blip while the server is down, so a 7 AM alarm can be lost after a 3 AM
   brownout with the server out. *Issue:* "Firmware keeps the last `timers` list and clock offset in NVS and rings
   from it after a reboot" (with design open question 13's caution: ring, but don't resume sleep sounds).

## Recommendation and next steps

**Keep our protocol for the device and screen links.** It encodes the product: offline rings, alert turns, sleep
sounds, ducking, barge-in, arbitration, the screen. Neither alternative carries those, and adopting either as the
device link means rebuilding them as extensions while chasing someone else's releases. The cost that does deserve a
second look is the firmware, not the wire format.

| # | Step | Effort | When |
|---|---|---|---|
| 1 | File the six issues above; do 1 (TLS) and 3 (version, hello-first, frame size) before the XIAO firmware freezes the wire format | 1–2 days for both | Now, before phase 1 |
| 2 | At XIAO bring-up, flash a stock ESPHome ReSpeaker Lite config for the AEC bench test and wake-word false-accept count | 1 day | Phase 1, step 3 |
| 3 | Spike hybrid C: an ESPHome external component that opens our `/v1/device` link, sends `hello`/`wake` and streams mic frames on `turn_start`, plays speaker frames through `mixer_speaker` | 2 days | Right after 2 |
| 4 | Decide the firmware base from 2–3: ESPHome toolkit if the spike streams a full turn with wake word and ducking without memory trouble; otherwise the PlatformIO plan as designed | — | End of the spike |
| 5 | Hybrid A (Wyoming `handle`) only when a second room or HA device should use our brain | 2–3 days | Later, optional |

**What would change this recommendation:**

- If the owner wants stock hardware (Voice PE, ESP32-S3 boxes) in other rooms talking to *our* server directly with
  their own timers and announcements, the native ESPHome API as a second device protocol becomes worth it (option D
  for those devices only, alongside ours for the nightstand).
- If the hybrid C spike shows ESPHome can't hold our link plus audio on the S3 (RAM, TLS), or that its build fights
  us, the from-scratch PlatformIO firmware stays the plan and nothing else changes.
- If ESPHome's or HA's timer model starts ringing on the device from its own clock, the biggest functional
  argument against option D weakens (it was HA-driven as of ESPHome 2026.11.3).
- If the LAN stops being trusted before TLS lands (guests on the IoT segment), step 1 becomes urgent rather than
  "before phase 1".

## Sources (read Dec 13 2026)

- ESPHome 2026.11.3 (latest stable; 2026.12.0b4 in beta): [api.proto](https://github.com/esphome/esphome/blob/2026.11.3/esphome/components/api/api.proto)
  (voice assistant messages, hello versioning, password auth removed in 2026.1.0),
  [voice_assistant.cpp](https://github.com/esphome/esphome/blob/2026.11.3/esphome/components/voice_assistant/voice_assistant.cpp)
  (timer handling, single voice client, UDP vs API audio, TTS URL to media player).
- ESPHome docs: [Native API](https://esphome.io/components/api/) (encryption, outgoing connections),
  [Voice Assistant](https://esphome.io/components/voice_assistant/), [micro_wake_word](https://esphome.io/components/micro_wake_word/),
  [ESPHome OTA](https://esphome.io/components/ota/esphome/) (Noise-encrypted OTA),
  [speaker media player](https://esphome.io/components/media_player/speaker/).
- aioesphomeapi v46.34.0 (MIT): [noise_encryption.py](https://github.com/esphome/aioesphomeapi/blob/v46.34.0/aioesphomeapi/_frame_helper/noise_encryption.py)
  (`Noise_NNpsk0_25519_ChaChaPoly_SHA256`), [plain_text.py](https://github.com/esphome/aioesphomeapi/blob/v46.34.0/aioesphomeapi/_frame_helper/plain_text.py).
- HA Voice PE firmware 26.11.0: [home-assistant-voice.yaml](https://github.com/esphome/home-assistant-voice-pe/blob/26.11.0/home-assistant-voice.yaml)
  (stop word, ducking, timer ring limit, Sendspin, 48 kHz FLAC media).
- Home Assistant 2026.12.2: [esphome/assist_satellite.py](https://github.com/home-assistant/core/blob/2026.12.2/homeassistant/components/esphome/assist_satellite.py),
  [wyoming/assist_satellite.py](https://github.com/home-assistant/core/blob/2026.12.2/homeassistant/components/wyoming/assist_satellite.py),
  [wyoming/conversation.py](https://github.com/home-assistant/core/blob/2026.12.2/homeassistant/components/wyoming/conversation.py)
  (Wyoming `handle` as a conversation agent), [wyoming/manifest.json](https://github.com/home-assistant/core/blob/2026.12.2/homeassistant/components/wyoming/manifest.json)
  (wyoming 1.11.0, `_wyoming._tcp`), [assist_pipeline/run.py](https://github.com/home-assistant/core/blob/2026.12.2/homeassistant/components/assist_pipeline/run.py)
  (2 s wake word cooldown across satellites).
- Wyoming 1.12.0: [README](https://github.com/OHF-Voice/wyoming) (framing, events, "no authentication or
  encryption, by design"), [CHANGELOG](https://github.com/OHF-Voice/wyoming/blob/main/CHANGELOG.md).
- [rhasspy/wyoming-satellite](https://github.com/rhasspy/wyoming-satellite) (archived; deprecation notice) and
  [OHF-Voice/linux-voice-assistant](https://github.com/OHF-Voice/linux-voice-assistant) v2.2.1 (ESPHome protocol,
  encryption, stop word, timers, announcements); [discussion: Wyoming vs. ESPHome](https://github.com/OHF-Voice/linux-voice-assistant/discussions/219) (not read in full).
- [seime/openhab-esphome](https://github.com/seime/openhab-esphome) (`DeviceAudioManager.java` handles
  `VoiceAssistantRequest`: a non-HA client of ESPHome voice exists).
- Ours: [protocol.md](protocol.md), the server and clients at 5c01df2, and the
  [design doc](https://github.com/TaskTask/homespeak-hardware/blob/main/docs/voice-assistant-design.md) (firmware plan,
  OTA, open question 8).

Not checked: latency of ESPHome's URL path vs API streaming on real hardware; whether ESPHome's `esp_websocket_client`
use from an external component plus TLS fits in the XIAO's RAM next to audio (that is what the spike is for); whether
any ESPHome release after 2026.11.3 changes the timer model.
