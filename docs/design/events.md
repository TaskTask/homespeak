# Design: events coming in

A plan (2026-12-17). The first kind, **`alert`**, is built (#92, below); the rules, quiet hours and the other kinds
are not yet. Part of the [roadmap](../roadmap.md).

## Alerts (built)

Text alerts on the screens, as the [screen built-ins](../ux/2026-12-20-screen-builtins.md#3-text-alerts) decided:

- `POST /api/events` on core (a token of scope `events`, or a signed-in person) with `kind: alert`, `severity`,
  `title`, `text`, `icon`, `category`, `source_label`, `expires_at` (ISO 8601 with its offset, or epoch s) or
  `expires_s` (default 4 hours, at most 7 days), `ack` (`required` by default for urgent), `to: {screens: "all" |
  [device IDs or areas]}`, `dedupe`, and `show`/`show_s`. `show: banner` (#185, protocol 1.12) is a banner: a strip
  over whatever page is up for `show_s` seconds (5 to 60, default 15), dismissed by a tap, with no Got it and nothing
  left after. It is info unless `severity: normal` is given (never urgent), expires after `show_s` (so no
  `expires_at` or `expires_s`), and "got it" said to a voice device never takes it; a screen whose firmware doesn't
  know banners shows the info chip until it goes. It answers `202 {"id", "delivered", "queued", "failed"}`: the linked
  screens that took it, the known screens offline now (they get it when they link, while it is up), and linked ones
  that didn't take it within 2 s (they get it when they relink). A bad payload is a 422 that says what is wrong.
- `POST /api/events/<id>/ack` is Got it from a screen Homespeak doesn't draw (the NSPanels once they move over to Homespeak, #97).
- `DELETE /api/events/<id>` or `DELETE /api/events?dedupe=<key>` takes it down; `GET /api/events?active=1` lists
  what is up, `GET /api/events` the last 7 days (who acknowledged each, and why it went).
- The voice engine keeps them (`homespeak/events/`, `data/events.jsonl`; one that is up stays up through a
  restart), sends `notice` / `notice.close` to the screens ([protocol 1.5](../protocol.md#alerts)) and takes them
  down on Got it from any screen (`notice.ack`), "got it" / "OK" / "dismiss the alert" said to a voice device whose
  screen shows it, expiry, `DELETE`, or a newer one with the same `dedupe`.
- The source line is Homespeak's: the payload's `source_label`, then "via" and the token's name. Title and text
  are shown as they are and never reach a model.
- The doorbell at night (#93, D105): a screen of a `quiet: always` device stays dark and gets an info alert as the
  morning's chip (`dedupe` `doorbell-night:<screen>`), posted by the screen engine; other screens show the doorbell.
  The device setting is devices.yaml's, the night voice.yaml's `night:`, ahead of the rules below.
- Not yet: the rules below (every alert goes where its `to` says), quiet hours for alerts (the night rules), sounds,
  1.0 screens (the picture pop-up path), voice devices without a screen, the doorbell as an event of its own.

Home Assistant sends its alerts on MQTT topic `homespeak/alert` with `mqtt.publish`, on Homespeak's own login and with
no token ([deploy.md](../deploy.md#alerts-from-home-assistant-by-mqtt-189-d130-d141), #189, D130, D141); it goes
through the same `parse_event`. With no `show` a message is a banner; `"show": "card"` is a text alert with every
field above (urgent, expiry, `ack`), and `"to": "all"` for one is every screen, as on the API.
`homespeak/alert/clear` takes one down by its `dedupe` key. For a banner, `"to": {"screens": "all"}` (or
`MQTT_ALERT_TO=all`) is every screen that can show it now (D135): enabled, out of its alert quiet hours (`alert_quiet` in its screen file, D136), not a `quiet: always` screen at night, linked now
and on firmware that draws banners (homespeak-hardware release build 38 on, or a hello that says 1.12 or
`caps.banner`). The screens process picks the first three and posts the names with `reach: banner_now`; the voice
engine keeps the linked banner screens out of their quiet hours and sets `to` to exactly those, so an offline one
doesn't get it on its next link, and answers with what it skipped (`quiet hours`, `offline`, `no banner`). A screen's
alert quiet hours hold for every banner, a named one too and one from the API: the hub leaves the screen out when it
delivers a banner and when the screen links (`Hub.shows`). Core's `/api/events` never passes `reach`, and its
`"all"` stays as before (every screen, queued for offline ones). Dark and asleep screens: the server can't see a dark
room, so it doesn't skip them; the firmware doesn't draw a banner in a dark room and never wakes the backlight for
one (a sleeping screen at its dim level shows the strip without brightening), so a banner never lights a dark room,
after a reboot too.

In a screen's alert quiet hours (`alert_quiet`, D136) a normal text alert is only a chip there: its `notice` says
`severity: info`, so it doesn't take over the screen or light the room, and it stays a chip until it goes; urgent ones
break through (D105) and info ones are chips anyway (D141).

From Home Assistant, a weather warning (no rest_command and no API token: the broker's ACL lets only Homespeak's and
Home Assistant's logins write `homespeak/#`):

```yaml
action: mqtt.publish
data:
  topic: homespeak/alert
  qos: 1
  retain: false
  payload: >-
    {{ {"show": "card", "severity": severity, "title": title, "text": text, "category": "weather",
        "source_label": "National Weather Service", "expires_at": expires, "dedupe": key,
        "to": {"screens": "all"}} | to_json }}
```

and `{{ {"dedupe": key} | to_json }}` on `homespeak/alert/clear` when it is over. A banner, such as the office frame's
BirdNET line, leaves out `show` and gives `"show_s": 15, "to": {"screens": ["pi-60fbc6"]}`. Other callers (a script,
another service) can still `POST /api/events` with a token of scope `events`.

## Goals

- **One interface for "X happened, tell someone"**: the doorbell, a weather warning, a camera alert, a calendar
  reminder, an HA automation's notice. A source says what happened; rules decide where it goes.
- **Rules, not code, decide**: which screens and voice devices, a sound or not, spoken or only shown, the phone or
  not, and what quiet hours do.
- **Quiet hours** that work the same for every kind of event, with urgent ones able to break through.
- No model in the path: delivery is deterministic, and event text is never handed to a model with tools.

## Non-goals

- Two-way talk or live audio from the doorbell (later, with the doorbell work).
- A general automation engine. Home Assistant does automations; it sends Homespeak an event to deliver.
- Push notifications to phones by a new path: the phone is the existing send-to target (HA companion app).

## The event

```yaml
id: 3f2c...                  # set by Homespeak
kind: doorbell               # doorbell | camera | weather_warning | calendar_reminder | notice | alert
source: frigate              # home_assistant | frigate | nws | calendar | api
title: Someone at the front door
text: ""                     # optional; untrusted (from outside)
icon: mdi:doorbell
severity: normal             # info | normal | urgent
area: entry                  # optional: where it happened (an HA area)
access: null                 # optional: {level, owner} of the calendar a reminder came from (permissions.md, D45)
content: { type: photo, ... }  # optional: a typed thing to show (content-types.md), e.g. the camera's snapshot
dedupe: front-door-ring      # optional: the same key within `cooldown` is one event
expires_s: 120
```

## Where events come from

| Source | How | When |
|---|---|---|
| HA automations | `mqtt.publish` on `homespeak/alert` (D130, D141; no token), or `POST /api/events` on core (8780) with an API token of scope `events` (D54); later a `notify.homespeak_*` entity from the Homespeak HA integration ([screen-protocol-2-only.md](../screen-protocol-2-only.md) step 5) | First |
| Doorbell | Today the screen engine's doorbell page (HA binary sensor + camera proxy). It becomes an event `doorbell` with a `photo`, so voice devices chime too | With the doorbell work |
| Cameras | `cameras/` providers: Frigate (its MQTT or API events), UniFi Protect | With the doorbell work |
| Weather warnings | `weather/` alerts: NWS first | With Events |
| Calendar reminders | The calendar reader, for events with an alarm (or N minutes before, configurable); each carries its calendar's level and owner | With per-person calendars |

## Where they land

| Place | What it does | Needs |
|---|---|---|
| Screens (display devices) | A pop-up: icon, title, text, optional picture; tap to dismiss; the page it covered comes back (as route maps do today) | A protocol message `notice` (below); 1.0 screens get the picture pop-up path that maps use |
| Voice devices | A sound (`chime`, `ring`, `alert`), optionally the title spoken in the device's agent voice | A device message `notice` (below) |
| Phones | Through the phone send-to target ([roadmap](../roadmap.md#send-to)) | People (whose phone) |
| The web page | A list of recent events | Core |

Protocol additions (1.5 now, [screen built-ins](../ux/2026-12-20-screen-builtins.md#3-text-alerts) has the fields as decided; both links; a device that doesn't know them ignores them, [protocol.md](../protocol.md#versions)):
`notice{id, kind, severity, title, text, icon, category, source, expires_at, ack, picture?, sound?}` and `notice.close{id}`; screen →
server `notice.ack{id}`. A voice device without a display plays `sound` and, when the rule says `speak`, the server
streams the spoken title as a normal reply would.

## Rules

`config/events.yaml`, written by core like every config file:

```yaml
quiet_hours: { start: "21:00", end: "07:00" }   # default: voice.yaml night:
defaults: { show: true, sound: chime, speak: false, phone: false, quiet: silent }
rules:
  - match: { kind: doorbell }
    to: { screens: all, voice: all }
    sound: ring
    quiet: silent                                # at night: shown, no sound
  - match: { kind: weather_warning, severity: urgent }
    to: { screens: all, voice: all }
    sound: alert
    speak: true
    quiet: deliver                               # urgent breaks quiet hours
  - match: { kind: camera, area: driveway }
    to: { screens: [kitchen] }
    sound: none
    cooldown_s: 300
  - match: { kind: calendar_reminder }
    to: { owner: true }                          # an owned calendar: the owner's phone only (D52); else the rule's targets
    phone: true
```

- **`match`**: any of `kind`, `source`, `severity`, `area`.
- **`to`**: `screens` / `voice` (`all`, a list of devices, or `areas: [...]`), `people` (their phone and devices
  they own), `owner: true` (the owner of the event's calendar: their phone, D52). First matching rule wins; no match means the defaults to every
  screen.
- **`quiet`** (during quiet hours): `drop`, `silent` (shown, no sound or speech; the default), `deliver` (as by
  day). A device can be set to never break quiet (`quiet: always` in devices.yaml, a nightstand).
- **Calendar reminders** follow their calendar's level ([permissions](permissions.md#the-indirect-paths), D48)
  whatever the rule says: `owner` ones go **only to the owner's phone** (D52), never shown on a screen (not even a
  device the owner owns in a shared room) and never spoken; with no phone for the owner they are not delivered,
  and they are kept out of the household "what did I miss?". `known` ones without details on shared devices.
- **Capability groups**: a device with `send` off still gets events; events are not a permission.

## Delivery and history

- The voice engine delivers (it owns the device and screen links); core forwards `/api/events` over the control
  API; 1.0 screens go through the screen engine as pop-up pictures do today.
- Kept in `data/events.jsonl` for 7 days (no pictures, only their type); "what did I miss?" reads the last few
  household ones, as untrusted text (like calendar events, `UNTRUSTED_TOOLS`).
- Dedupe by `dedupe` within `cooldown_s`; a newer event of the same key replaces the pop-up.

## How it plugs into the code

| Piece | Today | With events |
|---|---|---|
| Doorbell | `screens/` doorbell page, `popup: quietHours`, `quiet_start/quiet_end` per screen | An event `doorbell`; the screen file's quiet hours become a rule (migrated); the page stays the renderer |
| Route-map pop-up | `POST /picture` on the screen engine | The same path renders `notice` with a picture on 1.0 screens |
| Night | `night:` in voice.yaml | The default `quiet_hours` |
| Reminders | User reminders per device (`reminders/`) | Unchanged: they are the user's own and ring on their device; calendar reminders are new |
| New | | `homespeak/events/` (model, rules, store), `api/events`, the `notice` messages, the web page's list |

## Migration

- Screens' `popup: quietHours` and `quiet_start` / `quiet_end` become one doorbell rule per screen (written by
  `homespeak migrate events` and on first save); the doorbell behaves as today.
- No `events.yaml`: the doorbell works as today; nothing else is delivered.

## Open questions

1. **Spoken announcements**: (a) sounds only, never speech; (b) speech only when a rule says `speak: true`.
   *Recommend (b)*, off by default.
2. **Quiet hours scope**: (a) one for the house; (b) per device (a nightstand vs the kitchen). *Recommend (a)* with
   the per-device `quiet: always` override above.

Decided: HA sends events now by MQTT on `homespeak/alert` (D141; first with a `rest_command` to `/api/events`, D54),
the integration's `notify` entities later; calendar reminders follow their calendar's level (D48), and an `owner` one goes to the owner's phone only
(D52).
