<!-- Copyright (c) 2026 TaskTask LLC -->
<!-- SPDX-License-Identifier: MIT -->

# Plan: firmware updates from the Devices page

A plan; **steps 1 and 2 are live** (sha-cb19125), and **steps 3 to 5 are built** (2026-12-20,
[As built](#as-built-steps-3-to-5); [steps 1 and 2](#as-built-steps-1-and-2)), with step 6 (the rollout) to come.
Asked for by Ryan on 2026-12-19: "Shouldn't Homespeak show me that the device is out-of-date and there is newer
firmware available and allow me to OTA update it from there". Issue [#53](https://github.com/TaskTask/homespeak/issues/53). This is step 6 of
[screen-protocol-2-only.md](../screen-protocol-2-only.md) ("OTA through Homespeak"), widened to the Satellite1.

**The goal:** the Devices page shows each device's running firmware next to the newest build for its board, and has
an **Update** button. The device pulls the image from Homespeak over the pinned link it already has. Every update
is approved by Ryan. No OTA password exists anywhere, shared or throwaway.

## Where it stands (2026-12-19)

| | Screens (homespeak-hardware) | Satellite1 (`esphome/`) |
|---|---|---|
| Boards | Sunton 4.3" (`nightstand`, 16 MB), Waveshare 7B (`nightstand-7b`), CrowPanel 7 (`crowpanel-7`, 4 MB, two 1.94 MB slots, 97 % full). Each also has a `-p2only` build | FutureProofHomes Satellite1 (ESP32-S3, 16 MB), ESPHome 2026.10.2 |
| How it's updated | `scripts/ota_upload.py` posts to the screen's own `/update`, with that screen's admin password (digest auth) | USB only in practice. CI builds with a throwaway `ota_password` (`.github/workflows/satellite1.yml`), so no CI image can be sent over the air. A local build needs a hand-kept `ota_password` |
| Where it's built | On a laptop. homespeak-hardware CI (`ui.yml`) runs the host tests and the web build only, no firmware | CI builds it on every change under `esphome/` and keeps it as a workflow artifact. It is not published |
| Version Homespeak sees | `fw` in the screen's hello (git describe) | `fw` in `hello` |
| Rollback | ESP-IDF two-slot rollback, confirmed after 60 s healthy (MQTT, plus the voice link on a voice screen), with a 5-min deadline and a 60 s loop watchdog (homespeak-hardware `docs/ota-rollback.md`). A board marker `NSBOARD=<board>;` stops an image for another board. **nightstand_dev's bootloader has no rollback**: it has only the app-level trial (3 boots, `NSAPPROLLBACK=1;`), and a crash before `setup()` there needs USB | Not set up yet. ESPHome 2026.x has `esp32: enable_ota_rollback` (default on with ESP-IDF), and `safe_mode` confirms the image |

Nothing compares versions, and nothing tells Ryan that a device is behind.

## Design

### 1. The release feed

- **Built in CI, on GitHub-hosted runners**:
  - homespeak-hardware gets a `firmware.yml` that builds all six envs.
  - Homespeak's `satellite1.yml` gets a release job.
  - Both run on a push to `main` (channel `main`) and on a tag `fw-v*` (channel `stable`). Pull requests build but
    publish nothing.
- **Published as a GitHub Release** in the repo that built it, one per build, named `fw-<version>`. Each release
  holds the `.bin` images (OTA images only; factory images stay CI artifacts for USB), a `manifest.json` and
  `manifest.json.sig`.
- **The manifest**, one per release:

  ```json
  {"schema": 1, "source": "homespeak-hardware", "channel": "main", "version": "1a2b3c4", "commit": "<40 hex>",
   "built_at": "2026-12-19T20:00:00Z", "build": 412,
   "images": [{"board": "nightstand", "variant": "std", "file": "nightstand-std.bin", "size": 1834496,
               "sha256": "<64 hex>", "rollback": "bootloader+app"}]}
  ```

  - `board` is the screen's `NSBOARD` marker, or `satellite1`.
  - `variant` is `std` or `p2only` (the Satellite1 has only `std`).
  - `build` (the workflow run number) orders releases. Homespeak never tries to order git hashes.
- **Signed with Ed25519.** One key signs for both repos. The private key is a GitHub Actions secret in both repos.
  Ryan makes the key and sets the secret; no agent ever sees it. The public key is in Homespeak's config directory
  (`firmware/keys.yaml`, not secret), with the repos it may sign for.
- **Homespeak ingests the feed:**
  - It polls each source's releases once an hour, and when you press **Check now** on the page.
  - It verifies the signature and then each image's sha256, and keeps the images in the data directory
    (`data/firmware/<sha256>.bin`, the last 3 per board and variant).
  - A release with a bad signature or hash is logged and never offered.
  - Images are downloaded over normal https from GitHub. The signature is what's trusted, not GitHub.

### 2. How devices report their version and board

The protocol 2 hello (screens) and the voice `hello` (Satellite1, voice screens) gain optional fields, as protocol
minor 1.3:

| Field | Example | Use |
|---|---|---|
| `fw` | `1a2b3c4` (already sent) | matched against the manifests' `version` |
| `board`, `variant` | `crowpanel-7`, `p2only` | which image fits. Today this is only inside the image (the marker) |
| `ota` | `{"rollback": "bootloader", "slot": 2031616, "state": "confirmed", "from": "9a567cc"}` | `rollback`: `bootloader`, `app` (nightstand_dev) or `none`. `slot`: the size of the other slot. `state`: `trial` (booted, not confirmed yet), `confirmed` or `rolled_back`, with the version it came from |

Firmware from before 1.3 doesn't send `board`. For that, the device's settings on the Devices page get a one-time
**Board** choice, so step 2 below works with no firmware change. The status line on each device card says one of:

- *Up to date (1a2b3c4, Dec 19)*
- *1a2b3c4 is newer than 9a567cc (Dec 16)* · **Update**
- *Local build 9a567cc-dirty; newest is 1a2b3c4*
- *Updating, 43 %* · *Restarting* · *On trial (confirms in 60 s)*
- *Rolled back from 1a2b3c4, running 9a567cc*
- *Locked* (below)

### 3. The device pulls the image

1. Homespeak sends the offer over the device's authenticated, pinned link:
   - screens: the reserved control `[5, 6, {...}]`;
   - the voice link: `fw.offer`.

   Both carry `{"id", "version", "url", "size", "sha256", "board", "variant"}`.
2. The device checks `board`, `variant` and `size` against itself and its free slot. It refuses
   (`fw.result {ok: false, error}`) if it is busy (section 5), if an image is already on trial, or (on
   `rollback: none`) always.
3. It downloads `url` from Homespeak's own https origin, the one sounds already come from
   (`https://<host>:8766/firmware/<offer id>.bin`):
   - The certificate pin is the same as the link's.
   - The request carries the device's own token.
   - The URL is good only for that device and that offer, for 15 minutes.

   The image streams into the other OTA slot, with `fw.progress {id, pct}` every 10 %.
4. Before the slot is made bootable, the device checks:
   - the **sha256** of what it wrote;
   - the image's own identity: the screens' `NSBOARD` marker (and `NSAPPROLLBACK` on an app-rollback board);
     the Satellite1's `esp_app_desc` project name.

   A mismatch erases the slot and reports `fw.result {ok: false, error: "hash"}`.
5. It reports `fw.result {ok: true}`, restarts, and comes back with `ota.state: trial` in its hello.

There is **no OTA listener and no OTA password**: a device only takes an image it fetched itself, from the server it
is pinned to, after that server offered it on the authenticated link.

- **Screens:** the `/update` upload page stays during the rollout, as the USB-free fallback, with its per-screen
  admin password (not shared). It goes behind a build flag once every screen has updated through Homespeak twice.
- **Satellite1:** the build drops `ota: platform: esphome` and the `ota_password` secret, along with the CI step
  that makes the throwaway password. A developer's local build can add it back through a `dev.yaml` package with
  their own secret; release images never have it.
- **Why ESPHome's `http_request` OTA isn't used:** it checks only an MD5, and it trusts the CA bundle (or nothing),
  not our pin. The component already has a pinned https client for `sound.fetch` (`ws_link.*`), so it gets its own
  update handler instead. The handler streams through that client into ESPHome's OTA backend (`esp_ota_*`).

**Trust chain:** the CI key signs the manifest. Homespeak verifies the signature and the hashes. The pinned,
token-authenticated link carries the hash to the device, and the device checks it. Homespeak can already control
every device it drives, so a compromised Homespeak gains no new power here. Checking signatures on the device
itself (ESP-IDF signed apps without secure boot) is a later option, out of scope as on the screens today. No
eFuses are touched.

### 4. Rollback and confirm-after-boot

- **Screens: as built.** A new image is on trial until it has been healthy for 60 s. Any reset before that, or the
  5-min deadline, puts the previous slot back. Homespeak adds the bookkeeping:
  - It shows *On trial* until the hello says `confirmed`.
  - It shows *Rolled back* when the hello says `rolled_back`, and won't offer that version to that device again
    until Ryan presses **Try again**.
  - A device that stays offline for 10 minutes after `fw.result ok` raises a warning on the page.
- **Satellite1: the same rules, built on ESPHome:**
  - `esp32: enable_ota_rollback: true`.
  - `safe_mode`: `boot_is_good_on_shutdown: false`, so a restart doesn't confirm a bad image, and
    `boot_is_good_after: 10min`, which is only a backstop.
  - The component calls `safe_mode.mark_successful` once the link has been up for 60 s without a break.
  - Its own 5-minute deadline calls `esp_ota_mark_app_invalid_rollback_and_reboot()` first.
  - It reports `ota.state` the same way, reading otadata as the screens do.
  - **Check at the first USB flash (#49) that the bootloader was built with rollback.** An OTA never replaces the
    bootloader.
- **nightstand_dev:** app-level rollback only, so a crash before `setup()` there still needs USB. Homespeak
  refuses to offer it an image without `NSAPPROLLBACK`, mirroring `ota_upload.py`. The option of USB-flashing
  its bootloader once (in person, with Ryan's OK) is in [Open questions](#open-questions-for-ryan).

### 5. Never during a voice turn or the doorbell

Homespeak starts an offer only when all of these hold. The device checks the ones it can see again before it writes
anything.

- No turn open on the device, and none in the last 60 s.
- No doorbell ring or camera page on any screen in the last 2 minutes (a doorbell event blocks updates everywhere,
  not just at the door).
- No timer or alarm ringing on the device, and none due in the next 15 minutes.
- No sleep sound playing on the device.

If a wake word or a doorbell ring arrives mid-download, the device stops at once and erases the slot, and the
offer fails with `busy`. The download is never worth more than the turn. Only the restart (20–40 s) can't be
interrupted, and it begins only after the checks pass again. **Update** waits up to 30 minutes for such a moment,
then gives up and says so.

### 6. Staged, opt-in, and approved by Ryan

- **Per-device opt-in.** Each device's settings get `firmware: {updates: off | offer}` in its config
  file (written through `Store.commit` like every other setting).
  - The default is `off`: the page still shows *out of date*, but offers no button.
  - Ryan turns on `offer` per device.
- **One at a time.** Only one update runs in the house at a time. The next can't start until the last is confirmed
  or rolled back.
  - There is no "update all" in this plan. A later batch would still list each device by name in the approval,
    and never include one with updates off.
- **Every update is Ryan's approval.**
  - The Update button works only for a signed-in owner session on the web page (D45), with the page's CSRF check.
  - Each approval names one device and one version, and expires after 30 minutes.
  - No voice tool, chat agent, device token or CLI command can create one, and none is added. A whole-API token can
    (D133, Dec 24 2026), through the same `POST /api/firmware/update`, and turn a device's updates on or off
    (D133 as amended Dec 28 2026), through the same `PUT /api/firmware/settings`.
  - Each approval and result goes into `data/firmware/log.jsonl`: who, when, the device, from and to, and the
    outcome.
- **No lock (D107).** The plan had a per-device `locked: true` that needed the device's name typed for every update.
  Ryan dropped it on 2026-12-21: **Updates from Homespeak** off is the whole protection. A device with updates off
  is never updated, by itself, by an API token or by an agent (a whole-API token can start an update on a device
  with updates on, and since Dec 28 2026 turn them on, D133); nightstand_dev keeps them off until Ryan turns them
  on.

## Build order and size

Sizes are worker (agent) time for the code, tests and docs. **The calendar is set by the hardware rounds and Ryan's
availability**, not by the code: in-person steps (USB at hand) can't be 8 am–6 pm Tuesday to Thursday.

| # | Step | Repo | Worker | Hardware and Ryan |
|---|---|---|---|---|
| 1 | **Release feed.** homespeak-hardware `firmware.yml`: build the six envs, write the manifest, sign it, publish the release. Homespeak `satellite1.yml`: the same for `satellite1`, plus dropping the esphome OTA platform and the throwaway password (that change lands with step 5's handler, or a CI image can't be updated at all) | both | 3 h | Ryan: make the Ed25519 key and set the two repo secrets (10 min, remote, any time) |
| 2 | **Read-only status.** Feed ingest and verify, the image store, the hello's optional `board`/`variant`/`ota`, the Board choice in device settings, the status line on the Devices page. Protocol doc for `fw.offer`/`fw.progress`/`fw.result` written here, so steps 4–5 can start | homespeak | 3 h | None. Ryan glances at the page (remote) |
| 3 | **The update orchestrator.** Offers, the per-offer download URL, the busy checks, one at a time, opt-in, owner approval with expiry, the log, the progress UI. Tested against a fake device (like `tools/pair_test.py`) for every refusal path | homespeak | 5 h | None |
| 4 | **Screen firmware: pull OTA.** Offer handler, pinned https download into the slot, sha256 and marker and size checks, its own busy check, progress, `ota.state` in the hello. Publish the `test-never-healthy` and `test-panic` envs to a `test` channel that only a device set to it sees | homespeak-hardware | 5 h | **Round A on voice_dev:** a good image, a never-healthy one and a panic one, each rolling back (1.5 h). In person for the first run, since a brick needs USB; later runs can be remote. Then **round B on the lab-wall CrowPanel** (4 MB, size limit): remote, 45 min. A Waveshare 7B round if one is in service |
| 5 | **Satellite1 firmware: update handler.** Offer handler on the component's pinned client, the ESPHome OTA backend, the sha256 and project-name checks, rollback through `enable_ota_rollback` and `safe_mode` with our own confirm and deadline, the esphome OTA platform removed, host tests | homespeak | 5 h | **Needs #49's bring-up first** (USB flash, Wi-Fi and pairing: in person). **Round C**: a good image and a never-healthy one, in person, 1.5 h |
| 6 | **Rollout.** Ryan opts devices in one at a time and approves each update. nightstand_dev goes last: its updates stay off until Ryan turns them on | — | 0.5 h per device | Ryan's click per device (remote). nightstand_dev: only when Ryan says so |

**Total: about 21 h of worker time and 3–4 hardware rounds** (about 4–5 h of Ryan's time, at least two of them in
person). Steps 1 and 2 can run in parallel, and step 3 follows step 2. Steps 4 and 5 can run in parallel once
step 2 fixes the messages, and their code can be ready before the hardware is. The critical path is therefore
round A (the first in-person slot outside Tue–Thu 8–6, such as a weekend or a Monday or Friday evening), then
round C, which waits on #49. Steps 1–3 alone give Ryan the "you're out of date" view, with no firmware change and
no hardware time.

## As built (steps 1 and 2)

Asked for by Ryan on 2026-12-20 ("work on the update detection logic and firmware version tracking"). The open
questions took their recommended answers as defaults: the signing key only as an Actions secret (D87), every main
build offered, and updates off per device (D88).

- **The feed.** `tools/firmware/release.py` (homespeak-hardware's `scripts/fw_release.py` is a copy) writes the
  manifest from the images and their sidecars, signs it with `FIRMWARE_SIGNING_KEY` and checks the signature
  against the public key before anything is published. homespeak-hardware's `firmware.yml` builds all six envs;
  Homespeak's `satellite1.yml` adds a release job. Both publish on main as a prerelease `firmware-<run>-<attempt>`
  and keep the newest 10. A pull request signs but doesn't publish.
- **Versions.** The screens needed no firmware change: their hello already says `fw` and the board, and the
  `+p2only` suffix marks the variant. The Satellite1 now says `board` and `variant` (protocol 1.3), and CI builds
  it with its commit as the version (`satellite1-<commit>`; a local build is still `satellite1-dev`). The `ota`
  field (trial, confirmed, rolled back) waits for step 4.
- **The check.** `core/firmware.py` polls the releases hourly, keeps only verified manifests (`data/firmware/
  feed.json`, checked again on load), remembers what each connected device runs, checked every minute whether or
  not the page is open (`devices.json`), and answers
  up to date / newer firmware (with commits behind, from GitHub's compare) / not a release build / no release for
  the board. The Devices page shows it under Hardware, and the list says "newer firmware available".
- **Differences from the design above:** the public key is in the code, not `firmware/keys.yaml` (it is the
  project's key, not house config). Core doesn't download images yet; that comes with step 3, when one is offered.
  The Board choice already existed (a screen's Board type), so nothing was added for it.

## As built (steps 3 to 5)

Asked for by Ryan on 2026-12-20 ("Yes, finish building out this mechanism"). Decision D98.

- **Homespeak, core** (`core/firmware_updates.py`). A job is `waiting → offered → downloading → restarting → trial
  → confirmed`, or `rolled_back`, `failed`, `expired` or `cancelled`. Jobs are kept in `data/firmware/jobs.json`.
  - `POST /api/firmware/update {device, version, confirm}` starts one. A signed-in person or a whole-API token
    approves (D133; a scoped token can't, and the job names the token in `approved_by`). It also refuses a device with updates off,
    any version but the newest, an image without app rollback (screens), and a second job while one is active.
  - Core downloads the image into `data/firmware/images/<sha256>.bin` and checks its size and sha256.
  - A job waits up to 30 minutes for the device to be idle. It restarts that wait while the doorbell is up or
    rang in the last 2 minutes.
  - A job fails after 3 minutes without word from the device, or 10 minutes without the restart. It reads the
    new `fw` and `fw.state` to tell confirmed from rolled back (8 minutes on trial at most).
  - `PUT /api/firmware/settings {device, updates}` sets the device's `firmware:` block in devices.yaml.
    A whole-API token can call it too (D133, Dec 28 2026). Besides it and `POST /api/firmware/update`, API tokens
    can't reach any `/api/firmware/` path (`TOKEN_DENIED`). Saving a device onto another voice id or screen turns its updates off (D133) until a person
    or a whole-API token turns them on again here, and a token can't restore a devices.yaml that changes a device's
    updates.
- **Homespeak, voice** (`voice/firmware.py`).
  - The relay sends `fw.offer` and `fw.cancel` and serves `/v1/firmware/<offer>.bin` ([protocol](../protocol.md#firmware-updates)).
  - It works out what blocks an offer: a turn, the minute after one, a ringing timer or one due within 15
    minutes, a sleep sound.
  - It cancels an offer when a turn starts on that device.
- **The Devices page.** Under Hardware → Firmware:
  - an **Update to <version>** button (with a confirm);
  - the job's progress line, with **Stop**;
  - the toggle **Updates from Homespeak** (a **Locked** toggle was here until D107).
- **Screens** (homespeak-hardware ab7c0df and f1d95f1, `docs/ota-rollback.md` "Updates from Homespeak").
  - `core/fw_offer` checks the offer (Monocypher Ed25519, vendored).
  - The image comes over the link's pinned https: a PSRAM-stack task downloads, and the loop task writes flash.
    The board marker and sha256 are checked before `Update.end()`.
  - The restart goes through the existing pending-verify or app-level trial.
  - The screen refuses a build at or below the last one it wrote.
  - The CrowPanel image is at 96.9 % of its slot.
- **The Satellite1** (step 5, `esphome/components/homespeak/fw_offer.*` and `homespeak.cpp`; esphome/README.md
  "Updates from Homespeak").
  - The same offer check as the screens.
  - The pinned https download goes straight into the OTA slot with `esp_ota_*` from the worker (internal-RAM stack),
    so there is no ESPHome OTA and no password.
  - The component turns on bootloader rollback itself and confirms after 60 s connected, or rolls back at 5 min.
    That works with or without ESPHome's `ota:`, which #80 removes from the published builds.
  - The same build floor (NVS) as the screens.
- **Still to come:** the rollout (step 6): one device at a time, the spare screen first.

## Risks

| Risk | Mitigation |
|---|---|
| A bad image bricks a board whose rollback can't save it (crash before `setup()` on an app-rollback bootloader) | Offered only with `NSAPPROLLBACK`. nightstand_dev's updates stay off. Round A proves the rollback on voice_dev first, in person |
| A bedroom device restarts at night | Ryan starts every update. The busy checks block during sleep sounds and before alarms. The restart is under 40 s |
| The CrowPanel image outgrows its 1.94 MB slot | The hello reports `slot`, and Homespeak never offers an image that doesn't fit. The CI build fails above 98 % |
| The signing key leaks | It lives only in GitHub secrets. Rotating it means a new key in `firmware/keys.yaml`, and old releases stop being offered |
| Downloads starve the voice link (as the doorbell frames did) | The image comes over its own https request, not the wss link. Updates are one at a time and never during a turn |
| GitHub is down or rate-limits | Images are cached in the data directory, and the feed is only polled hourly |

## Open questions for Ryan

1. **Signing key:** one Ed25519 key for both repos, held only as GitHub secrets (recommended), or a key kept
   offline with you that signs by hand?
2. **Default:** `updates: off` per device until you turn it on (recommended), or `offer` for all but the locked
   ones?
3. **Channel:** offer every `main` build, or only tagged `fw-v*` releases?
4. **nightstand_dev's bootloader:** USB-flash it once (in person, your OK) for real rollback, or keep its app-level
   rollback?
5. **Screens' `/update` page:** keep it after the rollout as a fallback, or remove it once every screen has
   updated through Homespeak twice?
