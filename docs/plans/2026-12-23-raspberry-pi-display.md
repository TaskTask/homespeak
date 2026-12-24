# Plan: the Raspberry Pi frame (hass-hub-01) as a Homespeak screen

A plan; nothing is built and nothing on the Pi has changed. **Ryan's answers (2026-12-23)** are worked in: no light
sensor and the screen stays on all the time; the album is already configured in Homespeak; turn off everything on
the Pi this project doesn't need; yes to security updates; the ReSpeaker Lite once meant for this Pi is going elsewhere, so it stays a display only; firmware-side issues go in the firmware repo
(homespeak-hardware); no hands-on slots: the transition is made live, remotely.

Asked for by Ryan on 2026-12-23: turn the Pi that runs
ImmichFrame today into a Homespeak display. It should be an app on the Pi that connects to Homespeak as a screen
over the same protocol as the ESP32 screens (protocol 2: photos, clock, timers and alarms; voice later if the Pi gets
a mic and a speaker).

**The short version.** The Pi is a Raspberry Pi 5 (4 GB) driving a 1024x600 HDMI touch panel. Today it runs ImmichFrame
in Docker, with Chromium in kiosk mode on an LXDE desktop and a watchdog that keeps reloading that Chromium. The
recommendation is to **build the screen firmware's own UI and protocol code (`src/core`, `src/ui`, LVGL 9.6) as a
native Linux program**. It draws straight to the display through DRM/KMS, reads the touch panel through evdev, and
runs as one systemd service. It needs no browser and no desktop, and it serves nothing on the LAN. That 1024x600 is
the Waveshare 7B's geometry, so the Pi draws exactly what the 7B draws, and the link code that keeps screens up
through server restarts (homespeak-hardware 775d6c3) is the same code. The new parts are a Linux board layer
(WebSocket and TLS with the pin, mDNS, files on disk instead of NVS and the SD card, display power, updates) and a new
board name on the server.

## 1. What the Pi is (looked at 2026-12-23, read-only)

How it was checked: Komodo first (it doesn't manage this Pi: its 12 servers don't include it), then
`home-docs/home-lab/apps/immich.md` and `immichframe-watchdog/README.md`, then one plain read-only inventory script
through `asb exec agent-ssh` (approved by Ryan). Nothing was changed.

| | What it is |
|---|---|
| Host | `hass-hub-01`, 192.168.42.131 (IoT VLAN, MAC `2c:cf:67:60:fb:c6`). The host name is confirmed. It had been up 13 days. home-docs calls it the kitchen frame. |
| Board | **Raspberry Pi 5 Model B** Rev 1.0, **4 GB** RAM (2.5 GB free), 117 GB SD card (99 GB free), 55 °C, never throttled. No active cooler per the enclosure spec. |
| OS | Raspberry Pi OS **Bookworm** (Debian 12, image 2025-05-13, stage 4 desktop), kernel 6.12.87 rpi-2712, aarch64. Python 3.11, gcc, git, Docker. **No unattended-upgrades** (apt only refreshes its lists). |
| Display | HDMI-A-1, forced to **1024x600 @ 60** in `config.txt` (`hdmi_cvt=1024 600 60`), `vc4-kms-v3d`. The panel reports itself as 255x255 mm, a fake EDID. This is very likely the Elecrow 7" HDMI from the enclosure spec. **There is no software backlight** (`/sys/class/backlight` is empty): the panel's own dial sets brightness. |
| Touch | USB HID **"QDtech MPI7003"** (`0484:5750`), so evdev/libinput. |
| Sensors | None. No IIO devices and no light sensor. I2C-1 is enabled (`dtparam=i2c_arm=on`), so a VEML7700 breakout could go on GPIO 2/3. |
| Audio | Output only: **HDMI audio** (`vc4hdmi0`, PipeWire, default sink HDMI). **No capture device**. There is no USB audio and no ReSpeaker on USB. `seeed-voicecard.service` is enabled, but no Seeed card shows up (it looks left over from an old HAT). |
| Desktop | LightDM → Xorg :0 → LXDE-pi (openbox, lxpanel, pcmanfm). It also runs **xscreensaver** and the **Onboard** on-screen keyboard, both from autostart. |
| ImmichFrame | Docker compose at `/opt/stacks/compose.yaml`: `ghcr.io/rgregg/immichframe:notification-ux`, `restart: always`, DNS pinned to 192.168.42.1, config in `/opt/stacks/frame/` (Settings.yml, custom.css, immichframe.db). It is published on **0.0.0.0:8080 with no auth**, because HA's `rest_command.immichframe_banner` (BirdNET) and `rest_command.immichframe_popup` (doorbell) post to it. |
| Kiosk | `~/.config/autostart/immich-frame.desktop` → `~/.local/bin/frame.sh` → `chromium-browser --kiosk --app=http://localhost:8080/?client=hass-hub-01 --incognito --remote-debugging-port=9222 ...` (Chromium 147). CDP listens on 127.0.0.1:9222 only. Since the last watchdog restart, Chromium has run in a transient user unit (`immich-frame-kiosk-<epoch>`). |
| Watchdog | System units running as ryan: `immich-frame-watchdog.timer` (every 2 min, reloads or restarts Chromium over CDP) and `immich-frame-restart.timer` (Sunday 04:00). It reports healthy today. **These must be turned off at cutover, or they will start Chromium again.** |
| Other listeners | sshd :22; RealVNC **0.0.0.0:5900**; `wyoming-satellite` on **0.0.0.0:10700** (no auth) with `wyoming-openwakeword` on 127.0.0.1:10400, though there is no mic; CUPS on localhost; avahi-daemon running. |
| Time | systemd-timesyncd and fake-hwclock. The Pi 5's RTC has no battery fitted (not checked). |

Not checked: whether the Pi is on Wi-Fi or Ethernet (only one LAN address shows), and where it stands now (kitchen,
per home-docs).

## 2. The protocol, and exactly what the Pi app must implement

The sources are `docs/protocol.md` (the JSON voice and screen link, 1.9), `docs/screen-protocol-2.md` and
`-2-only.md`, `docs/screens.md`, and homespeak-hardware `docs/protocol-2.md` §6 (the wire format as built) at
`775d6c3`.

A screen has **one wss link**, `wss://<server>:8766/v1/screen?name=<hw>`, with `Authorization: Bearer <token>`.
JSON text frames carry the voice and screen messages; binary frames carry protocol 2 (CBOR), which the voice process
relays unread to the screens process.

| Area | What the Pi app must do | Reused from homespeak-hardware |
|---|---|---|
| **Finding the server** | Browse `_homespeak._tcp` over mDNS (avahi on the Pi; the router already reflects it to the IoT VLAN). Read TXT `pin` (16 hex) and `name`. A typed URL in the config file wins. | `board/discovery.cpp`: port it to the avahi client API, or read `avahi-browse -rpt` once |
| **TLS and pin** | TLS 1.3 (or 1.2 ECDHE + AES-GCM). Accept the server certificate only if the SHA-256 of its DER equals the stored 64-hex pin (on first pairing: starts with the advert's 16 hex). Check it in the handshake, before the token is sent. No CA, no name check, no fallback to ws://. | `core/pairing.*` (pin logic); OpenSSL verify callback is new |
| **Pairing** | `GET /v1/pair` with no token. Send `hello{proto, hw, kind:"display", fw, name, model}` within 10 s. Show `pair.code`'s 6 digits **with the server's short pin beside them** full screen. Store `pair.ok`'s `token` and full `pin` (file 0600, owned by the service user). Handle `pair.rejected` / `pair.expired` / `pair.refused` by showing them and retrying after a wait. Three 401s in a row mean "removed: pair again". 429 means back off. | `core/pairing.*`, `board/pair_link.cpp` (port) |
| **`hw`** | A permanent ID from hardware, e.g. `pi-60fbc6` (the last 6 hex of the MAC; ASCII `a-z 0-9 - _`). It becomes the screen's name and `screens/pi-60fbc6.yaml`. | `board/device_id.cpp` (rewrite: read the MAC from `/sys/class/net`) |
| **Versions** | JSON `hello{proto:{1,9}, fw}` first. Check the major in the server's `hello`; another major stops the link until updated. `ping`/`pong`; the server drops a link silent for 30 s. | `core/protocol.*` |
| **Protocol 2 hello** | `[32, [2,0], fw, board, 1024, 600, caps, [cached hashes ≤32]]`. `caps` = `touch+doorbell+photo+layout+cache` (+`voice` only with a voice device; no `lux`: no sensor, decided). A new **board name** (proposal: `rpi-hdmi-1024x600`). | `core/p2.*` |
| **Pages** | `layout`(1) / `show`(2) / `state`(3) / `delta`(4) / `screen`(5) / `popup`(6) / `frame`(7) / release `[8]`. From the screen: `need`(33), `ack`(34, at once after a state; after deltas 100 ms after the last or at most every 500 ms), `resync`(35), `tap`(36), `open`(37), `sleep`(38), `frameAck`(39). Layout cache by FNV-1a hash (in RAM, plus optionally a file so a restart sends nothing). Card types 1 to 8: grid, grid2, entities, thermostat, data, screensaver, doorbell, **photo**. Density and home layout (screen keys 5, 6). | `core/p2.*`, `core/layout.*`, `core/card_layout.*`, `core/page_model.*`, `ui/*`: all of it as is |
| **Page groups and swipes** | Hidden-page loops (D118): the left nav is Home, the right is the next page, and a swipe moves through the group. The screen sends a sideways swipe as a `button` tap on that side's nav slot with value `swipe_next` / `swipe_prev`. On the photo page a swipe means next or previous photo, and a tap leaves (`bExit`). | `core/interaction.*`, `ui/` (e98b4f9): as is |
| **Clock** | The screen keeps its own clock (timesyncd; no `time` message). Clock style is key 4, the date text key 3. It shows the next alarm on the clock and the photos (d8a7316). | `core/clock_source.*`, `ui/` |
| **Timers and alarms** | JSON `timers` (the full list, server order) and `rings` (the rings of its own voice device), plus `show{view:"timers"}` / `hide` / `view{name,on}`. From the screen: `timer.cancel{id}`, `timer.stop`, `timer.stop{ids}`, `timer.snooze`, `timer.extend{id,s}`. `ends_at` is in server time from `hello.server_time`. **Keep the last list and the clock offset on disk** so the countdown and the next alarm survive a restart with the server down. A screen with no voice device shows timers but gets no `rings` (D104), and only the voice device sounds a ring. | `core/timer_views.*`, `core/voice_state.*` |
| **Photos, live** | `cardPhoto` (type 8) plus `frame` (7) chunks of a full-screen baseline JPEG. Answer `frameAck` once it is on the panel, after its transition (cut, dip or cross-fade). Overlay time, date, weather and the photo's date and place from slots. | `ui/photo.cpp`, `ui/jpeg_decode.*` |
| **Photos, cached ("SD card")** | Caps `cache`: `cacheKey`(12, AES-256-GCM key, **kept in RAM only**), `cachePlan`(9), `cachePut`(10, 4 KB chunks to `<id>.tmp`, renamed once the hash matches), `frameFromCache`(11). From the screen: `cacheState`(41, status 0 and free MB under the cap), `cacheAck`(42, held back during a voice overlay or the doorbell), `cacheMiss`(43). On the Pi this is a directory, `/var/lib/homespeak-screen/cache/` (0700), not an SD card. The items stay sealed, so a copied disk shows no photos. | `core/card_cache.*`, `board/card_seal.cpp`; `board/sd_card.cpp` becomes plain file I/O |
| **Doorbell and pop-ups** | Doorbell frames ≤8 KB a chunk, one in flight, `frameAck`. Notify pop-ups (popup kind 3). | `core/doorbell.*`, `ui/doorbell.cpp`, `ui/popups.cpp` |
| **Alerts** | JSON `notice` / `notice.close`, `notice.ack{id}`. Urgent takes over until Got it, normal for 60 s then a chip, info is a chip. One takeover at a time. | `core/alert_views.*` |
| **Voice overlay (no mic)** | `state`, `level`, `heard`, `reply`, `recipe`, `close`, `refused`, `error`, `mute`, `satellite`; `reading{on}`, `tap_listen`, `cancel`, `mute.set`. These matter only once the screen is paired with a voice device. | `core/voice_state.*` |
| **Sensors** | `[40, kind, value]`: uptime, and RSSI if on Wi-Fi. No lux: there is no sensor. | `core/lux_report.*` (no lux) |
| **OTA equivalent** | `fw.offer` / `fw.cancel` → `fw.progress` / `fw.result` / `fw.state`, with the same rules: the Ed25519 signature on the manifest against the built-in release key, its own `board`, `build` above the last one, GET `path` from the link's own origin with the pin and token. Only the payload differs (§4). | `core/fw_offer.*`, `core/ota_guard.*`, monocypher |
| **Local-first** | A lost server **never restarts the app**. Retry 2 s doubling to 60 s, ±25 % jitter, reset after 30 s up, and ≥60 s after a refused token. Off the link it shows the offline page (clock, the last page dimmed, "Homespeak unreachable") and keeps counting timers down. Liveness counts the link dead only after 45 s with nothing from the server. | `core/link_retry.h`, `core/link_liveness.h`, `core/backoff.h`, `test/test_link_soak` |

**Not needed on the Pi:** protocol 1.0 and MQTT (build it like `NS_P2_ONLY`), the setup portal, the Wi-Fi join
logic (NetworkManager handles that), the ESP-IDF OTA slots, the GT911 and IO-expander drivers, the PSRAM allocator,
`loop_wdt` (replaced by the systemd watchdog), the web settings page, and the backlight and light-sensor code (the display is always on).

**Server side (Homespeak):** a new board in `screens/model.py` (allowed boards), `photos/frames.py` (`BOARD_SIZE`
1024x600, `BUDGET`: it can be well above 56 KB, since the Pi has no PSRAM limit; proposal 160 KB live) and
`core/firmware.py` (the board's releases and repo). The icon set is the full MDI, as on the 7B. Everything else is
already per screen.

## 3. App approach

| | A. Native LVGL port of the firmware (**recommended**) | B. Chromium kiosk running the firmware's WASM build | C. A new app (Python + Qt/pygame, or Flutter) |
|---|---|---|---|
| What it is | `src/core` + `src/ui` + LVGL 9.6 compiled for aarch64 Linux. LVGL's DRM/KMS display driver and evdev input, plus a Linux board layer. One C++17 binary. | `tools/web` WASM UI in a kiosk page, with a local bridge daemon for TLS, pin, token and the link | A fresh UI and protocol client |
| Looks the same as the ESP32 screens | Yes, pixel for pixel (the snapshots in `tools/render` already prove native = panel) | Yes (same UI code) | No: a second UI that drifts |
| Protocol 2 | Already in `core/p2.cpp` | The WASM build takes 1.0 tilde strings today (`ns_feed`); it would need p2 and the voice JSON added | Write it again |
| Auth and pin | OpenSSL in-process: pin checked in the handshake, token in one 0600 file | A browser can't pin a self-signed certificate or send `Authorization` on a WebSocket, so it **needs a bridge** on localhost: two processes and a local socket to protect | Fine |
| Robustness | One process, no desktop. systemd restarts it on a crash. The link soak test already covers server flaps | Chromium on this Pi froze for 3 days (07-16) and hung after 28 days (12-09), and needed a watchdog to keep it alive | Depends |
| Footprint | Tens of MB of RAM; no X | Chromium and Xorg (hundreds of MB) | Medium |
| Work | A Linux board layer (~2.5k lines to port: link, pair, discovery, files, display power, updates) and a Linux `main` | A bridge, plus p2 and JSON in the WASM API, plus the kiosk watchdog again | The most |

**Recommendation: A.** The code lives in homespeak-hardware: a `src/board/linux/` folder and a new build target (a
PlatformIO `native` env or a small CMake file) with the 1024x600 geometry. The Linux pieces still to choose in the
build issue are the WebSocket client library (libwebsockets, IXWebSocket, or a small one on OpenSSL) and the avahi
binding. Those choices get checked then, not assumed here.

**Rendering.** LVGL's DRM/KMS driver draws on HDMI-A-1 at 1024x600, double-buffered, with no compositor. If that
fights the vc4 driver, the fallbacks are fbdev or SDL2 on KMSDRM (libsdl2 is already installed). Photos are decoded
by the UI's own baseline JPEG path. The Pi 5 has plenty of CPU for 1024x600 cross-fades.

**Display: always on (decided).** The panel has no software backlight, and Ryan chose no light sensor, so the
screen stays on all the time. The Linux build leaves out the backlight, light-sensor and dark-room code
(`board/backlight`, `board/light_sensor`, the `lux` cap). It also turns off every way the display could blank: no
DPMS off, the console blanker off (`consoleblank=0`), and no X screensaver, since there is no X. The server's sleep
timeout (screen key 2) still moves the screen to the clock or the photo saver as on the other screens; it never
blanks the panel. Brightness stays on the panel's dial.

## 4. Packaging, deploy, updates, logs

- **Install layout.** A system user `homespeak-screen` in groups `video`, `input` and `render` (and `audio` later).
  The binary at `/opt/homespeak-screen/releases/<build>/homespeak-screen`, with `current` as a symlink to the running
  release. State in `/var/lib/homespeak-screen/` (0700): `token` and `pin` (0600), `config.toml` (optional typed
  server URL), `timers.json`, the clock offset, `cache/` (sealed photos), and the layout cache.
- **systemd** `homespeak-screen.service`: `Type=notify`, `WatchdogSec=30` (the LVGL loop pings it; this replaces
  `loop_wdt`), `Restart=always` with `RestartSec=2` and a start limit for crash loops only (the app never exits for a
  lost server), `User=homespeak-screen`, and hardening (`ProtectSystem=strict`, `ReadWritePaths=` the state and
  releases dirs, `NoNewPrivileges`, `PrivateTmp`, `DeviceAllow` only for `/dev/dri/*` and `/dev/input/*`). It does
  **not** wait for `network-online.target`: the clock and the offline page come up first.
- **Auto-start.** `multi-user.target`. The cutover sets the default target from graphical to multi-user (no LightDM,
  no X), which frees DRM for the app. Rollback sets it back.
- **Self-update** (the `fw.offer` equivalent, approved per device on the Devices page like every other screen). CI
  in homespeak-hardware builds an aarch64 tarball and a manifest signed with the existing release key, with `board`
  `rpi-hdmi-1024x600` and a `build` number. Homespeak serves it at `/v1/firmware/<id>.bin` over the pinned TLS. The
  app checks the signature, board, size, sha256 and build, unpacks to `releases/<build>/`, sends `fw.result ok`,
  flips `current` and exits, so systemd starts the new one. **Trial:** the new release must be healthy for 60 s (on
  the link, page drawn) and then writes `confirmed`. A small `ExecStartPre` guard counts boots of an unconfirmed
  release and after 3 flips `current` back, then reports `fw.state{ota:"pending"/"valid", rolled_back_from}`. It keeps
  the last 2 releases. No apt repo is needed on the IoT VLAN, and the Pi needs no internet for app updates.
- **OS updates (decided: yes).** Separate from the app. Enable `unattended-upgrades` for the Debian and Raspberry Pi
  security origins only, with no automatic reboot. The app's unit restarts on its own after a library update
  (`needrestart` or a daily check). A kernel update waits for the next reboot, which the agent asks Ryan to approve
  when the journal shows one pending.
- **Logs.** journald (`journalctl -u homespeak-screen`), with a persistent journal capped at 200 MB. The firmware's
  log lines are kept as they are (`[p2] ...`, `[voice] link up ...`). Logs never contain photo names, places, dates or
  albums (screens.md's privacy rule), and never the token. On a crash, the last lines go into the next `hello`'s
  `diag` (`reset: "crash"`), as `crash_note` does.
- **Screenshots and debugging** go over a local Unix socket only (`homespeak-screen screenshot`, `status`, `unpair`),
  run over `asb exec`. No TCP port.

## 5. Auth

- **Its own pairing, its own token.** The Pi pairs through `/v1/pair` with its own `hw` (`pi-60fbc6`). Ryan
  approves it on the Devices page after comparing the 6-digit code **and the short pin** on the Pi's screen with the
  page. The token opens only `/v1/screen?name=pi-60fbc6`, is stored hashed on the server, and is revocable on the
  page (4004 closes the link). There is no shared or typed token and no entry in `DEVICE_TOKENS`.
- **Nothing served on the LAN by the app.** There is no web page or settings page. The control socket is a Unix
  socket, 0600, owned by the service user.
- **Close what the Pi exposes today** (decided: everything this project doesn't need goes; the full list is in §6):
  - **ImmichFrame :8080** (unauthenticated, on 0.0.0.0). It is stopped when the app takes over. HA's two
    rest_commands move to Homespeak: the doorbell becomes the screen's doorbell page (the engine's ring with the
    camera), and the BirdNET banner becomes `POST /api/events` with a token of scope `events` (an info chip).
  - **CDP :9222** goes away with Chromium.
  - **wyoming-satellite :10700** (unauthenticated, on 0.0.0.0, and there is no mic): off.
  - **RealVNC :5900**: off.
  - **cups / cups-browsed**: off.
  - sshd stays (keys), so the agent can reach the Pi through `asb exec`.

## 6. Migration off ImmichFrame, and rollback

The transition is made live and remotely: nobody needs to be at the Pi. Every step on the Pi goes through
`asb exec` or `asb sudo` with Ryan's approval. Until a week on Homespeak has gone well, things are **disabled, not
removed**, so that rollback is only re-enabling them.

1. **Build and test away from the Pi.** Native tests and the snapshot renders run in CI. The app runs on any aarch64
   box under SDL (or with a fake display) against a test Homespeak (a fake server in the style of
   `tools/pair_test.py`). The link soak test runs against the Linux link.
2. **Server ready.** The new board is merged and deployed. A `screens/pi-60fbc6.yaml` is ready to fill in at
   pairing: home pages, `screensaver: kind: photos` with the album already configured in Homespeak, and a doorbell
   page with `popup: always`.
3. **Install side by side (no visible change).** Install the release under `/opt/homespeak-screen/` with the unit
   **disabled**, and create the user and dirs. Back up `/opt/stacks/`, `frame.sh`, the autostart entries and the list
   of enabled units to `/var/backups/hass-hub-01-pre-homespeak-<date>/`.
4. **Cutover (live).** Stop and disable the two `immich-frame-*` timers and stop the kiosk unit. Run `docker compose
   stop` on ImmichFrame (stop, not down: the container and its config stay). Run `systemctl set-default
   multi-user.target` and stop LightDM. Enable and start `homespeak-screen`.
5. **Pairing, remotely.** The Pi shows its 6-digit code and the server's short pin. The agent reads both through
   the local control socket (`homespeak-screen status`, or a screenshot) and compares them with the request on the
   Devices page. Ryan approves on the Devices page from wherever he is. The pages and then the photos appear. Point
   HA's doorbell and BirdNET automations at Homespeak (keep the old rest_commands, disabled).
6. **Turn off what isn't needed** (disabled now, purged at the cleanup):
   - **Desktop:** LightDM and the X/LXDE session, xscreensaver, Onboard, pcmanfm, lxpanel.
   - **Remote desktop:** `vncserver-x11-serviced` and `wayvnc-control`.
   - **Voice leftovers:** `wyoming-satellite`, `wyoming-openwakeword`, and `seeed-voicecard` (no card is fitted).
   - **Printing:** `cups`, `cups-browsed`, `cups.path`, `cups.socket`.
   - **Other hardware services:** `bluetooth` and `hciuart`, `ModemManager`, `triggerhappy`,
     `rpi-display-backlight`, `glamor-test`, `rp1-test`, `udisks2`, `accounts-daemon`.
   - **Docker:** `docker` and `containerd`, once ImmichFrame is down.

   **Kept:** ssh, avahi-daemon (mDNS discovery), NetworkManager and wpa_supplicant, systemd-timesyncd and
   fake-hwclock, cron, rpi-eeprom-update, apt's timers with unattended-upgrades, dphys-swapfile, and
   `homespeak-screen`. After this, `ss -tlnp` should show only sshd (22) and avahi's mDNS.
7. **Checks** (as the voice_dev check in screen-protocol-2.md):
   - hello on protocol 2, every page, a tap, and a swipe in a page group;
   - the photo page, live and from the cache;
   - the clock and the next alarm, and a timer set by voice in the same room showing;
   - a doorbell test ring (`POST api/screens/pi-60fbc6/ring`) and an alert;
   - a Homespeak restart: the Pi stays up and comes back within about 80 s;
   - a Pi reboot: it boots straight into the app, and the panel never blanks.
8. **A week on it, then the cleanup.** Run `docker compose down` and remove the image. Remove the watchdog units
   and the kiosk autostart. Purge the packages turned off in step 6 (the desktop, VNC, CUPS, Wyoming, Docker). The
   backup stays. Update home-docs: immich.md, and mark the watchdog README retired.

**Rollback** (any time before step 8; about 2 minutes; one `asb sudo` script, also written into the backup folder):
1. Stop and disable `homespeak-screen`.
2. Re-enable what step 6 turned off.
3. `systemctl set-default graphical.target` and start LightDM (the autostart brings `frame.sh` back).
4. `docker compose start` ImmichFrame, and re-enable the two `immich-frame-*` timers.
5. Switch HA's automations back.

Revoke the Pi's token on the Devices page if the Pi is not coming back. **After step 8**, rollback means
reinstalling the purged packages, then running `docker compose up -d` on the saved compose file and pulling the image.

## 7. Issues to log (not created yet)

**TaskTask/homespeak**

| # | Title | One line |
|---|---|---|
| 1 | Raspberry Pi screen: plan and tracking (hass-hub-01) | The tracking issue for this plan: a native Linux build of the screen firmware, the live cutover off ImmichFrame, and rollback; it links the firmware issues. |
| 2 | Screens: a Raspberry Pi board (`rpi-hdmi-1024x600`) | Allow the board in screen files, 1024x600 photo frames with a larger live budget, and the board's releases in the firmware list. |
| 3 | Firmware updates: serve and approve Pi screen releases | `fw.offer` for the Pi's signed aarch64 tarball: board, manifest, serving it over the pinned TLS, and the confirmed or rolled-back state on the Devices page. |
| 4 | HA: move the BirdNET banner and the doorbell popup off ImmichFrame | The BirdNET banner becomes `POST /api/events` with an events-scoped token (an info chip); the doorbell becomes the screen's doorbell page. Keep the old rest_commands, disabled, until the cleanup. |
| 5 | hass-hub-01: the live cutover and the one-week check | Install side by side, back up, cut over, pair remotely, turn off the unneeded services, run the checks in §6 step 7, and write the rollback script. |
| 6 | hass-hub-01: cleanup and security updates | Remove ImmichFrame, the watchdog and the kiosk; purge the desktop, VNC, CUPS, Wyoming and Docker; turn on unattended security updates; update home-docs. |
| 7 | The Pi as a voice device (someday) | Only if the Pi gets a mic and a speaker; the ReSpeaker Lite planned for it is going elsewhere. It would be `kind: both`, `/v1/device` with the same token, rings played locally, and music (`caps.media`), starting from the laptop client (`voice/laptop`). Low priority: log it, or leave it out. |

**TaskTask/homespeak-hardware**

| # | Title | One line |
|---|---|---|
| H1 | Linux build: core and ui on DRM/KMS and evdev | A native aarch64 target with the 1024x600 geometry, LVGL's DRM display and evdev touch, and a Linux `main`. Protocol 2 only, the display always on, and snapshots that match the 7B. |
| H2 | Linux board layer: wss link with the certificate pin and token | A WebSocket client over OpenSSL with the pin checked in the handshake, the voice JSON and protocol 2 frames, and the existing retry and liveness code; the link soak test runs on it. |
| H3 | Linux board layer: mDNS discovery and pairing | Browse `_homespeak._tcp` through avahi; the pair link and the code screen with the short pin; the token and pin stored 0600; `hw` from the MAC. |
| H4 | Linux board layer: state on disk | The layout cache, the timers and clock offset, and the photo cache as a sealed directory (caps `cache`), with the key kept in RAM only. |
| H5 | Linux release and self-update | CI builds a signed aarch64 tarball; the app unpacks it to `releases/<build>`, flips `current`, runs a 60 s trial, and has a boot-count rollback guard. |
| H6 | Linux packaging: systemd unit, user, hardening, journald, control socket | The `homespeak-screen` service (notify and watchdog), the install script, the log cap, and the local Unix-socket CLI (status with the pairing code, screenshot, unpair). |

## Answered (2026-12-23)

- **Q1:** the native build, no browser and no desktop.
- **Q2:** the photos and the clock plus the office controls: the Pi sits in the office, so its screen file copies the
  office 7B screen's pages (`nightstand-a884fc`: Office home, Lights, Window, Climate and the front door page) and its
  photo screensaver. Pairing with a voice device for rings and the overlay was not asked for and is left out.
- Issues: TaskTask/homespeak #177 (tracking), #178 (board), #179 (updates), #180 (HA notifications), #181 (cutover),
  #182 (cleanup and security updates), #183 (voice, someday); TaskTask/homespeak-hardware #10 to #15 (H1 to H6).

## As built (where it differs from the above)

- The release image is the program itself, one file (the fonts and the systemd unit and start guard are inside it:
  `homespeak-screen show unit|guard`), not a tarball. `deploy/linux/install.sh` downloads it from the release, checks
  its sha256 from the signed manifest, and installs the unit and guard from the checked program.
- The live photo budget stays the 7B's 56 KB (the frame buffer is the same code); photos from the cache are made for
  quality anyway. A bigger live budget is a follow-up if the live photos look soft.
- The hardware id is `pi-` and the last 6 hex of wlan0's MAC (the Pi is on Wi-Fi; eth0 if there is no wlan0):
  `pi-60fbc6`.
- Not built yet (TaskTask/homespeak-hardware#13): the last timers list and the clock offset on disk, the layout cache
  on disk, and the crash note in the next hello's `diag`.
- Staging runs the app headless (`--headless`, a drop-in) beside ImmichFrame: it pairs and draws the pages into RAM,
  and the control socket's screenshot shows them, so nothing on the panel changes until the cutover.

## 8. Notifications from Home Assistant (inventory 2026-12-23, read-only)

The frame runs Ryan's ImmichFrame fork (`ghcr.io/rgregg/immichframe:notification-ux`, branch
`rgregg-notification-ux`). With `EventHostEnabled: true` it has an event API on `0.0.0.0:8080` with no
authentication. It takes `Banner` and `PopupText` events; their timeout is `timeoutMs` or else 15 s, and a touch
dismisses them. HA reaches it through `rest_command.immichframe_banner` and `rest_command.immichframe_popup`,
defined in HA's YAML; the API doesn't show their URLs.

How I searched:
- I read all 103 UI automations in HA. The 10 YAML-only automations can't be read through the API; their names are
  about locks, power, Seerr and HVAC.
- HA has no scripts.
- On the Pi, only the frame's compose stack posts to the screen. The frame's settings have no other overlays.

### 8.1 What the frame shows beyond photos and the clock

| # | What | Trigger | Content | Duration | For |
|---|---|---|---|---|---|
| N1 | **Doorbell popup.** Automation `Doorbell Alert` (`automation.doorbell_alert`) runs `rest_command.immichframe_popup` with `category: popup.doorbell`. | The Front Door doorbell device's binary sensor turns on (a device trigger; the device's doorbell sensor is `binary_sensor.front_door_visitor`). Any hour. | "🔔 Doorbell" / "Someone is at the front door". Text only, no camera image. | 15 s (`timeout_ms`), or a tap | Whoever is in the office |
| N2 | **BirdNET banner.** Automation `BirdNET: Banner on ImmichFrame` runs `rest_command.immichframe_banner` with `category: banner.birdnet`. | MQTT `birdnet-go/detections`, confidence ≥ 0.8, between 07:00 and 22:00, at most one every 120 s (`input_datetime.birdnet_last_banner_at`; the description says 10 min, but the template is 120 s). | "🐦 {common name} · {scientific name}" | 15 s (the frame's default), or a tap | The office; for interest, not urgent |
| N3 | **Orca Watch banner.** Automation `Twilio: Orca Watch SMS` runs `rest_command.immichframe_banner` with `category: banner.orca`. | An Orca Watch SMS through Twilio (webhook `twilio_sms_orca_watch`). Any hour. | "🐋 Orca Watch · {the SMS, cut to 140 characters}" | 15 s, or a tap | The office (the family also gets it on their phones through Ticker, unchanged) |

Also on the frame, from ImmichFrame itself rather than HA: the weather (OpenWeatherMap), the photo's date and
place, and the clock. The Pi's screensaver overlay covers all of these: time, date, weather, `photo_date` and
`place`, with the weather coming from HA through Homespeak.

The ~40 other alert automations (freezer, UPS, Frigate, Z-Wave and others) go to phones through `ticker.notify`,
not to the frame. They are out of scope and nothing about them changes.

### 8.2 What Homespeak already does, and what is missing

- **N1 doorbell: covered, and better.** The Pi's screen file has the office screen's doorbell page:
  `binary_sensor.front_door_visitor`, `camera.front_door`, 30 s, `popup: always`. The screen engine watches the
  sensor itself, so HA needs no new call. The Pi shows the live camera full screen for 30 s, or until a tap. The
  office is not `quiet: always`, so the night rule (D105) doesn't apply. It can be tested with
  `POST /api/screens/pi-60fbc6/ring`, which reaches only that screen.
- **N2 and N3 banners: missing one piece.** `POST /api/events` (scope `events`, `to: {screens: ["pi-60fbc6"]}`)
  already reaches a protocol 2 screen as `notice`. But its three presentations don't match a banner:
  - urgent takes over until Got it;
  - normal takes over for 60 s and then stays as a chip;
  - info is a chip only, so the words don't show until someone taps it.

  A bird or orca line should show its words for about 15 s across the photo without covering it, need no Got it, and
  leave nothing behind. What's missing is a **banner** presentation: an alert field such as `show: banner` and
  `show_s` (5–60, default 15) that the screen draws as a strip over the current page for that long, dismissed by a
  tap. It is not kept as a chip, not replayed on relink once its time is up, and never spoken. That needs work in
  Homespeak (the event model, the `notice` fields, a protocol bump) and in the firmware (the strip in `src/ui`, and a
  `banner` cap so screens that can't draw it get the chip instead).
- **HA to Homespeak transport:** REST `POST /api/events`, the existing documented path
  ([events](../design/events.md#alerts-built)). MQTT (item 285, D124) only goes from Homespeak to HA today, so there
  is nothing to subscribe to. REST is enough for this; I'm not adding an MQTT alert topic.
- **HA's token:** HA needs its own `events` token, named `home-assistant` so the source line reads "via Home
  Assistant", plus a `rest_command.homespeak_alert` in HA's YAML with the token in `secrets.yaml`. Ryan makes the
  token and puts it into HA (`homespeak api-token home-assistant --scope events`). It must never pass through chat
  or an agent.

### 8.3 Migration, in order (nothing is lost at any step)

1. **Build the banner** (TaskTask/homespeak#185, TaskTask/homespeak-hardware#17), deploy Homespeak, and release the
   firmware. The Pi app gets it with the same release.
2. **Ryan makes the HA token** and adds `rest_command.homespeak_alert` (§8.2). This is the first HA change, and
   only with his OK.
3. **Staging, both paths at once.** Add a second step to N2 and N3 that posts the same line to Homespeak (an info
   alert with `show: banner`, `show_s: 15`, `to: pi-60fbc6`, `category: birds` or `whales`, `dedupe` set to the
   frame's id, `continue_on_error: true`). The ImmichFrame steps stay as they are, so the frame keeps showing
   everything. N1 needs no HA change.
4. **Check on the Pi** (headless, by `ctl screenshot`): one real or replayed BirdNET detection, one test Orca line
   (an `/api/events` post from an `events` token, to the Pi only), and a test ring. All three must show.
5. **Cutover** (§6): the panel goes to the app. ImmichFrame stops, so the old `rest_command` steps fail quietly
   (`continue_on_error`). Then **disable** those steps (don't delete them), along with the doorbell automation's
   `immichframe_popup` step. HA still has all three notifications through Homespeak.
6. **After a week** (#182): remove the disabled steps and the two `rest_command`s from HA's YAML.

**If the banner isn't built by cutover:** Ryan chooses between two fallbacks. Normal severity takes over for 60 s
and then stays as a chip (too loud for birds). Info severity is a chip with the words behind a tap. Or he can
proceed without banners, as the task allows. I won't cut over without one of those answers.
