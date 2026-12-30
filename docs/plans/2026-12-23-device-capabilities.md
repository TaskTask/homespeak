# Per-device capabilities: only show what a device can do

Approved Dec 23 2026 (item 280), built in the phases below. Issue: TaskTask/homespeak#159. Decision: D124.

Ryan: "we're going to need some way to track per-screen capabilities across the different supported hardware and
apps, so that we only show options available for that device ... preserve backward compatibility and a great ux."

## Decisions (Ryan, Dec 23 2026)

1. **Anything the device can't do is hidden**, whether the hardware or the firmware is why. Only *unknown* (never
   connected, nothing to infer from) still shows, with a note.
2. **A setting the device can no longer do is kept**, with a warning and a Remove button.
3. **The voice agent offers the nearest device that can.**
4. **The owner can switch a capability off per device**, with the same knob as the permissions design's device groups
   (D41): `off:` on the device in `devices.yaml` takes capability names as well as (later) group names.
5. Taken as recommended: `devices.yaml` `capabilities: [voice, display]` stays the role; the device-reported set is
   `caps` in the API. Release manifests may list each image's caps (phase 4), so the device page can say what an
   update adds. The page editor sizes its preview from the screen's reported resolution when it has one (the Pi).

## What exists today

The devices already say a lot about themselves. The server reads it in three places, each in its own way, and the web
page and the voice agent see almost none of it.

| Where | What the device says | Who reads it today |
|---|---|---|
| `devices.yaml` `capabilities:` (D23) | The role: `[voice]`, `[display]` or `[voice, display]`. Written by the owner, not the device | Voice engine and core (which devices are voice devices, screen pairing) |
| Voice `hello` `caps{}` (protocol.md, 1.0 to 1.9) | `wake_words`, `sounds`, `generated`, `speaker`, `aec`, `display`, `playout_s` (1.3), `preroll` (1.4), `notices` (1.7), `media{formats, rates, channels, buffer_s}` (1.9), `screen: "2.0"` (a protocol 2 screen); also `board`, `variant` (1.3), `fw`, `diag` | `Hub` keeps `display`, `notices` and `lead_s` on the satellite; `media` goes to the media controller; sounds to the sound controller. Only `fw`, `board` and `variant` reach `/api/devices` |
| Pair `hello` (1.2) | `kind` (`voice`, `display`, `both`), `model` (e.g. `satellite1`) | Pairing and the Devices page's label |
| Screen 1.0 `event,startup` (MQTT) | `screen=<w>x<h>`, `board=`, `fw=`, `caps=cardData+touch+doorbell[+lux][+voice][+p2]` | `screens/protocol.py` parses `caps` into `Announcement.caps`; the screens status passes `firmware` and `reported_board` on, not `caps` |
| Screen protocol 2 `hello` `[32, proto, fw, board, w, h, caps, hashes]` | `caps` as 1.0's plus `photo`, `layout`, `cache` (SD card) | `ScreenSession.has_cap()` gates the photo page, keys 5 and 6 (density, home layout) and the SD card sync. Not shown anywhere |
| `screens/<name>.yaml` `board:` | `sunton-4.3`, `crowpanel-7` or `waveshare-7b`, chosen by the owner (the page offers "Use that" when the screen reports another) | Preview canvas; the CrowPanel's subset icon font is checked on save |
| `data/firmware/devices.json` | Last firmware, board and variant seen per device | Firmware page, so an offline device still shows what it ran |

What the web page does with this today: nothing is hidden. It warns in words instead: "Needs screen firmware that
supports them (the Homespeak link)" under density and split clock; "Needs screen firmware with the photo page; older
firmware shows the clock" under photos. Page groups (D118) need firmware that sends `swipe_next`/`swipe_prev`, and
nothing says so. The Firmware section shows for every device, whether or not its link can take an update. The music
tool already asks the media controller whether a device can play (`caps.media`, linked), so "play music on X" has its
own one-off check.

Devices in play: the Sunton 4.3" nightstand screens, the Waveshare 7B, the CrowPanel 7 (4 MB, subset icons), each in a
`std` and a `p2only` build; the Satellite1 (ESPHome); the Voice PE build (`esphome/voice-pe*`); the Mac app
(NightstandVoice, `caps.display`, no Homespeak OTA); web chat (no device); and the planned Raspberry Pi screen app
(item 279, planned separately), whose resolution is whatever its panel is.

So the gap is not "devices don't declare capabilities"; it is that there is no single place that turns these four
announcement formats, the board and the firmware version into one answer ("can this device show photos?"), keeps it
when the device is offline, and gives it to the page and the agent.

## Recommendation

**One capability resolver on the server that normalises what each device already sends, fills gaps from a table of
known boards and firmware versions, remembers the last answer per device, and hands one `caps` object to the web page
and the voice agent. Devices add new keys to the hellos they already send; no new message, no protocol major.**

Why this one, against the alternatives:

- *A new `capabilities` message or a protocol major.* Every device in the house would need new firmware before the page
  could hide anything. The hellos already carry most of it, and both sides already ignore unknown keys.
- *Owner-written capabilities in `devices.yaml`.* The owner would have to know what each firmware build supports, and
  it would be wrong after every update. Kept only as an override (below).
- *Each page section checks the raw hello itself* (what `has_cap` and the hints do today). That is how we got four
  formats and no offline answer.

## The capability model

A capability is a name, a value and where the value came from.

```json
"caps": {
  "speaker":       {"value": true,  "source": "declared"},
  "media":         {"value": {"formats": ["flac", "mp3"], "channels": 2}, "source": "declared"},
  "screen.size":   {"value": {"w": 800, "h": 480}, "source": "declared"},
  "screen.touch":  {"value": true,  "source": "declared"},
  "screen.photo":  {"value": false, "source": "declared", "needs": {"fw": "a1b2c3d", "why": "firmware"}},
  "sensor.light":  {"value": true,  "source": "inferred", "from": "board sunton-4.3"},
  "ota":           {"value": "homespeak", "source": "inferred", "from": "board sunton-4.3"}
}
```

Three states, not two: **yes**, **no**, and **unknown** (the device has never connected and nothing can be inferred).
"No" is split by why, because the page treats them differently: the **hardware** can't (a CrowPanel has no SD card
slot), or the **firmware** can't yet (an update would add it).

### Names (first set)

Dotted groups, lowercase, stable once shipped. The registry (`core/capabilities.py`) holds for each one: a label and a
one-line explanation for the page, the protocol minor or firmware build it arrived in, and what it gates.

| Name | Value | Comes from today | Gates |
|---|---|---|---|
| `voice` | bool | `devices.yaml` role | Voice settings, agent |
| `display` | bool | role, `caps.display` | Screen settings, page editor |
| `mic`, `speaker`, `aec` | bool | voice hello `speaker`, `aec`; `mic` implied by a voice link | Voice settings, sounds |
| `media` | object | `caps.media` (1.9) | Music settings, "play music on X" |
| `sounds.generated` | list | `caps.generated` | Sleep sounds the device makes itself |
| `notices` | bool | `caps.notices` (1.7) | Alert and doorbell ring settings |
| `preroll` | bool | `caps.preroll` (1.4) | Diagnostics only |
| `timers.show` | bool | `display` or a screen | Timer countdown on the device |
| `screen.size` | `{w, h}` | 1.0 `screen=`, protocol 2 hello `w`, `h` | Page editor canvas, density |
| `screen.touch` | bool | `touch` | Pages with buttons (a touchless display gets view-only pages) |
| `screen.p2` | bool | `p2`, `caps.screen: "2.0"` | Protocol 2 switch on the device page |
| `screen.layout` | bool | `layout` | Density, split home layout |
| `screen.photo` | bool | `photo` | Photo screensaver |
| `screen.cache` | bool | `cache` (SD card present and usable) | SD card photo sync, card status |
| `screen.doorbell` | bool | `doorbell` | Doorbell page type |
| `screen.data` | bool | `cardData` | Dashboard page type |
| `screen.swipe` | bool | nothing yet; inferred from firmware build | Page groups (D118) |
| `screen.icons` | `"full"` or `"subset"` | board (`crowpanel-7` is subset) | Icon picker shows only the icons it can draw |
| `screen.backlight` | `"pwm"`, `"onoff"` or none | board | Brightness editor (levels or just on and off) |
| `sensor.light` | bool | `lux` | "Follow the room's light" brightness mode |
| `ota` | `"homespeak"`, `"esphome-usb"`, `"app"`, none | board and model | Firmware section: an Update button, "update over USB" or "the app updates itself" |

New firmware adds `swipe`, `backlight` and `ota` to the caps it already sends; until then they are inferred.

### How a device declares them

No new message. Each device keeps its current hello and adds keys:

- **Voice hello** (`caps{}`, JSON): new keys at protocol **1.11** (1.10 went to the device's `diag` message, #166), all optional: `screen{w, h, touch}` for a device
  that shows its own UI (the Mac app, the Pi app), `ota` (`"homespeak"`, `"app"`, ...), `timers` (it shows
  countdowns). An older server ignores them.
- **Screen protocol 2 hello** (the `+`-joined string): new names `swipe`, `backlight-pwm`, `ota`. The firmware's minor
  goes up; older servers ignore names they don't know (they only look for theirs).
- **1.0 `event,startup`**: unchanged. 1.0 is on its way out (screen-protocol-2.md step 5).

**The tri-state rule.** A device that speaks protocol minor *N* and does not send a capability that arrived at or
before *N* doesn't have it: **no**. A capability that arrived after the device's minor (or a firmware build after the
device's) is **unknown** from the hello, and the inference table decides. This is what stops a Satellite1 on 1.3 from
being told "no music" just because it predates `caps.media`'s key, and lets a 1.9 Satellite1 without `media` really
mean no.

### Server-side defaults for devices that say nothing

`core/capabilities.py` has a table, by board or model, then by firmware build or protocol minor:

| Match | Inferred |
|---|---|
| board `sunton-4.3` | `screen.size` 800x480, `screen.touch`, `sensor.light`, `screen.backlight: pwm`, `screen.icons: full`, `ota: homespeak`; `screen.cache` only if the hello says so (the card can be out) |
| board `waveshare-7b` | 1024x600, touch, `screen.backlight` per its backlight map, `ota: homespeak`, no SD card slot unless it says so |
| board `crowpanel-7` | 800x480, touch, `screen.icons: subset`, `ota: homespeak` (tight: 97 % of the slot) |
| screen firmware older than the build with D118 swipes | `screen.swipe: no (firmware)` |
| model `satellite1` | `mic`, `speaker`, `aec`, `notices` (1.7+), `media` (1.9+, from the hello), `ota: esphome-usb` until Satellite1 OTA ships |
| Voice PE build | `mic`, `speaker`, `aec`, `ota: esphome-usb` |
| `fw` starting `mac-` | `display`, `mic`, `speaker`, `ota: app`, no backlight, no light sensor |
| web chat | nothing device-shaped: no sounds, no music, `display` only inside the page |
| no hello ever, no board | everything **unknown** |

The declared value always wins over the table; the table only fills **unknown**. The owner's `board:` in the screen's
file fills in for a screen that never said its board.

### Owner overrides

`off:` on a device in `devices.yaml` (`off: [media]`) turns a capability off on a device that has it (a speaker that
should never play music). It is the permissions design's per-device off switch (D41): the same list will take group
names (`calendar`, `mail`) when groups are built. It can only turn things off: the owner can't claim hardware a device
doesn't have. A capability that is off resolves to **no** with source `off`, and the page shows it under "Switched
off" with a switch to turn it back on, so it is never lost the way a hardware gap is.

## Storage

- **Live:** the voice engine's `/status` adds each device's raw `caps` (it already sends `fw`, `board`, `variant`);
  the screens engine's status adds the announcement's `caps`, the protocol 2 hello's `caps`, `w` and `h`.
- **Resolved, in core:** `_enrich_device` calls `capabilities.resolve(role, voice_hello, screen_hello, board, model,
  fw, overrides)` and puts `caps` on the device row of `/api/devices` and `/api/devices/{name}`.
- **Remembered:** the last resolved set per device goes in `data/devices/caps.json`, written next to
  `data/firmware/devices.json` (same `note_seen` loop, once a minute and on change), so an offline device still shows
  the right options with "as of its last connection". It is runtime data, not config: never in the config directory,
  never through `Store.commit`, no history.
- `devices.yaml` `capabilities: [voice, display]` stays as the owner's role, read as before. Old files load unchanged.

## How the web page uses them

One helper in the page, `can(dev, name)`, returning `{state: yes | no | unknown, why: hardware | firmware, label,
explanation, needs}`. Every section asks it; no section reads a hello.

The rule for each option:

| State | What the page does |
|---|---|
| yes | Show it as today |
| no (hardware, firmware or switched off) | **Hide it** (decision 1). The device page's "What it can do" list says what it lacks, and for a firmware gap that an update would fill, says so there ("Photos: needs newer firmware"), next to the Firmware section |
| unknown | Show it, enabled, with a quiet note: "Not confirmed yet: the screen hasn't connected." A new device being set up must not lose its options |
| set, but now no | Keep the setting, mark it: "This screen can't show photos, so it shows the clock. Remove" (never drop config silently; a rollback or a board change shouldn't eat the owner's settings) |

Where it shows:

- **Device page:** a short "What it can do" list (speaker, music, light sensor, SD card, touch, 800x480, updates over
  the air), each with where it came from on hover ("the screen said so", "from its board").
- **Screen settings:** brightness editor offers "follow the room's light" only with `sensor.light`, levels only with
  `screen.backlight: pwm`; density and split clock with `screen.layout`; photos with `screen.photo`; SD card status with
  `screen.cache`. The two existing "Needs firmware that supports..." hints become the firmware state above.
- **Page editor:** page types it can't draw (doorbell, dashboard) are hidden by the same rule; page groups
  need `screen.swipe`; the icon picker filters to the subset on `screen.icons: subset` (today that is only a save
  error); the preview canvas uses `screen.size`, so the Pi's arbitrary resolution needs no new board entry.
- **Sounds and music:** music settings only with `media`; sleep sounds the device can't make itself say they stream.
- **Firmware section:** shown with an Update button for `ota: homespeak`, "Updated over USB" for `esphome-usb`,
  "The app updates itself" for `app`, and not at all for web chat.
- **Add device dialog:** the board choice fills the inferred set, so the editor is right before the first connect.

## How the voice agent uses them

- **Device context:** the turn context that already names the activating device and its paired screen adds a short
  list of what each device can do, only for capabilities tools care about (`media`, `display`, `timers.show`,
  `notices`). Kept to a few words a device so the prompt doesn't grow much.
- **Tools check, not the model:** `play_music`, `show_on_screen`, sleep sounds, brightness and timer display all call
  the same resolver before acting. The music tool's own check becomes `can(device, "media")`. A refusal is a tool
  result with a reason and, where there is one, the nearest device that can ("The bedroom screen can't play music.
  The bedroom speaker can."), so the model says something useful instead of failing.
- **Routing:** display routing (D38) already skips screenless devices; it uses `display` from the resolver instead of
  `sat.display`.
- Evals: a must-pass case "play music on the bedroom screen" (a screen without `media`) that offers the speaker, and a
  case where the target can.

## After an OTA, or a rollback

Every reconnect sends a fresh hello, so capabilities are recomputed on every link up; nothing is cached on the device's
behalf beyond the "last seen" file.

- On a change (new or lost capability) core logs it and the Devices page refreshes the device; a lost capability that
  a setting uses shows the "set, but now no" note above. A rollback to older firmware is the usual cause.
- **Before** an update: firmware release manifests (firmware-updates.md) gain an optional `caps` list per image, so
  the "What it can do" list can say "Update to build X to get photos" and the update confirmation can list what's new.
  Without it the page only says "needs newer firmware".
- Switching a screen between protocol 1.0 and 2 changes what it says; the resolver reads whichever link is live, and
  1.0's narrower caps don't erase the protocol 2 answer for a screen that has spoken 2 before (it is "firmware: on 1.0
  now").

## Apps: the Mac app and the Pi screen

- **Mac app (NightstandVoice):** already sends `caps.display`, `speaker`, `aec` and `wake_words`. Adds, at 1.11 (with its next release),
  `screen{w, h, touch: false}` (its window), `ota: "app"`, and `timers: true`. Until then the `mac-` table row covers
  it.
- **Raspberry Pi screen app (item 279):** declare from day one, with no inference row needed. Recommended: speak the
  protocol 2 screen hello with its own board id (e.g. `rpi`), its real `w` and `h`, and the caps string (`touch`,
  `photo`, `layout`, `cache` if it keeps photos on disk, `swipe`, `backlight-pwm` only if it can drive the panel's
  backlight, `lux` if a sensor is fitted); and, if it has a mic and speaker, the voice hello with the same keys as the
  Satellite1. The worker planning the Pi app should take these names.
- Any future app or board: one registry entry for a new capability, one table row only if old builds exist.

## Tests

- `tests/test_capabilities.py`: the resolver from recorded hellos (a Satellite1 on 1.3 and on 1.9, the Mac app, a
  Sunton on 1.0 MQTT, a Sunton on protocol 2 with and without an SD card, a 7B, a CrowPanel, Voice PE, a device never
  connected); the tri-state rule; declared beats inferred; an override can only turn off; an unknown capability name
  from a newer device is kept but not shown.
- `tests/test_device_editor.py` and the web API tests: `/api/devices` has `caps`; an offline device keeps its last
  set; the remembered file is not in the config directory.
- Page tests for `can()`: hide on hardware, disable with the update link on firmware, enabled with the note on unknown,
  kept-with-warning on a lost capability.
- Voice: tool tests for the refusal and the alternative device; the music tool's existing tests still pass through
  the resolver; the two eval cases above.
- Protocol: a 1.11 hello with the new keys against an old-server fixture (ignored), and a 1.9 hello against the new
  server (inferred). `docs/protocol.md` and the hardware repo's `docs/protocol-2.md` list the new keys.

## Rollout

Each phase ships alone and keeps every device in the house working as it does today.

1. **Resolver, read-only.** `core/capabilities.py` with the registry and the table; engines pass raw caps in their
   status; `/api/devices` gets `caps`; the device page shows "What it can do". No option hidden yet. Old firmware: all
   inferred, which is the check that the table is right for the house.
2. **Remember and gate the page.** `data/devices/caps.json` keeps what each device last said, so an offline device
   keeps its answer ("as it said when it last connected"). The page's `can()` and `shown()` hide density and home
   layout (`screen.layout`), the photo screensaver (`screen.photo`) and the doorbell and dashboard page types
   (`screen.doorbell`, `screen.data`) on a screen that can't, keep such a setting with a warning and Remove, and note
   what isn't confirmed yet; the Mac app's Firmware line says the app updates itself. Unknown always shows, so nothing
   a device has today disappears. Left for when it has something to gate: page groups (no firmware says `swipe` yet,
   phase 4), brightness that follows the light sensor (the editor has no such mode), and the icon picker (the
   CrowPanel's subset is still checked on save).
3. **The off switch and the voice agent.** `off:` on a device (D41's list) with the page's "On this device"
   switches (music, alerts on the ring), enforced in the voice engine: no music player and no music tool target with
   `media` off, no ring alerts with `notices` off, applied on a config reload without a restart. The voice engine
   resolves a device's capabilities the same way (`Hub.device_caps`), and the music tool, asked to play on a device
   that can't (switched off, firmware too old, a screen with no speaker, not connected), says why and offers the
   nearest that can: a device in that room that plays, else that room's speaker, else this device. Not changed: the
   turn context the model reads (it is part of every recorded eval's prompt, so adding capabilities there means
   re-recording the evals with keys), and no new eval cases (they need recording too); the tool results carry the
   reason and the alternative instead, and the unit tests hold them.
4. **Devices declare the rest.** The server reads protocol 1.11's `caps.screen{w, h, touch}`, `caps.ota` and
   `caps.timers`, and the protocol 2 caps names `swipe`, `backlight-pwm` and `ota`, which homespeak-hardware's
   screens now send (its own PR). The CrowPanel 7.0's backlight is on or off, so its row says it doesn't dim and its
   screen settings say levels above 0 mean on. Not in this phase: the Mac app and the Satellite1 firmware keep their
   hellos (a Mac change cuts a signed app release, a Satellite1 change a firmware build, and their table rows already
   describe them; they take the 1.11 keys with their next release), and release manifests listing caps (CI doesn't
   know what a build can do at run time, such as a light sensor or a card: left as a follow-up on #159).
5. **Ready for the Pi screen app** (item 279, the Home chat builds it). What it needs from Homespeak is in place:
   the protocol 2 hello with its own `board` id, its real `w` and `h`, and the caps names for what it does
   (protocol.md, "What a device can do"); with voice, the voice hello's 1.11 keys too. The page editor previews a
   board it doesn't know at the compiled size nearest the screen's reported resolution (1280x800 draws as the 7B's
   1024x600) and says so. Left for the Pi work: `screens/<name>.yaml`'s `board:` takes only the three boards today
   (screens/model.py), and a preview at the Pi's own size needs a WASM build for it (homespeak-hardware tools/web).
   **Then (D147):** with the three names sent together, a protocol 2 hello that has any of them makes a missing
   one a no, so swipe groups hide on a screen that can't swipe (a group it has is kept, with a warning and
   Remove); a subset-font screen's icon fields offer only the icons it draws; the wake chime needs a speaker; and
   the music tool takes "the bedroom screen" as a screen (an eval case: a screen alone in a room offers that room's
   speaker). Still not gated: brightness that follows the light sensor (no such mode).
6. Later: drop table rows nothing needs; `screen.touch: false` displays get view-only pages.

## Questions for Ryan

Answered Dec 23 2026: see [Decisions](#decisions-ryan-dec-23-2026).
