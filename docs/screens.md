# Screens (phase 2)

Custom-firmware screens on protocol 1.0, and on protocol 2 per screen. Live on one screen: voice_dev (the spare)
runs on Homespeak over protocol 2 since 2026-12-16 ([screen-protocol-2.md](screen-protocol-2.md#live-on-voice_dev-2026-12-16)).
The other house screens stay on the NSPanel add-on until each one is cut over ([deploy.md](deploy.md#moving-screens-from-the-old-add-on)). NSPanel
and Tasmota are not implemented here. `protocol: 2` in a screen's file drives it on protocol 2 over its voice link
once the screen says hello there, and on 1.0 until then ([screen-protocol-2.md](screen-protocol-2.md), D30, D31).

## Clean-room provenance

The wire format was written from the MIT firmware in `TaskTask/homespeak-hardware` (`src/core/page_model`, the
protocol comments, and the UI's tap strings) and from Homespeak's own plan docs. No source from
`rgregg/nspanel-lovelace-ui` was copied, translated, or included: not the Python backend, and not the
add-on's JS, CSS or HTML.

The preview under `src/homespeak/core/ui/preview/` is the MIT build of homespeak-hardware `tools/web`
(commit `86410ec`, recorded in `build-info.json`), so it draws the firmware's Homespeak theme (amber accent,
teal-tinted surfaces, the wordmark font; homespeak-hardware `docs/design-system.md`). The icon font and Roboto are
Apache 2.0 and the wordmark's Nunito letters are OFL 1.1; their license files are next to the fonts.

To refresh it after a firmware look change: in homespeak-hardware, `tools/web/build.sh`, then copy
`tools/web/dist/*` over `src/homespeak/core/ui/preview/`. `tests/js/preview.test.mjs` checks the copy draws the
theme (the theme came in homespeak-hardware `b6f7bce`; a build older than that fails it). The page loads that preview with `script-src 'self' 'wasm-unsafe-eval'`. If the
drawing cannot start, the same command list is shown as text.

## The Raspberry Pi screen

A Raspberry Pi on a 1024x600 HDMI touch panel runs the screen firmware's own UI and protocol code as a Linux program
(homespeak-hardware `src/linux`, its `docs/linux.md`; item 279, #177, D128). To Homespeak it is one more screen:
board `rpi-hdmi-1024x600` (a screen file may name it; the page editor previews it at its size), the 7B's geometry,
paired like any screen (`pi-` and the last 6 hex of its MAC, approved on the Devices page with the code and the short
pin), protocol 2 only on its own pinned wss link, and updated through `fw.offer` like the boards: its release image
is the program itself, under its own board in the hardware repo's signed manifest. Its protocol 2 hello says its real
size and the caps names `touch`, `doorbell`, `photo`, `cache` (the photo cache is a folder on the Pi's disk),
`layout`, `swipe` and `ota`; no `backlight-pwm` (the panel's brightness is its own dial) and no `lux` (no light
sensor), so the display is always on: the sleep timeout moves it to the clock or the photos, never off. Photo frames
get the 7B's 56 KB budget. It serves nothing on the network: its control socket (status with the pairing code,
screenshot, tap) is local, used over SSH.

## What a screen file holds

`screens/<name>.yaml`, checked by `homespeak check` and by every save. `enabled: false` means the engine
logs the screen's startup and does not publish, so the add-on can keep driving it. Pages are `grid`,
`entities`, `thermo`, `data` and `doorbell`. The doorbell is never the default page and never sits in the
carousel. `popup: quietHours` with `quiet_start` / `quiet_end` (`HH:MM`, the screen's time zone, and the range
may cross midnight) suppresses a real ring; a test ring (`POST api/screens/<name>/ring`) still shows the page.
At night (voice.yaml `night:`, 21:00 to 07:00 when unset, in voice.yaml's `timezone`, not the screen's) a screen whose device, or the voice device it is paired
with, has `quiet: always` in devices.yaml (a nightstand) stays dark for a ring and keeps an info chip for the
morning instead ("Front door rang 2:14 AM", one per night, up until 4 hours after the night ends; it goes through
the voice engine's alerts, so the screen needs its voice link). Every other screen shows the doorbell as by day
(D105, #93).

`homespeak import-screens --panels panels.yaml --devices panel_devices.yaml --out <config>` copies custom
panels (model `custom`, a row in `panel_devices.yaml`, a `cardData` or `cardDoorbell` page, or `--include NAME`).
Every imported screen is written disabled. A password in `panel_devices.yaml` is reported and not written.
An NSPanel-only card (`cardMedia` and the rest) fails that panel with the panel's name in the message.
A background other than `ha-dark` or `black` is saved as `ha-dark` and warned about.

How the list pages are drawn, per screen (protocol 2 firmware whose hello caps say `layout`; other screens ignore
both, and a screen on 1.0 never gets them):

```yaml
density: comfortable    # or compact. The home, grid and entities tiles: comfortable is the 4.3"'s physical tile
                        # size on every panel, compact fits more. Grids reflow to as many columns as fit, and a long
                        # entities list goes to two columns on a wide screen.
home_layout: classic    # or split. The home page (a grid page with no prev/next buttons): classic is the clock and
                        # date over one row of up to 4 tiles; split puts the clock, the date and up to 4 sensors
                        # (text items) as chips on the left and up to 6 buttons as tiles on the right.
```

`ha_legacy_panel: nightstand_dev` (optional, a-z 0-9 _): the panel name this screen had on protocol 1.0, so on
protocol 2 it takes over that panel's Home Assistant entities and their history (D127,
[deploy.md](deploy.md#devices-in-home-assistant-mqtt-discovery)). A screen setting (`PUT api/screens/<name>/settings`).

`greeting: false` (optional; on by default, #20, D151): no greeting on this screen. With it on, "Good morning",
"Good afternoon" or "Good evening" (from 5:00, 12:00 and 17:00 to 22:00, in the house's time zone) shows as a
banner for a few seconds when the room comes alive. That is a tap that wakes the screen from its screensaver, or a
step up in its light sensor's lux: at least three times the lowest reading of the last 3 minutes and 25 lx more, as
when a lamp or the ceiling light comes on or the shades open. It shows at most once per part of the day on each
screen, never at night, and never on a screen that is quiet at night (`quiet: always`) in the house's night. The screen
engine (`screens/greeting.py`) sends it through the voice engine as an info banner to this screen alone with
`reach: banner_now`. So it shows only on a screen that is linked now and draws banners, and not in its alert quiet
hours (below). A greeting the screen didn't get (its quiet hours, offline, the voice engine down) doesn't count, and
the next trigger in that part of the day tries again. A banner never lights a dark room (the firmware's rule). The device page's **Greet when the room
comes alive**; a screen setting.

`alert_quiet: {start: "20:00", end: "07:00"}` (optional; none by default): the screen's alert quiet hours (D136). In
the house's time zone (voice.yaml `timezone`), not the screen's; the range may cross midnight, and the same time
twice is all day. While they last no banner is shown on this screen, whether Home Assistant sent it to every screen
(MQTT `"to": {"screens": "all"}`, D135, [deploy.md](deploy.md#alerts-from-home-assistant-by-mqtt-189-d130-d141)) or names
this one, by MQTT or by `POST /api/events`. Text alerts still go, but a normal one is only a chip on this screen
(no takeover, nothing lit; it stays a chip until it goes, D141); urgent ones break through and info ones are chips anyway. A banner
that comes in the quiet hours isn't kept for later. The device page's **Quiet for alerts from** / **Until**, and a screen
setting (`PUT api/screens/<name>/settings` with `{"alert_quiet": {...}}`, or `null` to clear it). Saving it saves the
screen file, so the screen engine reloads that screen's pages; the voice engine reads the key again when the file
changes. Write the times quoted (`"20:00"`): unquoted, YAML reads 20:00 as a number (it is taken back as 20:00).

They go to the screen as screen keys 5 (density, 0 comfortable, 1 compact) and 6 (home layout, 0 classic, 1 split)
ahead of its first page after each `hello`, and again when a save changes them. A split home of more than 6 items
(up to 4 chips and 6 tiles) is sent as a `cardGrid`, not a `cardGrid2`, since the firmware takes only a `cardGrid` as
its home page.

A tile whose name is mute / mic mute, whose entity contains both `mic` and `mute`, or whose icon is
`mdi:microphone-off` or `mdi:microphone`, is a mute action. On the device it calls the voice engine's
`POST /screen-mute` for `paired_voice` (the same bit as protocol 1.1 `mute.set`).

## The photo screensaver

`screensaver: kind: photos` turns a screen's idle clock into family photos (decisions D71 to D77). The source and its albums are one
choice for the house, under Settings > Integrations > Immich (`photos.yaml` in the config directory; the key is `IMMICH_API_KEY`
in the secrets store with the server it is for, `IMMICH_KEY_URL`, written only by a signed-in person, D75). Per screen:

```yaml
screensaver:
  enabled: true
  kind: photos            # clock is the default
  photos:
    after: 120            # seconds idle before the photos (the clock until then)
    every: 60             # a new photo every minute (15 s at least)
    hours: {start: "07:00", end: "22:00"}   # the screen's time zone; may cross midnight; the clock outside them
    overlay: [time, date, weather, photo_date, place]
    transition: dip       # dip (the backlight dims and comes back), fade (cross-fade), cut
    weather: ""           # a weather.* entity; empty: the first one Home Assistant has
```

How it runs: the screen sleeps to the clock as before (`sleep_timeout`); `after` seconds from the last touch the
engine picks a photo, makes its frame and shows the photo page (protocol 2 type 8, `cardPhoto`), then one frame a
minute. Frames are made on the server for the board: filled and cropped around the centre (a portrait whole, on a
blurred, darkened copy of itself, or beside a second portrait, each cropped to half the screen, D76), a soft dark band baked into the bottom 120 px, a baseline JPEG searched from
quality 80 down (and smoothed a little for a very busy picture) to the board's budget: 48 KB on the 800x480 boards,
56 KB on the 7B and the Raspberry Pi screen (it was 20 and 30 KB, which left every photo blurry, 2026-12-20). The next frame is sent only after the screen acks the last one (`frameAck`, once it is on the
panel), and the photo's date (the day it was taken, "Dec 12 2026", from its EXIF date; none without one) and place follow the ack, so the text changes with the picture. Photos are drawn from
Immich at random without repeats (50 at a time, "any of" the chosen albums, one query per album weighted by its
size), up to 3 in 4 of each batch from around today's date in earlier years (`season_days` in `photos.yaml`, by
the date taken, D77); two portraits share a landscape screen, and the overlay then shows both dates; videos, archived, locked and trashed photos are never asked for. Only previews are fetched, never originals.

- A tap anywhere (`bExit`) goes to the wake page and stops the photos; the next idle starts them again.
- A swipe across the photo (homespeak-hardware b989e83 and later: `buttonPress2 screensaver,swipe,next|prev`, on
  protocol 2 a tap message) shows the next photo (right to left) or the one before (left to right) at once and stays on
  the photos; that photo then gets its full `every`. Back goes through the last 20 shown since the page opened
  (memory only); forward goes back up them before a new photo. A tap still leaves, on lift.
- A voice reply covers the photo; the screen holds the next swap until it is gone. The doorbell and a pop-up
  picture cover it as they cover the clock; the photos come back after a pop-up picture.
- Outside `hours` it is the clock. With no photos to be had (no album chosen, no key, albums with no photos, a
  source that is down, or firmware without the photo page: its hello caps lack `photo`), the screen stays on its
  pages, as with the screensaver off, not a bare clock (D78); after finding no photo it tries again at an idle 10
  minutes later. `GET api/screens` (the engine's status) says why in `photos.note`.
- A screen that drops its link while on the photos (a reboot, Wi-Fi) keeps the photo page meanwhile, and its hello
  puts the photos back at once: the last photo again if it came over Wi-Fi, else a new one (a card photo can't be
  opened before the screen has its card key, which comes after the page). It does not go to its pages and wait the
  idle time again. A screen that links onto the clock (the screens process restarted, so it doesn't know the screen
  was on the photos, or the screen was idle on the clock) gets a photo straight away too, inside the hours. The first
  photo after a hello waits up to 8 s for the screen to say what its card holds, so it comes from the card rather
  than over Wi-Fi; firmware without the card cache (hello caps without `cache`) doesn't wait.
- A dark room still turns the backlight off (the firmware's rule). The engine does not know the room is dark: it
  keeps one frame of up to 48 KB a minute going (under 1 KB/s), and the screen decodes it behind the black.
- The frames are cached in `data/photos-cache/` (0700, never under a web route): named by a hash of source, photo
  id and board, at most 200 MB and 7 days, oldest first, emptied when the album choice changes.
  `homespeak photos clear-cache` empties it by hand; `homespeak photos status` counts it.
- Logs say counts, bytes and timings, never a place, a name, an album or the server's address.
- Privacy: photos are the household's. They never go in a repo, a log line (logs say how many and how big, never
  a name, place, date or album), or a URL outside the LAN. Only previews are read, with a read-only key; frames are
  cached in the data volume (`photos-cache/`, mode 0700, 200 MB and 7 days at most, `homespeak photos clear-cache`)
  and the cache is cleared when the album choice changes.

### Screens with an SD card

A screen whose firmware says `cache` in its hello caps (the spare 4.3", homespeak-hardware
`docs/plans/2026-12-18-sd-cache.md`) keeps its photos on its own SD card, so a photo no longer travels over Wi-Fi at
the moment it is due (Ryan's answers, 2026-12-18):

- **The set.** About 300 frames per screen (`photos/sets.py`), made by the same picking as the live photos but
  for quality, not the Wi-Fi: the panel's size at JPEG quality 88 (lower only past `CARD_MAX_BYTES`, 200 KB; the
  firmware takes a card item of up to 256 KB), typically 60 to 190 KB against 48 KB live (2026-12-20). Each is sealed with AES-256-GCM under the screen's own key (`photos/seal.py`). The key is made here, kept in
  `data/photos-cache/card/<screen>/key` (0600 in a 0700 folder), sent to the screen on every link up (`cacheKey`)
  and held only in the screen's RAM: a card pulled out of the screen shows nothing. The set's index keeps item ids,
  sizes and the source's photo ids only; dates and places stay in memory and are asked of the source again after a
  restart (`describe`). A new album choice empties every set, and the screens then delete what they held. Each
  night, the 30 photos shown longest ago leave the set and 30 new ones come in.
- **Filling the card** (`screens/cache_sync.py`): a plan (`cachePlan`), the screen's answer with what it lacks
  (`cacheState`), then 4 KB chunks (`cachePut`), one in flight, the next only after the screen's `cacheAck`. Back to
  back from 22:00 to 07:00 in the screen's time zone, one every 2 s otherwise. Never during a voice turn or the
  doorbell: the screen holds its ack back while either has it, and the engine sends nothing while it streams the
  doorbell or a pop-up picture, or while a live photo frame is in flight. No ack for 120 s pauses the sync for
  5 minutes.
- **Showing one**: `frameFromCache` with the item's id, then the caption as before. A screen that turns out not to
  hold it says `cacheMiss`, and that photo's turn goes to a live frame, as on a screen without a card.
- **No card** (none, unreadable, no FAT filesystem, or failed): the screen says so in `cacheState`, gets no plan, and
  its photos come live. `GET api/screens` shows `card` (status, free MB, set size, held, lacking).

## What the engine does, and what it does not

MQTT starts only when `MQTT_HOST` is set, as `home-mqtt-homespeak` (`MQTT_USERNAME`, `MQTT_PASSWORD`,
`MQTT_PORT` default 1883), and a switch is on (D124): `SCREENS_MQTT=on` drives protocol 1.0 screens, `HA_MQTT=on`
publishes Homespeak's devices to Home Assistant by MQTT discovery (`screens/ha_mqtt.py`,
[deploy.md](deploy.md#devices-in-home-assistant-mqtt-discovery)). Both share one client; the 1.0 driver gets it only
with `SCREENS_MQTT`. Home Assistant starts only with `HA_URL` and `HA_SCREENS_TOKEN`; it never falls
back to `HA_TOKEN`. For the voice_dev test `HA_SCREENS_TOKEN` holds the voice user's token (D33, the owner's choice);
screens get their own user `homespeak-screens` before they write Home Assistant entities. MQTT is not set in
this deploy (voice_dev is on protocol 2).

Commands are the 1.0 tilde messages on `cmnd/<topic>/CustomSend`: `dimmode`, `timeout`, `time`, `date`,
`pageType`, `entityUpd`, and for a data page `sectionUpd` / `trendUpd`. A repeated identical frame is not
sent again. Taps call Home Assistant: lights and switches toggle, covers move, a climate mode or setpoint
changes. A long press asks for `entityUpdateDetail` (a light's or shutter's popup), which is sent again
whenever that entity changes until the screen shows a page, so a light turned on from its popup gains its
brightness slider.

Limits, on purpose:

- Any `mdi:` name in the firmware's full icon font (7,447, `screens/mdi_codepoints.txt`, taken from
  homespeak-hardware `assets/mdi.ttf`) is sent as its private-use glyph; an unknown name is omitted so it is not
  drawn as raw text. A 4 MB board (the CrowPanel) has a subset font and draws nothing for an icon outside it.
- A hidden page (opened from another page's `navigate.<id>` tile) gets a left button back up to the home page,
  with `up_icon` (the add-on's `navItem1` icon, imported) or an up arrow. Its right button is empty, except on a
  thermostat page with `nav: {entity: navigate.<id>, icon: mdi:..., name: ...}` (the add-on's `navItem2`, imported
  when it opens a page): a button to that page, drawn as its icon (a right arrow when unset; `name` is for the
  designer, the firmware draws nav buttons as icons). A page you swipe to keeps its prev/next arrows, and a `nav`
  to a page that is not on the screen draws nothing (D117). Hidden pages can also be a loop, `page_groups: [[climate,
  floors], ...]` (only hidden, non-doorbell pages, each in one group, two or more): on each, the right button is an
  arrow to the next page of the group (the last back to the first), the left button stays the way home, and a swipe
  either way moves through the group, never home. That takes firmware whose swipes say so (homespeak-hardware
  e98b4f9: a swipe is that side's nav `button` tap with value `swipe_next` or `swipe_prev`); older firmware sends a
  plain tap, so there a right swipe still presses Home. A grouped page has no `nav` of its own (a save refuses
  one); the importer makes a group of hidden cards whose `navItem2` buttons go round in a circle (D118). A hidden dashboard
  (`data`) page also gets no page dots; homespeak-hardware draws its button as a back tile in the header (it
  draws none on the carousel's dashboard pages, which are swiped).
- A binary sensor reads as Home Assistant shows it: Open/Closed, Detected/Clear, Wet/Dry and so on by its device
  class, with that class's icon unless the item names one.
- `date_format` and `time_format` take strftime (`%a %-d %b`) or the add-on's date patterns (`EEEE, MMM dd`).
- A brightness schedule entry of `sunrise` or `sunset` is skipped.
- Data pages (the lab wall's three pages, from the add-on's `cardData`): any text field can be a Home Assistant-style
  template, rendered in a sandboxed Jinja environment from the states the engine keeps (`screens/templates.py`, D68):
  `states('x')`, `states.<domain>` (the engine then keeps every entity of that domain), `is_state`, `state_attr`,
  `now()`, `as_datetime`, the `search`/`match` tests and Jinja's filters. A template that fails shows nothing and is
  logged once; a save refuses one that doesn't compile. Stat tiles and trends send their `icon`; `precision` sets a
  value's decimals; `unit: ''` hides the entity's unit; a text state shows as it is. A status row's `state:` template
  gives `up`/`warn`/`down`/`unknown` (`warning:` marks an up row as degraded); without `detail:` it shows how long it
  has held (`up 3 d`, `for 3 d`, from Home Assistant's `last_changed`); rows show in the order they are saved,
  as the designer lists them (an old `sort:` is ignored and dropped on the next save); without `summary:` it says
  `10 of 11 up`. An alert rule is on when its `when:` template is true, else when its entity is in `state` (default `on`); rules show worst first, with `sub` defaulting to how long; footer
  lines are notes. The header badge counts the rules that are on across the screen's data pages. A trend section's
  summary is its window (`-24h`) and its two stats `stat1`/`stat2` (default `peak` and `avg`) of the series.
- Sparklines (`trend:` on a stat tile) and trend sections come from Home Assistant's recorder: 5-minute statistics
  (`recorder/statistics_during_period`, for sensors with a `state_class`), else the state history
  (`history/history_during_period`), bucketed time-weighted into `points` (48) over the `window` (`24h`; `90m`,
  `7d`). They are fetched when a page first needs them and again every 5 minutes (a failed fetch after a minute),
  and the page is redrawn when they arrive; until then a tile's line is its current value held flat.
- A `crowpanel-7` screen (4 MB flash, a subset icon font) may only name icons in that font: a save refuses another
  one (`screens/mdi_subset_crowpanel.txt`, vendored from homespeak-hardware `assets/mdi_subset.txt`).
- Sensor numbers are shown as Home Assistant shows them: to the sensor's display precision (its own setting in
  Home Assistant, or the integration's suggestion), so `65.138 °F` is `65 °F`. The screen process reads the
  precisions with `config/entity_registry/list_for_display` when it connects, and again after a registry change;
  a sensor without one shows as Home Assistant's frontend does: at most three decimals, no trailing zeros
  (`497.00 ppm` is `497 ppm`). This covers entities pages, grid values and data-page stats,
  gauges and trends (an item's `precision` wins); `{{ states('...') }}` in a template stays the raw state.
- Doorbell camera frames are fetched from Home Assistant's camera proxy (`/api/camera_proxy/<entity>`),
  scaled to baseline JPEG ≤ 60 KB when needed, and published to `cmnd/<topic>/Image` as `<seq>\n<JPEG>`,
  waiting for `event,frameAck,<seq>` (or a 1 s timeout) between frames. On protocol 2 the frames share the
  voice link, so the next one goes only after the screen's `frameAck` (5 s timeout for a lost ack,
  `P2_FRAME_ACK_TIMEOUT_S`), and each is re-encoded to about 20 KB at the panel's size (`P2_MAX_FRAME_BYTES`; the
  smallest quality within 60 KB when 20 KB can't be reached). On voice_dev's weak Wi-Fi a 40 KB frame took about
  20 s, and what followed it on the link (the screen's pongs, voice) waited behind it.
- Idle: the screen counts `sleep_timeout` seconds (sent as `timeout`) from the last touch or page change, not
  from state updates, and then says so once (1.0 `sleepReached`, protocol 2 `sleep`). With the screensaver on the
  engine shows it; with it off the screen goes home, to `default_page` (or the first carousel page), as the
  add-on did with `defaultCard`. Already home, on the screensaver or on the doorbell (it has its own `timeout`),
  nothing is sent. Until 2026-12-16 a screen with the screensaver off stayed on its page (voice_dev stayed on
  Climate overnight).
- Pop-up pictures (route maps, nightstand-voice #30): `POST /picture?name=&caption=&timeout=` on the control API
  with a baseline JPEG (the voice engine sends an agent's route map to its `map_screen`). The screen shows the
  doorbell layout with the picture as its one frame, so the firmware needs nothing new: a tap or the layout's own
  timeout closes it (bExit) and the page it covered comes back; if the screen never says so, the engine goes back
  10 s after the timeout. Not over a ringing doorbell, and not to a screen that is offline. The sleep timeout leaves
  it up. The page id is `__picture`; it is not in the screen's file.
- `rotation` is no longer kept: an old file's `rotation:` is ignored and dropped on the next save (nothing ever
  sent it, and the firmware has no rotation).
- Protocol 2: the same frames, translated (`screens/p2.py`), on the screen's voice link through the voice
  process, and nothing on MQTT for that screen while it is on 2. A screen set to 2 whose firmware has not said
  hello on its link is driven by 1.0, and the status note says so. See
  [screen-protocol-2.md](screen-protocol-2.md#as-built-server).

The clean-room MIT Screen Designer has its own page, `#devices/<id>/screen` (**Edit pages** under a device's
Screen section, which shows small pictures of the pages). It edits the same `screens/<name>.yaml` file the API writes,
through the device's draft: the device page and the designer share one Save button (in the page header, with an "Unsaved changes" note once something changes) and one unsaved draft, so moving
between them keeps changes until Save or Discard. See [config.md](config.md#api-for-agents-and-scripts) for the routes.

- **Pages**, grouped by how the screen reaches them: When idle (the clock), Swipe order (drag to reorder; ★ is
  `default_page`), Opened from a button (`hidden: true`, naming the pages whose buttons open it) and Pop-ups (doorbell).
  Each shows a picture drawn by the WASM firmware build. **Add a page** lists the five types: Buttons (`grid`), List
  (`entities`), Thermostat (`thermo`), Dashboard (`data`) and Doorbell camera (`doorbell`). A new page's id is made
  from its title and never changes (buttons open it by id); it shows read-only under Advanced.
- **A page**: title, type (with Change type), **How you get here** (Swipe, or From a button only, which is
  `hidden`; the back-arrow icon `up_icon` is under Advanced), its buttons, Duplicate page and Delete page.
- **Buttons** (grid and entities pages): a list of what each does ("Turns Left Lamp on and off", "Opens the Climate
  page", "Mutes this device's microphone"); one opens at a time with **When tapped** (turn something on and off,
  open a page: `navigate.<id>`, or mute: `action: mute` with `entity: input_button.mic_mute`), what it controls,
  label and icon. "Leave a gap" is a `delete` tile. A click on a button in the preview opens it (the WASM screen
  reports the tap).
- **Clock**: 12- or 24-hour (`%-I:%M %p` / `%H:%M`) and a date style, or a custom strftime/LDML format.
- **Preview**: Background (Dark / Black) and **Show on the screen now** (or **Ring it on the screen** on a doorbell
  page), which needs a saved, connected screen that Homespeak runs. The messages sent are under For troubleshooting.

A page's type can be changed after it is made: **Change type** on the page shows the page-type thumbnails. The page
keeps its id (so `navigate.<id>` links and buttons to it still work), its title, the hidden flag and back icon, and
every entity the new type can show (grid and entities lists swap tiles as they are; sensors go to a data page's stats
section and other entities to its status section; a thermostat takes the first climate entity; a doorbell its camera
and doorbell sensor). Anything the new type cannot keep is listed and dropped only after a confirmation; empty
required fields get a placeholder. A doorbell page is never hidden nor the default, so those move or go too. The
preview follows straight away; nothing is saved until Save, and the history can restore the old version. A save, a
validate and a draft preview (`validate(..., strict=True)`) refuse a page that still carries another type's fields
(items on a thermostat, sections on a grid); a file already on disk still loads with them dropped (D60).
