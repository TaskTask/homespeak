# Roadmap: providers and the four designs

A plan (2026-12-17); nothing here is built unless it says so. What exists today is in the
[README](../README.md#what-it-can-do). The four designs this builds on:

| Design | What it settles |
|---|---|
| [People](design/people.md) | One record per person: voice, phone, cars, calendars, lists, mail. One idea of who "me" is |
| [Permissions](design/permissions.md) | Coarse: a role per person (adult, kid, guest), a few capability groups per device, safe mode unchanged; mail only for its owner, recognised as the speaker; each calendar at a level (only its owner, any recognised person, anyone, off) |
| [Events](design/events.md) | "X happened, tell someone": doorbell, weather warnings, camera alerts, calendar reminders; which screen, sound or not, quiet hours |
| [Content types](design/content-types.md) | Route, place, recipe, list, event, photo as typed things; screens render them; each send-to target says what it accepts |

## Rules for every provider

- **One interface per domain**, even when only one implementation exists. Weather, lists, music and phone
  notifications all go through Home Assistant today; each gets its own interface, and Home Assistant becomes one
  implementation behind it. Tools talk to the interface, never to `ha/` directly for these.
- **Home Assistant only for what is closely tied to it** (home control, its to-do lists, Music Assistant speakers).
  Anything else goes straight to the service: the calendar is read over CalDAV, not through HA (AGENTS.md).
- **Cars never integrate through Home Assistant** (decision D42): HA has no real per-user permissions and keeps
  integration tokens unencrypted. Nothing is sent to a car without the owner's say.
- **Model calls go through OpenRouter** (decision D43). Speech keeps its own vendors (ElevenLabs, Fish Audio).
- **Keys from the environment or the secrets store**, never config, logs or the model (AGENTS.md). Per-person logins
  (a person's calendar or mail) are named in `people.yaml` by the secret's name, not its value.
- **Provider-neutral layers already in the code are the pattern**: `travel/base.py` `Provider`, `cars/base.py`
  `Provider`, `cal/reader.py` `Source`, `speech/base.py` `STT`/`TTS`, `brains/`, `tools/web_search.py` `Searcher`.
  A new provider is one module and a line in its domain's `providers.py`.

## Providers by domain

| Domain | Interface (module) | Today | Later | When |
|---|---|---|---|---|
| Home control | `ha/` (the `HA` protocol) | Home Assistant | SmartThings, Hubitat | Have it; others only if someone asks |
| Maps and travel | `travel/` `Provider` | TomTom (car, live traffic) | Google, Apple, transit | Have it; transit next |
| Send to | `sendto/` `Target` (new; today `tools/phone.py`, `tools/car.py`) | Phone via HA notify; car via Rivian's own API (D49, per car, in dry run until the owner signs in and turns it on) | Tesla, screen, TV, email, printer | **Now** |
| Calendar | `cal/` `Source` | Fastmail over CalDAV, one login for the house | Google, Outlook; **per person** | Have it; per person with People |
| Lists and tasks | `lists/` `ListProvider` (new) | HA to-do (`shopping_list:`) | Apple Reminders (via CalDAV VTODO), Todoist | **Split from HA now** |
| Media | `media/` `Player` (new) | Music Assistant through HA (`music:`) | Spotify, Sonos, Plex | **Split from HA now** |
| Weather | `weather/` `WeatherProvider` (new) | HA weather entity, then web search | Open-Meteo, NWS (US alerts) | Any time; NWS with Events |
| Search | `tools/web_search.py` `Searcher` | Built in: a model with OpenRouter's web plugin | Brave, Kagi, SearXNG | Any time |
| Cameras and doorbell | `cameras/` `CameraSource` (new) | None (the screen engine reads HA's camera proxy for the doorbell page) | Frigate, UniFi Protect | With the doorbell work (Events) |
| Photos | `photos/` `PhotoSource` | Immich (Dec 18 2026) | Google Photos (Picker API), OneDrive | With the screensaver |
| Mail | `mail/` `MailSource` (new) | None | Fastmail (JMAP), Gmail, Outlook | Later; per person and gated from day one |
| Speech | `speech/` `STT`, `TTS` | ElevenLabs, Fish Audio | Local engines | Already provider-shaped |
| The model | `brains/` | OpenRouter (D43) | Any model OpenRouter offers | Already provider-shaped |

### Home control

`ha/base.py` `HA` is the interface already; `entities.yaml` is the only list of what voice can see or change, and
safe mode (`ha/safety.py`) sits in front of every call. A SmartThings or Hubitat provider would need its own
entity listing and the same safe-mode check before its call; nobody has asked, so it stays a "later". Automations
(run, turn on and off) come behind the same entity list.

### Maps and travel

`travel/` has `Provider` (search near home, route with traffic, map image). Next is **transit** (a second mode on
the same provider interface: "by bus"), then Google or Apple as alternatives where TomTom's coverage is thin. A
route result becomes a typed `route` ([content types](design/content-types.md)), so screens, phones and cars all
get the same thing.

### Send to

Today `send_to_phone` (HA's `notify.mobile_app_*`) and `send_to_car` (Rivian's own API, D49) are two tools
with their own "whose" logic. The plan:

1. **`sendto/` with one `Target` interface**: `accepts` (the content types it takes), `send(content, person)`.
   Targets: `phone` (HA companion app today; the only place HA stays, because that is where the phone app is),
   `screen` (a display device: "put that on the kitchen screen"), `car`, later `tv`, `email`, `printer`. The two
   tools become **one `send_to` tool** for every target (D53). "Whose" comes from [People](design/people.md).
2. **Cars: the path we control.** The HA Rivian path is retired (D42) and gone from the code. The replacement
   (D49):
   - **Direct to the maker's API, first**, from Homespeak, per car, only for a car the owner turns on: each car
     its own login in Homespeak's secrets store, **sealed** (AES-256-GCM, D109), used only for "send a
     destination", never unlock, climate or anything else. Never through Home Assistant (D42). **Built for Rivian**
     (Dec 21 2026, [rivian.md](rivian.md)), tested on recorded fixtures only; the owner's sign-in, the page's form
     for it (after #2/#3) and the first real send are left.
   - **Phone handoff, a fallback** for a car with no API path: the place goes to the driver's phone as a route
     (as `send_to_phone` does today), and the phone's maps app hands it to CarPlay or Android Auto.
   - `dry_run` stays on for every car until the owner says otherwise, per car; nothing is sent to a car without
     his say.
3. **TV, email, printer** later; each declares what it accepts (a printer: recipe, list, text).

### Calendar

`cal/` `Source` reads CalDAV (Fastmail) today, one login for the house, for the calendars named in voice.yaml.
With People it becomes **per person**: each person's calendar account under their record, and household
calendars. Every calendar has an access level (D45): only its owner, present and recognised (D44); any recognised
person; anyone; or off ([permissions](design/permissions.md#calendar-access-levels-d45)). A new one starts at
"only its owner". Google (CalDAV or its API) and Outlook (Microsoft Graph) are further
`Source`s. Writes ("add the dentist on Tuesday") come later and need a spoken yes.

### Lists and tasks

The shopping list is an HA to-do entity read through `ha/`. Split now: a `lists/` interface (`items`, `add`,
`check off`, `lists`) with HA to-do as the first implementation, so a household list and a person's own list can
come from different places. Apple Reminders (CalDAV VTODO) and Todoist after. Lists are household unless a person
record names their own.

### Media

`tools/music.py` calls Music Assistant through HA's `search_media`. Split now: a `media/` `Player` interface
(search and play on a speaker, pause, move, volume), HA/Music Assistant first. Spotify (Connect), Sonos and Plex
later. Music titles stay untrusted text (AGENTS.md).

### Weather

`tools/weather.py` reads HA's weather entity with a fallback entity, then web search. Split into a `weather/`
interface (current, forecast, alerts) with HA first. Open-Meteo needs no key; NWS adds official US alerts, which
feed [Events](design/events.md) as weather warnings. Any time; NWS when Events is built.

### Search

`Searcher` is already the interface; today's implementation is a model with OpenRouter's web plugin. Brave,
Kagi or SearXNG would return results that a model then summarises (still through OpenRouter). Results stay
untrusted. Any time; only if answers are poor or the cost is high.

### Cameras and doorbell

New `cameras/` interface: a snapshot, a short stream for the doorbell page, and events (person, car, ring). The
screen engine's doorbell page reads HA's camera proxy today; Frigate (its API and MQTT events) and UniFi Protect
are direct providers. Camera events reach screens through [Events](design/events.md). Built with the doorbell
work.

### Photos

New `photos/` interface (albums, a photo with its date and place) for the screensaver page type. Immich first
(self-hosted, an API key), Google Photos after (its API limits what an app can read: albums it created or the
user picks). Built Dec 18 2026 with Immich: the server side and homespeak-hardware's photo page;
[screens.md](screens.md#the-photo-screensaver).

### Mail

New `mail/` interface, read-only first ("any mail from the school?"): Fastmail over JMAP, then Gmail and Outlook.
Per person and gated from day one: only the person whose mailbox it is, recognised as the speaker, hears from it
(D44). Mail text is untrusted, like calendar events. Later.

## Decided (2026-12-17)

The owner answered the designs' open questions (D48 to D55 in [decisions.md](decisions.md#planning-answers-2026-12-17)):
indirect paths follow the source calendar's level; cars go to the maker's API directly, per car, with an
encrypted login; an unrecognised voice gets the device's default role; gated data keeps today's 0.55 match; an
owner-only reminder is never shown on a screen (phone only); one `send_to` tool; HA sends events by
`rest_command` to `/api/events`; people are added on the web page only. What is still open is listed at the end of
each design.

## Build order

Each step is its own PR (or a few), with tests and evals as AGENTS.md asks.

1. **People** ([design](design/people.md)): `people.yaml`, one "who is me" resolver, migrate `phones:` and cars'
   `drivers:`. Small, and everything else uses it.
2. **Permissions, coarse** ([design](design/permissions.md)): roles, device capability groups, calendar access
   levels and the owner-only gate (D44, D45, D48, D50 to D52) wired into calendar and the morning brief. Comes before any per-person calendar or mail
   provider, so none ships ungated.
3. **Content types** ([design](design/content-types.md)): turn `Share` into typed content; screens and phones
   render it.
4. **Send to** (`sendto/`): one target interface and one `send_to` tool (D53); phone and screen targets; the car
   path we control (the maker's API per car, encrypted login, D49), still behind dry run until the owner says
   otherwise.
5. **Split weather, lists and media from HA**: interfaces only, HA stays the implementation; the evals prove no
   change in behaviour.
6. **Calendar per person**: each person's Fastmail login; then Google and Outlook sources.
7. **Events** ([design](design/events.md)) with the doorbell work: the event interface, rules, quiet hours; HA and
   Frigate as sources, screens and voice devices as places it lands; NWS weather warnings.
8. **Photos** with the screensaver (Immich first).
9. **Mail**, read-only, gated (Fastmail first).
10. Any time, when wanted: search providers, transit, more targets (TV, email, printer), SmartThings or Hubitat.
