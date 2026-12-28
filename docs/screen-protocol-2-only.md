# Plan: protocol-2-only screens

A plan; step 1 is built and deployed (2026-12-17), the rest is not. Asked for by the owner on 2026-12-15, after voice_dev moved to Homespeak on protocol 2
([screen-protocol-2.md](screen-protocol-2.md)).

**The goal:** a custom-firmware screen that needs only Wi-Fi.
- **Today:** a screen is set up with an MQTT host, login and panel name, plus a voice URL, device token and
  certificate pin, all typed into its setup portal.
- **Then:** it finds Homespeak on the LAN by itself, pairs with one confirmation on Homespeak's web page, and
  talks only over its wss link. It gets pages, voice, OTA, and its own sensors and controls as Home Assistant
  entities. There is no MQTT on the screen.

## Where it stands (2026-12-16; step 1 built 2026-12-17)

- **The protocol and the server side are already built:** protocol 2 on the voice link, layouts cached by hash,
  slot deltas, the release message `[8]` (PRs #12 and #13). voice_dev runs on it with no MQTT on the Homespeak
  side.
- **What is still 1.0-shaped:**
  - **Firmware:** it keeps an MQTT client and falls back to 1.0 after 60 s off the link.
  - **Setup portal:** it asks for MQTT and voice settings by hand.
  - **Screen sensors:** lux and backlight reach Home Assistant through the add-on's MQTT.
  - **Doorbell test ring:** only the add-on had one for MQTT screens; Homespeak's ring goes through the engine.

## Design

| Piece | Today | Protocol-2-only |
|---|---|---|
| Finding the server | Voice URL and pin typed in | Homespeak advertises `_homespeak._tcp` over mDNS (port 8766, TXT `v=1`, `pin=<first 16 hex of the certificate SHA-256>`, `name=`). The screen browses for it after Wi-Fi is up, and a typed URL still wins. |
| Trust | Pin typed in | First contact pins the certificate the advert names (trust on first use), confirmed by pairing (next row). The pin is then stored as today, and a changed certificate needs pairing again. |
| Identity | A device token from `homespeak voice-server token`, typed in | **Pairing:** the screen connects with no token to `/v1/pair` and shows a 6-digit code. Homespeak's Devices page lists "voice_dev-xxxx wants to pair, code 123456". The owner approves there, and Homespeak returns a per-device token the screen stores. Tokens live in Homespeak's data dir (a token store, revocable on the page), not in the `DEVICE_TOKENS` environment variable. |
| Setup portal | Wi-Fi, admin password, MQTT, panel name, voice | Wi-Fi and the admin password only; everything else is under "Advanced". The panel name is chosen on Homespeak's Devices page at pairing. |
| Pages | Protocol 2 with a 1.0 fallback over MQTT | Protocol 2 only. Off the link, the screen shows its offline page (clock, the last page dimmed, "Homespeak unreachable") and keeps reconnecting with backoff. There is no MQTT client: a build flag `NS_P2_ONLY` leaves it out (about 25–30 KB of flash back on the CrowPanel). |
| Screen sensors and controls | Lux and backlight published to MQTT | `[40, kind, value]` sensor messages, reserved in protocol 2 (lux, backlight level, uptime, RSSI, heap), sent on change with a minimum interval. Controls (backlight, sleep, page) come back as `[5, key, value]`. |
| HA entities | MQTT discovery (add-on) | **Step 1:** Homespeak sets states through HA's REST API (`POST /api/states/sensor.<screen>_lux`) with the screens HA token. This is simple, but the entities have no unique ID and vanish on an HA restart until the next update. **Step 2:** a small Homespeak integration for HA (custom component over Homespeak's agent API, or HA's MQTT discovery if Homespeak itself gets a broker login) gives proper entities with unique IDs, a device per screen, and controls (backlight number, screen-on switch, page select). |
| OTA | Uploaded through the screen's own web page | Homespeak offers the image (`[5, 7, {url, sha256, size}]`; keys 5 and 6 are density and home layout), and the screen downloads it over the pinned https origin. Rollback stays as today (two slots, health check). This is phase 3 in the original plan. |
| Doorbell | Engine ring with the camera over the link (built) | Unchanged; the add-on test path is no longer needed. |

## Steps

1. **Homespeak: mDNS advert and pairing.** Zeroconf advert in the voice process; `/v1/pair` plus a token store;
   Devices-page approval; tests with a fake screen. No firmware change yet: existing screens keep their typed
   settings. **Done (built and deployed 2026-12-17, `sha-824b0bb`, decision D40):** the advert (`voice/mdns.py`), `/v1/pair` and
   the token store (`voice/pairing.py`, messages in [protocol.md](protocol.md#pairing)), approval and revoke on the
   Devices page, `tools/pair_test.py` as the fake device. The advert comes from the voice host's avahi-daemon (the
   container's own can't leave Docker's bridge network) and reaches the screens' network through the router's
   mDNS reflection (checked 2026-12-17: [deploy.md](deploy.md#mdns-the-_homespeak_tcp-advert)). The guide for
   people adding a device: [adding-a-device.md](adding-a-device.md).
2. **Firmware: discovery and pairing.** mDNS browse, the pairing screen with its code **and the server's short pin
   beside it** (from `pair.code`; the Devices page shows the same pin to compare), and storing the token and pin. The portal shrinks to Wi-Fi and the admin password. Typed settings still win, so every current screen
   keeps working.
3. **Firmware: the `NS_P2_ONLY` build.** No MQTT client, no 1.0 fallback, the offline page. First on voice_dev
   (USB-free: an OTA from the current image), then nightstand_dev after a week, and the CrowPanel last (it gains
   the flash).
4. **Sensors to HA, step 1.** Changed (D124, #75): no REST states. Homespeak publishes its devices by MQTT
   discovery from the server on its own login (Connected, Wi-Fi signal, Firmware, Last restart, Page: built);
   `[40]` in firmware and Homespeak adds lux, backlight and a live Wi-Fi signal (#163, D142: built).
5. **The HA integration (step 2)** and screen controls as entities.
6. **OTA through Homespeak** (phase 3).

Each step is its own PR with tests on both sides; firmware steps keep all three boards building.

## Risks

| Risk | Mitigation |
|---|---|
| **One server is now a single point of failure:** with no 1.0 fallback, a screen is blank-ish while Homespeak is down (deploys, crashes). | The offline page keeps the clock and the last page; deploys are about 12 s. Keep 1.0 in the normal build until protocol-2-only has run a few weeks on voice_dev and nightstand_dev, as phase 5 already says. |
| **mDNS across VLANs:** Homespeak (the voice host) and the screens must share a multicast domain, or an mDNS reflector must carry `_homespeak._tcp`. | Checked 2026-12-17: the router reflects it to the screens' network (advert, port and pin seen there). A typed URL in "Advanced" stays as the escape hatch. |
| **Trust on first use:** a spoofed advert at pairing time. | A rogue server can't get a token from Homespeak (that needs the owner's approval on Homespeak's own page), but it could pair a real screen to itself. So in step 2 the screen shows the server's short pin (the advert's `pin`, also in `pair.code`) next to the code, and the Devices page shows Homespeak's own short pin beside each request: the owner approves only when both the code and the pin match. |
| **REST-set HA states are not real entities** (no unique ID, lost on an HA restart). | Accept that for step 4 only; the integration in step 5 replaces them. |
| **The CrowPanel's 4 MB flash** (97.3 % used). | The `NS_P2_ONLY` build drops the MQTT client; the flash trims in the protocol 2 report (CA bundle, unused LVGL formats) come first. |
| **The add-on still needs MQTT** for the kitchen NSPanel. | Unchanged: this plan covers only custom-firmware screens on Homespeak. |
| **Everything shares one link:** doorbell camera frames already starved the voice link's heartbeat in the voice_dev test (two drops, 5 s each). | Pace frames on `frameAck` only, and keep voice and control messages ahead of frame chunks in the server's send queue, before sensors and OTA move onto the link. |
| **The voice HA token is reused for screens** (the owner's choice for the test). | Move screens to their own HA user (`homespeak-screens`) before HA entities are written in step 4, so screen writes can be told apart and limited. |
