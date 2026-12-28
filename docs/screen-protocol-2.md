# Phase 2.5: screen protocol 2

Approved by the owner on 2026-12-14. **Live on one screen**: voice_dev (the spare, homespeak-hardware 9a567cc) has run
on protocol 2 from Homespeak since 2026-12-16 05:16 UTC ([Live on voice_dev](#live-on-voice_dev-2026-12-16)). The
firmware side is on homespeak-hardware main, the server side is below ([As built](#as-built-server)). Every other
screen stays on 1.0 on the NSPanel add-on. What comes after, a screen with no MQTT at all, is planned in
[screen-protocol-2-only.md](screen-protocol-2-only.md).

**The design** is homespeak-hardware `docs/protocol-2.md`
([on main](https://github.com/TaskTask/homespeak-hardware/blob/main/docs/protocol-2.md)). It covers the
measurements, the messages, the encoding comparison, the layout cache, backpressure, versions and fallback. This
page is where that design lands in Homespeak's phases, and what each side builds.

## What changes

The custom screens' protocol 1.0 sends whole pages as NSPanel tilde strings over MQTT: every `entityUpd` and
`sectionUpd` again on each state change, with entity IDs, labels and units. Protocol 2:

- sends a page's **layout once**, and the screen caches it by a 32-bit hash;
- after that sends only **state deltas** keyed by a small **slot** index, with icons and colours as numbers and
  no entity IDs (taps come back as page and slot, and the screen engine maps them to entities);
- encodes them as **CBOR** (RFC 8949), restricted to integers, byte and text strings and arrays (a 40-line
  encoder in `screens/p2.py` here, no dependency; a reader under 1 KB on the ESP32 that reads strings in place);
- travels in **binary WebSocket frames on the screen's existing wss link** (`/v1/screen`), next to the voice
  JSON text frames, instead of MQTT.

Measured on the live lab wall: a stats update goes from 287 B to 12 B, and the screen sends about 0.3 KB a minute
instead of about 6.8 KB. Revisiting a page costs a `show` with a cached hash (~8 B) plus its state.

## Where it sits

| Phase | Screens |
|---|---|
| 2 (#7) | The screen engine speaks **protocol 1.0** over MQTT, so each screen moves in with no firmware change (as planned). Record each screen's traffic for a day: the recordings become protocol 2's fixtures. |
| **2.5 (this page)** | Protocol 2 alongside 1.0, switched on per screen. |
| 3 | Discovery, sensors and OTA through Homespeak. Screens on protocol 2 report lux and backlight in a `sensor` message, and Homespeak publishes them to MQTT. |
| 5 | Remove 1.0 and the MQTT client from the firmware once every screen has run protocol 2 for a few weeks. This is the protocol the plan called "JSON 2.0"; screen classes ride in the layout. |

The kitchen NSPanel stays on the add-on and 1.0.

## As built (server)

| Piece | Where | What |
|---|---|---|
| Encoder and translator | `screens/p2.py` | A port of homespeak-hardware `tools/protocol2/p2enc.py` (MIT, same owner), byte-identical: `test_screens_p2.py` holds it to a vendored `.p2` that the reference wrote from made-up pages. `render()` stays the one source of truth: a frame of 1.0 messages becomes one `show` or one `delta` (`Screen.feed_frame`), so 1.0 and 2 draw the same page. Each slot keeps the 1.0 entity and item type it stands for. |
| Driver | `screens/engine.py` | `driver_for(doc, linked)`: `2` only when the file says `protocol: 2`, the screen is enabled, and its `hello` came in on the link; else 1.0, as before. `_publish_frame`, popups and doorbell frames go to the link instead of MQTT then; never both. |
| Window | `P2Link` | At most 4 unacked `state`/`delta`. While full, frames are not translated; the next ack renders the page again, so the screen gets one delta with the newest value of each field. No ack for 10 s: the whole page again. |
| Events | `p2_message` | `tap` → slot → entity → the same `_press` as 1.0 (text targets such as `screensaver` pass as they are; a tap for another page id is dropped). `open` → `light_detail`/`shutter_detail` as a `popup`, sent again when its entity changes until a `resync` (the popup closed) or a page. `sleep`, `resync`, `need`, `ack`, `frameAck`. |
| Fallback and release | `on_result`, `reload` | A 1.0 `event,startup` on MQTT (the screen fell back after 60 s off its link) turns 2 off for it until its next `hello`. A reload that finds `protocol: 2` gone, or the screen disabled, sends `[8]` and serves 1.0. A `hello` from a screen kept on 1.0 is answered with `[8]` too: a no-op on a screen that is on 1.0 (homespeak-hardware `p2.cpp`), and the way back for one a release missed. |
| Relay | `voice/screen_relay.py`, `screens/service.py` `/p2` | The voice process owns `/v1/screen`. From the screen's first binary frame it opens `ws://127.0.0.1:8791/p2?name=<screen>` with the control token and passes binary frames both ways, unread. It keeps the screen's last `hello` and replays it when the relay reconnects (a restarted screens process picks the screen up). Screens process down: frames are dropped, voice goes on. |
| SD card photos | `screens/cache_sync.py`, `photos/sets.py`, `photos/seal.py` | For a screen whose hello caps say `cache`: `cacheKey` (12) after hello, `cachePlan` (9), `cachePut` (10) in 4 KB chunks one at a time, `frameFromCache` (11); from the screen `cacheState` (41), `cacheAck` (42), `cacheMiss` (43). See [screens.md](screens.md#screens-with-an-sd-card). |
| Readings | `p2_message`, `screens/ha_mqtt.py` | `sensor` (40) is `[40, kind, value]`, one reading per message (homespeak-hardware `docs/protocol-2.md` 6.3): kind 1 lux in hundredths of a lux (the subset has no floats; only a screen with a light sensor), 2 backlight 0-100 % as applied, 3 Wi-Fi RSSI in dBm, 4 uptime in seconds (reserved). The screen sends each on change within the 1.0 path's dead bands (lux 10 % or 30 s, backlight a point at most every second or 30 s, RSSI 3 dB at most every 30 s or 5 min), and all of them with the server's first message on every link or after a release. The engine keeps the last of each kind (`live["sensors"]`, in `status()`; dropped on a release); an unknown kind or a value out of range is ignored. A screens process restarted under a link that stays up has them again within 30 s (lux, backlight) or 5 min (RSSI). The Home Assistant publisher turns them into Illuminance, Backlight and Wi-Fi signal (D142). |
| Density and home layout | `ScreenEngine._p2_layout`, `Screen.layout` | For a screen whose hello caps say `layout`: screen keys 5 (`density`) and 6 (`home_layout`) from its file, ahead of the first page after each `hello` and again when a save changes them (a reload forces every page, which sends them again; unchanged values are not resent otherwise). |
| Status | `GET /status` | `protocol` is what drives the screen now (`1.0` or `2`); `p2` gives layouts held, unacked, bytes a minute. |

The screen's file name is its name on the voice link (`devices.yaml` `screen:`), so `voice_dev`'s screen is
`screens/voice_dev.yaml`.

**Turning it on** for one screen (after the owner's go, voice_dev first): firmware with protocol 2 and the voice link
configured; `protocol: 2` and `enabled: true` in its `screens/<name>.yaml`; save (the screens engine reloads). The
screen's next `hello` takes it to 2. **Back to 1.0**: `protocol: 1.0` and save; the screen gets `[8]` and is on
MQTT again at once.

## Steps (the plan)

About 2 to 3 weeks, after phase 2 has all three screens.

**Homespeak (screen engine and voice engine):**

1. A CBOR encoder for the message kinds in the design (`layout`, `show`, `state`, `delta`, `screen`, `popup`,
   `frame`; from the screen: `hello`, `need`, `ack`, `resync`, `tap`, `open`, `sleep`, `frameAck`, `sensor`).
2. Per page: a layout builder (the page's structure, its hash, slot numbers) and a slot table (slot → entity and
   field) for the existing card types: grid, entities, thermostat, data pages, screensaver, popups, doorbell.
3. A delta engine. It keeps the last state sent per (slot, field), sends only changes, keeps at most 4 unacked
   messages per screen, and coalesces to the newest value per (slot, field) while waiting. A `resync` gets a full
   `state`.
4. Binary frames on `/v1/screen`. The voice engine owns the endpoint and relays binary frames to and from the
   screen engine over the supervisor's local IPC. If the screen engine is down it drops them, and the screen's
   `resync` recovers.
5. A `protocol: 2` switch per screen in `screens/<name>.yaml` (and on the Screens page), honoured only when the
   screen says its protocol 2 `hello`. A screen is never driven by 1.0 and 2.0 at once: its 2.0 `hello` stops 1.0 for
   it.
6. Doorbell frames in chunks of 8 KB or less, so voice messages don't wait behind a 60 KB frame on the shared
   link, and one frame in flight: the next goes after the screen's `frameAck` (5 s timeout for a lost ack).
7. Tests from phase 2's recordings: each recorded 1.0 page, re-expressed as layout plus state, must render the
   same on the screen (snapshots).

**Firmware (homespeak-hardware):**

1. The CBOR-subset reader. It checks the whole message before applying any of it.
2. A layout cache in PSRAM (16 KB, least recently used). Its hashes are listed in `hello`, so a reconnect resends
   nothing. Not in flash.
3. A slot UI: one LVGL object per slot field. A delta updates that object in place, and a page is rebuilt only for
   a new layout hash.
4. The `p2` capability in both announcements, and the fallback: off the wss link for 60 s, go back to 1.0 on MQTT.
5. The render tool learns a text form of protocol 2, so the page snapshots cover both protocols.

**Rollout:** voice_dev first; nightstand_dev after a week; lab_display (the CrowPanel, check its OTA slot)
after another. Each can go back to 1.0 by turning off its switch.

## Open questions

| | Question | Needs |
|---|---|---|
| Q1 | **LVGL in PSRAM** (homespeak-hardware 4640415, `board/lv_mem_psram.cpp`): is drawing still fast enough with objects and glyph caches in PSRAM? Measure frame time on the 7B (1024×600) and the CrowPanel, and check `/screenshot`. | **A device test** (built for every board, not yet run on one) |
| Q2 | **Malloc threshold 16 KB → 1 KB** (`CONFIG_SPIRAM_MALLOC_ALWAYSINTERNAL=1024`, also 4640415): do OTA writes, ISRs and flash operations still work with small buffers in PSRAM, and does voice_dev's internal heap now stay healthy? Watch the `[mem] page ...` and `[voice] link up: heap internal ...` lines for a week. | **A device test** (not yet run on a board) |
| Q3 | voice_dev's office pages are not in the add-on's configuration. Where are they configured, and which card types do they use? | **Answered**: they are in the add-on's live config (reapplied through its config API on 2026-12-15). Grid and entities pages plus a doorbell, all card types protocol 2 has. They move to `screens/voice_dev.yaml` when voice_dev is imported. |
| Q4 | Voice and screen on one link: one link down takes both down (the screen falls back to 1.0 on MQTT). Acceptable? | **Accepted** (D31): one link, the 60 s fallback to 1.0, and `[8]` as the per-screen way back. |

Q1 and Q2 are the quick internal-RAM fixes for protocol 1.0. They should be confirmed on a board before phase
2.5 starts, so that a protocol 2 test doesn't mix their effects with its own.

## Live on voice_dev (2026-12-16)

voice_dev's `screens/voice_dev.yaml` (imported from the add-on, five pages: home, lights, window, climate and a
doorbell with `popup: always`) is `enabled: true` and `protocol: 2`. The add-on no longer drives it: its two
voice_dev topics point at an unused name (a PATCH through its config API, which keeps a backup). Homespeak runs
this test with the voice engine's Home Assistant token and no MQTT (D33), so there is no 1.0 fallback for voice_dev
while Homespeak is down.

End-to-end check (Home item 172):

| Check | Result |
|---|---|
| hello negotiates protocol 2 | Pass: after a restart the screen logs `[p2] the server speaks protocol 2` 7.3 s after boot |
| Pages render | Pass: home, lights, window, climate and doorbell, each answered within 2 s |
| Live Home Assistant state | Pass: a light changed off the screen showed on its tile |
| Taps | Pass: a light on and off, navigation, the up button |
| Mute | Pass: mute and unmute from the tile |
| Voice from the screen | Pass (the owner) |
| An edit reaches the screen | Pass: a tile renamed through the save API showed at once |
| Doorbell test ring (`POST api/screens/voice_dev/ring`) | Pass: the page and the camera frame show |
| Screen restart | Pass: back on protocol 2 with its pages, layout cache rebuilt |
| Server restart (RestartStack) | Pass: down 05:56:34, voice_dev back on protocol 2 at 05:56:50 with its layouts still cached |
| Traffic | About 21 bytes a minute over 30 minutes on the home page (1.0: about 6.5 KB a minute) |

Found in the test:
- **Doorbell frames on the voice link:** the screen's voice link dropped about 20 s after each test ring (back in
  5 s; the server logged `send to the screen failed: Cannot write to closing transport`).
  - First fix (PR #15, `sha-c5161e8`): on protocol 2 the next frame only after its `frameAck` (5 s timeout for a
    lost ack), instead of after an ack or 1 s. Not enough: the link still dropped about every 25 s while the
    doorbell page was up, and no `frameAck` came back within 5 s.
  - Cause: voice_dev's Wi-Fi. From the homespeak host, 56-byte pings to voice_dev lose nothing, 1400-byte pings
    lose 25 to 37 % (71 % in a burst), while two other devices on the same VLAN lose none (voice_dev's RSSI is
    about -75). The TCP connection to it showed 20 % of bytes retransmitted, a congestion window of 1 or 2, and
    retransmit backoffs up to 13 s; a 40 KB frame took about 20 s to arrive (serial: frame 8 decoded 20 s after
    it was sent). The screen's WebSocket heartbeat (arduinoWebSockets, a pong within 5 s, two misses) then closed
    a link that was slow, not dead, because its pongs waited behind the frame.
  - Fix: the screen calls its link dead only after 45 s with nothing from the server (homespeak-hardware 5c7a1e3,
    `core/link_liveness.h`); the server re-encodes protocol 2 frames to about 20 KB and allows a screen link 60 s
    of silence (`SCREEN_DEAD_S`, PR #17). The weak signal itself is for the owner: voice_dev closer to an access
    point, or an access point closer to it, would make frames and voice faster.
  - Checked: firmware 5c7a1e3 alone (server `sha-c5161e8`), two test rings at 06:50:39 and 06:51:56 UTC, each
    page up 60 s: no link drop (healthz every second, server log, serial: no `[voice] disconnected`); the 5 s
    ack timeout still fired for 2 to 3 frames a ring. Then firmware 5c7a1e3 and server `sha-02f81a5` (live
    06:58:26 UTC), two rings at 06:58:55 and 07:00:13: no drop in healthz, sampled every second for 170 s.
- **Numbers are not rounded** (fixed, PR #15): 65.138 °F where the add-on showed 65 °F. The renderer now uses
  each sensor's Home Assistant display precision (`list_for_display`), so the climate page shows 65 °F and 56 %
  (checked on voice_dev). A sensor without one reads as in Home Assistant's frontend: eCO2 `497.00` is `497`.
- **Grid icons are white** where the add-on drew them blue. Open: the owner judges it on the screen.
- The screen process's status and log said screens must not reuse the voice HA token. Out of date since D33;
  reworded.

