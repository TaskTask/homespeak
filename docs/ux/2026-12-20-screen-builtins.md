# Built-in screens: timers, alarms, the doorbell and text alerts

A design, 2026-12-20; **decided** the same day (Ryan accepted every recommendation, and changed decision 11: a
ringing timer shows 0:00, no count-up; and decision 7, corrected on 2026-12-21: a ring shows and sounds only on its own
device, and an explicit "stop the timer" said to any other device stops it; a bare "stop" never reaches another device). Being built from the issues below. It covers the screens Homespeak draws itself, as opposed to
the pages people make in the Screen Designer: how timers and alarms look, what takes over the screen and what
gives it back, what happens at night, and how other screens and devices with no screen do the same jobs. The
[decisions](#decisions) are at the end. The build pieces are
[issues](#build-pieces-issues).

**Mockups** are real renders. The firmware's own UI code (TaskTask/homespeak-hardware `fbf707f`, its `src/ui`
and theme, LVGL 9.6) is built for the desktop by its `native-render` tool, and the new views are drawn with the
firmware's helpers and theme tokens (sizes through `S()`, colours from `theme.h`) at 800x480 (the 4.3" Sunton; the
CrowPanel 7.0 is the same size) and 1024x600 (the Waveshare 7B). The recipe and the doorbell underneath are the
firmware's real pages. How to draw them again: [mockup/README.md](2026-12-20-screen-builtins/mockup/README.md).

| | 4.3" (800x480) | 7" (1024x600) |
|---|---|---|
| One timer | ![](2026-12-20-screen-builtins/800x480/01-timer-one.png) | ![](2026-12-20-screen-builtins/1024x600/01-timer-one.png) |
| Three timers | ![](2026-12-20-screen-builtins/800x480/02-timers-three.png) | ![](2026-12-20-screen-builtins/1024x600/02-timers-three.png) |
| Four timers | ![](2026-12-20-screen-builtins/800x480/02b-timers-four.png) | ![](2026-12-20-screen-builtins/1024x600/02b-timers-four.png) |
| A recipe with the timers as chips | ![](2026-12-20-screen-builtins/800x480/03-recipe-with-timer-chips.png) | ![](2026-12-20-screen-builtins/1024x600/03-recipe-with-timer-chips.png) |
| An alarm ringing at night | ![](2026-12-20-screen-builtins/800x480/04-alarm-ringing-night.png) | ![](2026-12-20-screen-builtins/1024x600/04-alarm-ringing-night.png) |
| A timer ringing | ![](2026-12-20-screen-builtins/800x480/04b-timer-ringing.png) | ![](2026-12-20-screen-builtins/1024x600/04b-timer-ringing.png) |
| The doorbell takes over (a timer runs, another rings) | ![](2026-12-20-screen-builtins/800x480/05-doorbell-takeover.png) | ![](2026-12-20-screen-builtins/1024x600/05-doorbell-takeover.png) |
| An urgent weather alert | ![](2026-12-20-screen-builtins/800x480/06-alert-urgent.png) | ![](2026-12-20-screen-builtins/1024x600/06-alert-urgent.png) |

## What exists today

- **Timers and alarms** are the voice server's (`voice/timers/`, SQLite, [protocol.md](../protocol.md#timers-ring-on-the-device)).
  The device rings from `ends_at`, even offline. A ring stops by voice (an alert turn: "stop", "OK", "thanks"),
  "snooze" (alarms come back in 9 minutes), the talk button, or the screen (`timer.cancel{id}`, `timer.stop`).
  Timers ring for 5 minutes and alarms for 10, then go.
- **The screen** gets `timers` and draws each one as a small chip in its header band (time only, no name;
  `ui/voice_overlay.cpp`). **A tap on a chip cancels that timer.** There is no full-screen timer, and no ringing
  view: a ringing timer is only a sound and the alert turn's words.
- **The voice overlay** and **held replies** (a recipe, long instructions) cover the page from the top layer and
  give it back when closed. "Close" or "done" closes a held reply while the screen says `reading{on}`.
- **The doorbell** is a page type (`cardDoorbell`) that the engine puts up on a ring, with quiet hours per screen
  and its own timeout; **route maps** reuse it as a pop-up picture. **Notifications** (`popupNotify`) are a title,
  text and a Dismiss button.
- **The photo screensaver** replaces the idle clock; a voice reply covers it and holds the next swap.
- **A dark room** turns the backlight off; a voice wake lights it to the floor level (`Brightness`, `awake`).
- **Events** ([design/events.md](../design/events.md), planned): one `POST /api/events` for "X happened, tell
  someone", with rules and quiet hours, and a `notice` protocol message. Text alerts below are that design's first
  use on screens.

## The model: layers over the page

The pages people design are the **base**. Everything built in is a **layer** over them, and a layer never changes
the base: when it goes, the page comes back exactly as it was (the same page, scroll position and held recipe).
That is already how the voice overlay and route maps work; this extends it to everything built in.

| Layer (bottom to top) | What | Comes up | Goes |
|---|---|---|---|
| 0. Pages | The designed pages, home, and idle: the clock or the photo screensaver | Swipes and taps | |
| 1. Ambient | **The timer view as the idle screen**: while any timer runs, idle shows the timers instead of the clock or photos | The idle timeout, as the screensaver does now | The last timer ends; a touch goes to the page as the screensaver does |
| 2. Content | The voice overlay, held replies (recipes), pop-up pictures (route maps), **the timer view when asked for or just set** | Something the person did or asked | Close, a timeout, or a new turn |
| 3. Takeovers | **Ringing** alarms and timers, **the doorbell**, **alerts** that take over | Something happening | Dismissed, stopped or timed out; then the layer under it is back |
| 4. System | Pairing, offline, firmware update | The firmware | |

The **header band** (the top 32 EU px, already kept clear by the voice overlay) is on every layer below 3 and
holds **chips**: one per running timer (name and time left), one per alert that collapsed, mute and voice offline.
Chips stay in the order they came, never re-sorted by time left, severity or ringing (the rule that screen lists keep
their order). **A tap on a chip brings that thing back full screen**; it never cancels anything (today's firmware
cancels; [decision 2](#decisions)). Where chips don't fit, the last chip is "+2".

### Several at once: priorities

Only one takeover shows. A higher one covers a lower one; the lower one waits underneath, still live (a ringing
timer keeps ringing), and comes back when the higher one goes, unless it ended meanwhile.

| | Takeover | Why there |
|---|---|---|
| 1 | Urgent alert (tornado, smoke, CO, a high wind warning) | Safety; breaks quiet hours; needs "Got it" |
| 2 | Doorbell | Someone is waiting; it lasts 30 seconds |
| 3 | Alarm ringing | Keeps ringing until stopped; the person is waking up |
| 4 | Timer ringing | Keeps ringing; the ring chip shows on the doorbell |
| 5 | Normal alert | Can wait a few seconds |
| | (the voice overlay) | A turn the person started covers 2 to 5 and gives them back when it ends; it never covers an urgent alert. A wake while something rings stops the ring, as now |

Several timers ringing at once are one ringing view ("Pasta and tea are done"), as the alert turn already says
them; Stop stops all of them, as voice "stop" does, and each has its own Stop when there are two or more.

### Timeouts

| What | Stays up |
|---|---|
| Timer view, asked for or just set, over a page or a recipe | 15 s from the last touch or word, then back to what was there (a new timer: 5 s, then into its chip) |
| Timer view, over idle (clock or photos) | Until the last timer ends (it is the idle screen) |
| Timer ringing / alarm ringing | A timer until stopped (or +1 min); an alarm until stopped or snoozed; at most 5 / 10 minutes (as now). Then a dim "Tea done 4:56" chip for 30 minutes, so a missed timer is seen |
| Doorbell | Its page's timeout (30 s by default), as now |
| Urgent alert | Until "Got it" or its expiry |
| Normal alert | 60 s, then into a chip until acknowledged or expired |
| Info alert | No takeover: a chip only (it pulses once as it arrives) |
| Voice overlay, held reply | As now (8 s linger; held up to 15 minutes) |

## 1. Timers and alarms

**One timer** ([mockup](2026-12-20-screen-builtins/800x480/01-timer-one.png)): its name, the time left in the hero
size inside a ring that empties, "of 10 min", and two buttons: **+1 min** and **Cancel**. Top left, the minimise
button (or a swipe down) puts it back into its chip. Top right, the clock.

**Several** ([three](2026-12-20-screen-builtins/800x480/02-timers-three.png),
[four](2026-12-20-screen-builtins/800x480/02b-timers-four.png)): one card each, side by side, in the order they were
set. Tea has the least time left and stays third. Each card has +1 and ×. Up to four on either size (the 7" draws
them bigger, not more of them); five or more become rows that scroll. A tap on a card opens it as the one-timer
view.

**Alarms** that are set but not ringing are not timers on this view: the next alarm shows as a small line on the
clock and the photo overlay ("⏰ 6:30 AM"), and in the timer view's list only when it is within 12 hours.

**Over other things** ([recipe](2026-12-20-screen-builtins/800x480/03-recipe-with-timer-chips.png)): you ask for
a banana bread recipe, then "set a pasta timer for 10 minutes". The timer view comes up for 5 seconds to confirm
it, then drops into its chip, and the recipe is back where you left it. Music playing, a page of lights, a route
map: all the same.

**"How much time is left?"** (and "how long on the pasta", "show me my timers", "check the timer"): the answer is
spoken as now (`list_timers`), and the paired screen brings the timer view up over whatever is there, focused on
the timer asked about. The spoken words aren't also printed: the view is the answer. It goes back after 15 s, at
"close", "hide the timer" or "done", or with the minimise button. Asked while idle, it just stays.

**Ringing** ([timer](2026-12-20-screen-builtins/800x480/04b-timer-ringing.png),
[alarm at night](2026-12-20-screen-builtins/800x480/04-alarm-ringing-night.png)): a takeover. A timer shows its
full ring, its name and the ended timer at **0:00** (no count-up; decision 11), with **Stop** (the accent) and
**+1 min**. An alarm shows the time it was set for, its name, which device rings it, and **Snooze 9 min** (the big
accent button: a half-asleep hand finds it) beside **Stop**. A tap anywhere else does nothing, so a ring is never
stopped by accident. Voice works as now ("stop", "snooze"), plus "add a minute".

**Dismissal**

| | Touch | Voice |
|---|---|---|
| Timer view | Minimise or a swipe down; × on a card cancels after a second tap ("Tap again to cancel") | "Close", "hide the timer", "done"; "cancel the pasta timer" |
| Ringing timer | Stop, +1 min | "Stop", "OK", "thanks" (as now); "add a minute" |
| Ringing alarm | Snooze, Stop | "Snooze", "stop" (as now) |

### Rings on their own device; stop from anywhere by voice

A timer or alarm belongs to the device it was set on, and **rings only there**: on that voice device and its
paired screen, which count as one device (voice-ryan and the spare screen, say). No other screen or voice device
shows it, sounds it, takes over or lights its LED ring for it (decision 7, as Ryan corrected it on 2026-12-21; the
first build, #106, showed every ring on every screen).

- The server sends each screen only its own device's rings (`rings{list}`; empty on a screen with no voice
  device), so the ringing takeover, 0:00 and Stop appear only there.
- **Stop from anywhere, by an explicit request**: "stop the timer", "stop the alarm" or "turn off the kitchen timer" (words that name the ring)
  said to any other voice device, while nothing rings on that one, stops the rings on the other devices, by the
  server without the model. **Several ringing elsewhere: it stops them all** (the simplest answer; asking which one
  would need a second turn for something that is ringing now).
- **A bare "stop" stays on its device** (Ryan, 2026-12-21, correcting #119): it does only what makes sense where it
  was said (that device's own ring, its sound, its reply) and never stops a ring on another device; nor do "OK",
  "thanks" or "done".
- The timers API (`POST /api/timers/stop`, #114) can still stop any ring by id.

### Home Assistant 2026.12's timer list

HA 2026.12 made each satellite's timers a timer list entity, so automations, a dashboard card and phone
notifications can use them ([the comparison](../2026-12-20-homespeak-vs-home-assistant.md), section 1). That
covers HA's own voice satellites. Homespeak's timers belong to Homespeak's devices (the nightstand, the
Satellite1, a Voice PE on our backend, PR #80), ring on the device without a server, and have alarms, which HA
doesn't. The overlap is "timers as part of the home". What we do:

1. **Publish, don't mirror.** Homespeak stays the only owner of its devices' timers and alarms, and publishes them
   to HA in the same shape as a timer list entity (with the planned integration's other entities), so "notify me
   when the pasta is done" and a dashboard card work. A device is on one backend, so nothing rings twice.
2. **Don't show HA's own satellites' timers on Homespeak screens yet.** A kitchen Voice PE still on HA's pipeline
   would appear only after there is a reason; it would be a read-only chip.
3. Recheck at each HA release (as the comparison says), in case HA adds alarms or rings offline.

## 2. Navigation: built-ins and designed pages

**What takes over and what goes back.** Designed pages never take over by themselves; only the built-ins in layer
3 do. Every built-in gives back what it covered. The doorbell becomes a built-in: today it is a page in the
screen's file (with `popup:` and quiet hours), and it stays the renderer, but whether it shows is decided as for
every other takeover. Its quiet hours move into the events rules, as [events.md](../design/events.md#migration)
already plans.

**The photo screensaver.** While a timer runs, the idle screen is the timer view, not the photos (that is what
"like Google Home" means: you glance over and see the pasta). The photos come back when the last timer ends.
Chips stay out of the photo frame; the overlay already holds the time, so a timer on photos would only be a chip.

**Dark rooms and nights.** The firmware turns the backlight off in a dark room, and a voice wake lights it to the
floor level (the `awake` override). Built-ins use the same override:

| At night, in a dark room | Lights the screen? | Sound |
|---|---|---|
| Alarm ringing on this screen's device | Yes, to the floor level, black background ([mockup](2026-12-20-screen-builtins/800x480/04-alarm-ringing-night.png)) | The device rings |
| Timer ringing on this screen's device | Yes, floor level | The device rings |
| A running timer | No; the view is drawn behind the black | |
| Doorbell | Not on a nightstand (`quiet: always`, events.md): a chip for the morning. Other screens show it with no sound, as quiet hours do now | Per rule (`quiet: silent`) |
| Urgent alert | Yes, floor level | Yes |
| Normal or info alert | No; a chip, seen when the room is lit | No |

**Sizes**

| Screen | What changes |
|---|---|
| 4.3" Sunton, 800x480 (the nightstand slab) | As the mockups. Up to 3 chips in the header. |
| CrowPanel 7.0, 800x480 | The same layout. It has the icon subset (4 MB flash): alarm, alarm-snooze, bell-ring, chevron-down, stop, weather-windy, weather-lightning, alert-octagon and information-outline must be added to it. |
| 7" Waveshare 7B, 1024x600 | The same layout drawn bigger (the EU grid scaled 1.875), as the mockups; up to 4 chips. With `density: compact` a 7" could show 6 timer cards; not proposed yet. |
| NSPanel (the GPL add-on fork, rgregg/nspanel-lovelace-ui) | Homespeak doesn't draw it and this repo holds none of that code (the clean-room rule in [screens.md](../screens.md#clean-room-provenance)). What applies: the priorities, the timeouts and the alert API. In the fork, a ringing timer or alarm and an alert would be the add-on's notification pop-up (title, text, Stop and +1 min for a timer, Snooze and Stop for an alarm, or Got it), and once Homespeak publishes its timers to HA, the fork can show them as HA timer entities. The work is in the fork, written there. |
| A small CYD (ESP32-2432S028, 320x240, resistive touch, no PSRAM) | Not a board yet (phase 5). The same model with less: no photos and no recipes; one timer is big digits with no ring; several are up to three rows; ringing is Stop (and Snooze for an alarm) filling the screen; the doorbell is "Someone at the front door" with no picture; an alert is a severity bar, the title and three lines. One chip slot ("2 timers"). |
| Satellite1, Voice PE (no screen; LED ring) | A running timer is a dim arc of the ring that empties (the last minute pulses); ringing is the whole ring pulsing in the accent; the doorbell is a chime and one white sweep; an urgent alert is a red glow until "OK" or the button; info alerts show nothing. "How much time is left?" is spoken only. The button stops a ring (`timer.stop`), as now. |
| The Mac app | Has its own timer list; unchanged. |

## 3. Text alerts

An alert is a message on the screen like a weather warning: severity, title, body, an optional expiry or
acknowledgement, and where it came from ([mockup](2026-12-20-screen-builtins/800x480/06-alert-urgent.png)). It is
an event in [events.md](../design/events.md), delivered by its rules, so quiet hours, targets and dedupe work as
for every event. events.md lists the kinds `doorbell`, `camera`, `weather_warning`, `calendar_reminder` and
`notice`; this adds **`alert`** (a text alert from an automation or a script), and a `weather_warning` is shown the
same way.

**Severity** uses events.md's three levels, not a new scale:

| Severity | Colour | On the screen | Sound | At night |
|---|---|---|---|---|
| `urgent` | `theme_bad` (red) stripe and icon | Takeover until "Got it" or expiry | The `alert` sound | Breaks quiet hours; lights the screen |
| `normal` | `theme_warn` (amber) | Takeover for 60 s, then a chip | A chime (per rule) | A chip only |
| `info` | `theme_text_dim` | A chip only | None | A chip only |

The card: a severity stripe down the left edge, the icon in a tinted circle, "URGENT · WEATHER" above the title,
the title in the headline size, then "Until 4:00 AM · National Weather Service, via Home Assistant", the body
(wrapped, scrolling if long) and **Got it** at the bottom right. A normal alert also has the minimise button.
A tap on its chip opens it again; Got it (or "got it", "OK", "dismiss the alert" while it is up) acknowledges it
everywhere it was shown.

**Trust.** The title and body are text from outside: they are shown as they are, never handed to a model with
tools (events.md), and the source line is built by Homespeak from the API token's name ("via Home Assistant"),
not only from the payload. If the payload names a source (`source_label`), it goes first.

**The API** (core, `POST /api/events`, a token of scope `events`, as events.md and D54 plan; core's API tokens
know only the `screens` and `agents` scopes today, so `events` is added to `_SCOPES` and `scope_allows` in
`core/web.py` first):

```http
POST /api/events
Authorization: Bearer <token with scope events>
Content-Type: application/json

{
  "kind": "alert",
  "severity": "urgent",                       // info | normal | urgent
  "title": "High Wind Warning",               // at most 60 characters shown
  "text": "Southwest winds 35 to 45 mph...",  // optional, plain text, at most 600 characters
  "icon": "mdi:weather-windy",                // optional; default by severity
  "category": "weather",                      // optional: the word above the title
  "source_label": "National Weather Service", // optional
  "expires_at": "2026-12-21T04:00:00-08:00",  // optional; or "expires_s": 3600; default 4 hours
  "ack": "required",                          // required (default for urgent) | optional
  "to": {"screens": "all"},                   // optional: device IDs, areas or "all"; else the rules decide
  "dedupe": "nws-wind-2026-12-20"             // optional: the same key replaces the alert shown
}

202 Accepted
{"id": "3f2c9a...", "delivered": ["nightstand-a1b2c3", "nightstand-d4e5f6"], "queued": []}
```

- `DELETE /api/events/<id>` (or `DELETE /api/events?dedupe=<key>`) takes it down everywhere, for an HA
  automation when the warning is cancelled. `GET /api/events?active=1` lists what is up and who acknowledged it.
- `to.screens` takes **device IDs, which come from the hardware** (`nightstand-` and the MAC's last six hex
  digits for a screen, D46; `satellite1-` for a Satellite1, D83), or area names; never the editable friendly name.
- On the screen link (protocol 1.5; a screen that doesn't know them ignores them): `notice{id, kind, severity,
  title, text, icon, category, source, expires_at, ack, picture?, sound?}` and `notice.close{id}`, and the screen sends
  `notice.ack{id}`. This changes events.md's sketch (written for a 1.2 that shipped other things): `category`,
  `source`, `expires_at` and `ack` are added, and its `timeout_s` becomes the severity's timeout (urgent: none;
  normal: 60 s; info: none) with `expires_at` for taking it down; `picture` and `sound` stay. A 1.0 screen gets
  the picture pop-up path that route maps use, as events.md says, with the title and text drawn into the picture.

From Home Assistant, until the integration's `notify` entities exist (D54):

```yaml
rest_command:
  homespeak_alert:
    url: "https://homespeak.lan:8780/api/events"
    method: POST
    headers:
      Authorization: !secret homespeak_events_auth   # "Bearer ..."
    verify_ssl: false   # or trust Homespeak's own certificate; core serves HTTPS only by default
    content_type: "application/json"
    payload: >-
      {"kind": "alert", "severity": "{{ severity }}", "title": {{ title | tojson }},
       "text": {{ text | tojson }}, "category": "weather", "source_label": "National Weather Service",
       "expires_at": "{{ expires }}", "dedupe": "{{ key }}"}
```

## Protocol changes, together

| Direction | Message | For |
|---|---|---|
| server → screen | `show{view: "timers", focus?: id, reason: "asked" \| "set"}`, `hide{view}` | "How much time is left?", a new timer |
| server → screen | `notice{...}`, `notice.close{id}` | Alerts (events.md) |
| server → screen | `rings{list[{id, kind, name, device}]}` | The ringing timers and alarms of the screen's own device |
| screen → server | `timer.stop{ids}` | Stop those rings, whichever device they are on |
| screen → server | `timer.snooze`, `timer.extend{id, s}` | Snooze and +1 min from the screen (`timer.snooze` is on the device link today) |
| screen → server | `notice.ack{id}` | Got it |
| screen → server | `view{name, on}` | The screen says a built-in view is up, as `reading{on}` does for held replies, so "close", "got it" and "add a minute" go to it without the model |
| device | `timer.extend{id, s}` | +1 min on a device's button, later |

Server: an `extend_timer` tool ("add two minutes to the pasta"), `show` sent after `list_timers` and `set_timer`
when the device has a paired screen, and the `view`-based endings next to `closes_screen`.

## Decisions

Decided by Ryan on 2026-12-20: every recommendation, except 11, which he changed ("Google timers don't count up,
just show the timer that ended"), and 7, which he widened ("we also need to be able to stop a timer from a different
screen", then corrected it on 2026-12-21: a ring shows only on its own device, and an explicit "stop the timer" by
voice from any other device stops it; a bare "stop" stays on its device), and 9, which he dropped on 2026-12-21 (timers are not published to HA).

| # | Question | Decided |
|---|---|---|
| 1 | While a timer runs, is the idle screen the timer view (Google Home) or the photos with a chip? | **The timer view**; photos come back when the last timer ends. |
| 2 | A tap on a timer chip: open the timer, or cancel it (before)? | **Open it.** Cancelling from a 26 px chip is too easy to do by mistake. |
| 3 | Cancel by touch: one tap, a second tap to confirm, or a long press? | **A second tap** ("Tap again to cancel", 3 s). A long press isn't discoverable. |
| 4 | Takeover order. | **Urgent alert, doorbell, alarm, timer, normal alert.** The doorbell is above a ringing alarm because it lasts 30 s and the alarm keeps ringing underneath. |
| 5 | Alert severity: events.md's info / normal / urgent, or a new four-level scale like the weather service's? | **events.md's three.** The sender maps (an NWS Extreme or Severe warning is `urgent`, a Moderate one `normal`, an advisory `info`). |
| 6 | At night on a nightstand: what lights the dark screen? | **Only rings on its own device and urgent alerts.** The doorbell stays dark on a nightstand (a chip in the morning) and shows silently on other screens. |
| 7 | Which screens show a voice device's timers? | **Its paired screen only; a ring shows and sounds only on its own device, and "stop the timer", "stop the alarm" or "turn off the kitchen timer" said to any other voice device stops it (all of them, if several ring); a bare "stop" never reaches another device** (Ryan corrected this on 2026-12-21: "Timers and alarms belong to the device they were set on"; it first read "every screen can see and stop a ringing one"). See [Rings on their own device](#rings-on-their-own-device-stop-from-anywhere-by-voice). |
| 8 | Alarm buttons. | **Snooze 9 min as the big accent button, Stop beside it.** Timers get Stop and +1 min, no snooze. |
| 9 | HA's timer list. | **Don't publish Homespeak's timers and alarms to HA** (Ryan dropped the recommendation: "I don't think putting our timers into HA adds anything"); don't show HA's own satellites' timers on our screens yet. |
| 10 | How long an asked-for timer view stays. | **15 s over a page or a recipe; for good over idle.** |
| 11 | A ringing timer: count the overrun up or show 0:00? | **0:00**: the ended timer with its name, no count-up (Ryan's change). |
| 12 | Urgent alerts: must they be acknowledged, or can they time out? | **Acknowledged** (or expired). Normal ones collapse after 60 s; info ones never take over. |
| 13 | A missed ring (it ran out with no one there). | **A dim chip for 30 minutes** ("Tea done 4:56"). |

## Build pieces (issues)

Opened 2026-12-20; being built in the order below. Voice parts carry `voice-assistant`.

| Issue | Piece | Where |
|---|---|---|
| [#87](https://github.com/TaskTask/homespeak/issues/87) | The full-screen timer view, chips that open it (not cancel), the CrowPanel's icons. Extends #8 | Firmware |
| [#88](https://github.com/TaskTask/homespeak/issues/88) | The ringing view for timers and alarms, lit in a dark room; `timer.snooze` and `timer.extend` from the screen | Firmware, screen link |
| [#89](https://github.com/TaskTask/homespeak/issues/89) | "How much time is left?" brings the view up: `show`, `hide`, `view{on}`, the close words | Voice server |
| [#90](https://github.com/TaskTask/homespeak/issues/90) | Add time to a timer: `extend_timer`, "add a minute" while it rings | Voice server |
| [#91](https://github.com/TaskTask/homespeak/issues/91) | One takeover at a time with the priorities; the chip band on every page | Firmware |
| [#92](https://github.com/TaskTask/homespeak/issues/92) | Text alerts: `POST /api/events` with `kind: alert`, `notice`, the alert card and chip | Core, voice server, firmware |
| [#93](https://github.com/TaskTask/homespeak/issues/93) | The doorbell as a built-in takeover, dark on a nightstand at night | Screen engine, events |
| [#94](https://github.com/TaskTask/homespeak/issues/94) | The timer view as the idle screen instead of the photos; the next alarm on the clock | Screen engine, firmware |
| [#95](https://github.com/TaskTask/homespeak/issues/95) | The LED ring on the Satellite1 and the Voice PE | ESPHome devices |
| [#96](https://github.com/TaskTask/homespeak/issues/96) | ~~Publish Homespeak's timers and alarms to HA as a timer list~~ Dropped (decision 9) | Not planned |
| [#97](https://github.com/TaskTask/homespeak/issues/97) | The NSPanels' rings and alerts, built when the NSPanels move over to Homespeak (Homespeak's `/api/timers` and ack API are in) | Homespeak |

A suggested order: #87, #91 and #88 (the screen's half), then #89 and #90 (voice), then #92 and #93 (events),
then #94, #95 and #97.
