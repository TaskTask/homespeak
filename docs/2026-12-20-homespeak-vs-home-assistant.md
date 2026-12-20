# Homespeak vs. Home Assistant: where Homespeak adds value

A research note (2026-12-20). It compares what Homespeak does, or plans to do, with what Home Assistant (HA)
2026.11 and 2026.12 do natively. The aim is to see where Homespeak is really different and where it isn't, so we
don't overclaim. Nothing here changes code or decisions.

**Sources.** For Homespeak: this repo at `dc132e2` (README, `docs/`, `src/`, `esphome/`), the open PRs (#52,
#72 to #78), and the owner's feature brainstorm (`homebot/homespeak-feature-list.md`, read-only). For HA: the
official docs and release notes as published on 2026-12-20, plus community projects where HA has no native
answer. Each HA claim links its source. "Not checked" means I didn't confirm it.

**Status labels used for Homespeak:**
- **Live**: deployed in the house (the README's "Live" or "Deployed").
- **Built**: in main, but not live or not yet tried on hardware.
- **PR**: in an open pull request.
- **Planned**: a design or plan in `docs/` with nothing built.
- **Idea**: only in the brainstorm or a README roadmap row.

---

## 1. Capability table

Verdicts: **Clear** (clear differentiation), **Partial**, **HA covers it**, **HA better**.

### Voice: the assistant itself

| Capability | Homespeak | HA natively | Verdict | Why |
|---|---|---|---|---|
| LLM conversation agent with tools | Its own brain: chain or realtime, any OpenRouter model, up to 5 tool rounds with a forced answer at the end, reads run in parallel and writes run in order (`src/homespeak/voice/brains/`, D89, D90). **Live** | AI conversation agents (Anthropic, OpenAI, Gemini, OpenRouter, Ollama, llama.cpp…) with "Device control" tools; "Prefer handling commands locally" sends only what the built-in agent can't handle to the LLM ([Assist](https://www.home-assistant.io/voice_control/), [AI in HA](https://www.home-assistant.io/docs/ai/), [LLM tools](https://www.home-assistant.io/integrations/llm/)) | **Partial** | HA has the same building blocks. Homespeak's edge is the engineering around the model: tool-round rules, evals, reply latency work. It is not the model or the idea itself. |
| Behaviour tested by evals | About 333 text cases for each agent against a fake house, replayed in CI on every push, with must-pass safety cases (`evals/`, `src/homespeak/voice/evals/`, README "Testing"). **Live** | No eval harness for a user's own assistant. Prompts can't be regression-tested against your house | **Clear** | This is unusual even outside HA. It lets prompts and models change without the house breaking quietly. Mostly of value to whoever maintains the agent. |
| Personas: several agents, one per device | Agents page: persona, model, voice, voice preview, static lines; every save checked and kept in a history you can restore from; the agent per device changes without a restart (`src/homespeak/core/`, `prompts/`, D25, D66). **Live** | Several assistants, each with its own conversation agent, language and TTS voice, picked per satellite; personality comes from the agent's prompt ([Assist](https://www.home-assistant.io/voice_control/)) | **Partial** | HA can do one assistant per device. Homespeak adds history and restore, preview, the shared base prompt that a persona can't loosen, and evals for each persona. |
| Who is talking (speaker recognition) | Local CAM++ voiceprints; enrollment by voice or on the web page; decides whose phone or car "my" means; a convenience gate for private calendars (`src/homespeak/voice/speakers/`, D37, D44, D64). **Deployed, inert** (nobody has enrolled yet) | None. The docs say a voice satellite "isn't signed in to a user account. This means Home Assistant can't tell who is speaking" ([LLM tools](https://www.home-assistant.io/integrations/llm/)). Only community projects and feature requests exist ([forum](https://community.home-assistant.io/t/speaker-recognition-in-voice-assistant/654276)) | **Clear** | A real native gap. It is the basis for "my calendar", "my phone" and per-person data. |
| Per-person privacy (calendars, later mail) | Each calendar has an access level: owner, known, anyone or off. Owner-only data needs that person recognised or signed in, and this covers indirect paths too: the morning brief, reminders, send-to (D44, D45, D48, `docs/design/permissions.md`). **Built**, not set on the house's calendars | Exposure is per entity for all of Assist. Non-admin users can still see and control everything; per-user access control is a long-standing request ([discussion #1171](https://github.com/orgs/home-assistant/discussions/1171), [forum WTH](https://community.home-assistant.io/t/wth-cant-i-control-what-other-users-can-access-rbac/1030886)) | **Clear** | HA has no idea of a person's own data in voice. Speaker ID is convenience-grade, not security, and the repo says so. |
| Safe mode (locks, garage doors, alarms) | The server refuses unlock, open, disarm and "turn off safe mode" before HA is called, and the persona can't loosen this (`src/homespeak/voice/ha/safety.py`, AGENTS.md). **Live** | Device control "Turn off… For a lock, it unlocks it"; you decide what to expose ([LLM tools](https://www.home-assistant.io/integrations/llm/)). I didn't check whether HA asks for confirmation before an LLM unlocks | **Partial** | HA's protection is "don't expose it". Homespeak lets a lock be exposed for status and locking while it still can't be unlocked by voice. The difference is small but real, and simple to explain. |
| Choosing what voice can use | The Voice access page, per entity and per device, by area, with spoken names, a "Missing for voice" hint, and an import from HA's "Exposed to Assist" (`src/homespeak/core/voice_access.py`, D69). **Built**, not live | Expose per entity, and in bulk since 2026.11; aliases; the old names kept as aliases after the rename ([2026.11](https://www.home-assistant.io/blog/2026/11/04/release-202611/)) | **HA covers it** | Homespeak keeps its own list (`entities.yaml`) only because its brain needs one. The importer is the right instinct: HA's exposure should be the source. |
| Timers | Named, several at once, owned by the server; **the device rings from `ends_at` even when the server is down**; stop by voice without a wake word; snooze (`src/homespeak/voice/timers/`, `docs/protocol-comparison.md`). **Live** (laptop/Mac clients; the Satellite1 is built) | Voice timers on ESPHome satellites, with a "stop" word that needs no wake word ([Voice chapter 8](https://home-assistant.io/blog/2024/12/19/voice-chapter-8-assist-in-the-home)). **New in 2026.12:** a timer list entity per satellite, so automations can start, change or cancel them, a dashboard card shows them, and a phone can be notified when one ends ([2026.12](https://www.home-assistant.io/blog/2026/12/02/release-202612/), [Timer list](https://www.home-assistant.io/integrations/timer_list/)) | **Partial, gap closing** | HA caught up a lot in 2026.12, and on integration it is now ahead (automations, card). The repo's reading of ESPHome 2026.11.3 was that the satellite rings on HA's `finished` event. I didn't check whether that changed with the timer list. |
| Alarms ("wake me at 6:30", snooze) | Alarms with snooze, ring until stopped, quieter at night (`timers/`). **Live** | No alarm intent; the community uses LLM workarounds and feature requests ([WTH alarms](https://community.home-assistant.io/t/wth-esphome-voice-satellite-alarm-functionality/1031593), [forum](https://community.home-assistant.io/t/alarms-and-reminders-with-intents/862776)) | **Clear** | A real gap for a nightstand device. |
| Reminders | Kept on the server per device, a chime and then the reminder in the agent's words (`src/homespeak/voice/reminders/`). **Live** | No reminder intent. To-dos with due dates, or an automation that calls `assist_satellite.announce` ([Assist satellite](https://www.home-assistant.io/integrations/assist_satellite/)) | **Clear** | HA can make an announcement but has no spoken "remind me at 7". |
| Sleep sounds and sleep timer | A catalog (ocean, rain, fans, noise), played on the device, keeps playing when the server or Wi-Fi is down, fades at the end of the sleep timer, speech to text biased toward the sounds' names (`src/homespeak/voice/sounds/`, `sounds.yaml`, D97). **Live** | A media player can play files or URLs; nothing like a sleep-sound catalog or sleep timer (`docs/protocol-comparison.md`) | **Clear** | A bedroom feature HA doesn't try to offer. |
| Wake word and arbitration across devices | Wake word on the device; the best score in a 150 ms window wins (`devices/hub.py` `_arbitrate`); a wake chime played by the device (D59) | Wake word on the device; first to wake wins, with a 2 s cooldown. **2026.12 Labs:** "next-generation voice" checks the wake word again with a bigger model, needs no pause after the wake word, and finds the end of speech better ([Voice support](https://www.home-assistant.io/integrations/voice_support/)) | **HA better** (soon) | HA's second-opinion wake check and no-beep flow tackle false wakes, which Homespeak doesn't. Arbitration by score is a small edge. |
| Speech to text and text to speech | Cloud only: ElevenLabs Scribe and TTS (v4 Turbo, audio tags, voice settings per agent), Fish Audio. Tuned for latency: 276 to 304 ms to first audio (D93 to D96). Local is planned (#37). **Live** | Local (Whisper, Speech-to-Phrase, Piper over Wyoming) or cloud through Home Assistant Link (formerly Nabu Casa Cloud), plus many cloud TTS integrations ([local guide](https://www.home-assistant.io/voice_control/voice_remote_local_assistant/), [Wyoming](https://www.home-assistant.io/integrations/wyoming/)) | **HA better** on choice and on local; **Partial** on quality | HA can run with no cloud at all; Homespeak can't. Homespeak's voice quality and expressive TTS are better tuned, but that is a tuning edge, not a capability. |
| Web search and general questions | Built in: a search model through OpenRouter; results are untrusted, so nothing in the house changes while a result is in the conversation (`tools/web_search.py`). **Live** | Web search on some agents (Anthropic's "Enable web search", [Anthropic](https://www.home-assistant.io/integrations/anthropic/)) or through MCP servers ([AI in HA](https://www.home-assistant.io/docs/ai/)) | **Partial** | HA can do it. Homespeak's edge is the untrusted-content rule, a safety property HA doesn't spell out. |
| Several steps in one request ("what's on tomorrow and how long to drive there?") | Calendar → place → route in one request (D89, D90). **Live** | Possible with an LLM agent if the tools exist; HA has no ad-hoc routing tool (see travel below) | **Partial** | The value is in the tools being there, not in the multi-step part. |
| Voice from the web page | The Talk page: type, or tap to talk with live words; the same brain, tools and safe mode; the signed-in account is "me" (`voice/webchat.py`, D26, D56). **Live** (not tried on a phone) | Assist dialog in the web UI and the Companion app, with voice, signed in as an HA user ([Assist](https://www.home-assistant.io/voice_control/)); the Companion app also runs on watches and in cars | **HA covers it** | HA's is everywhere already, including phones, watches and cars. Homespeak's Talk page is mainly for testing and editing agents. |

### Voice hardware and the device link

| Capability | Homespeak | HA natively | Verdict | Why |
|---|---|---|---|---|
| Voice satellites | Its own protocol over wss with a pinned certificate; pairing with a 6-digit code approved on the web page (`docs/protocol.md`, D40). Clients: the laptop client and the Mac app (**live**); Satellite1 firmware on FutureProofHomes' ESPHome config with our component (`esphome/`, D81 to D86; **built**, not flashed; mic and health work in **PR #78**) | Voice PE, Satellite1 (stock firmware), ESP32-S3 boxes, Linux Voice Assistant, all on the ESPHome native API with Noise encryption, OTA and a setup wizard ([ESPHome](https://www.home-assistant.io/integrations/esphome/)) | **HA better** for hardware choice and maturity | Any stock satellite works with HA today. Homespeak needs its own firmware on every device; the only real hardware (Satellite1) hasn't been flashed yet. |
| Announcements and asking from an automation | Turn-0 audio for reminders and the brief; events from HA through `rest_command` to `/api/events` (D54; **planned**, `docs/design/events.md`) | `assist_satellite.announce`, `ask_question` (returns the answer), `start_conversation`; broadcast to an area or floor (2026.12) ([Assist satellite](https://www.home-assistant.io/integrations/assist_satellite/)) | **HA better** | HA has finished, automation-ready actions for this. Homespeak's events design isn't built. |
| Firmware updates | The Devices page shows each device's firmware next to the newest signed release (Ed25519, D87, D88), read-only (`src/homespeak/core/firmware.py`, **live**). The Update button is **planned** (`docs/plans/firmware-updates.md`, #53) | ESPHome devices have update entities and OTA; the Voice PE gets firmware, including beta, through its update entity ([Voice support](https://www.home-assistant.io/integrations/voice_support/)) | **HA better** today | Signed releases are a nice touch. HA already does working OTA updates; Homespeak only shows that an update exists. |
| Device sensors (light, temperature, mmWave) | **Planned** for phase 3 through MQTT discovery (README roadmap) | ESPHome exposes sensors as entities with no extra work | **HA better** | Don't rebuild this. Report into HA (see section 4). |

### Screens

| Capability | Homespeak | HA natively | Verdict | Why |
|---|---|---|---|---|
| Custom ESP32 wall and nightstand screens | Its own firmware (`homespeak-hardware`, renamed from nightstand-screen in **PR #77**) driven over protocol 2: the layout sent once and cached, then CBOR state changes, about 95 % less traffic (`docs/screen-protocol-2.md`, `src/homespeak/screens/p2.py`, D29, D31). **Live on one screen** (voice_dev); the rest are still on the NSPanel add-on | ESPHome + LVGL in YAML ([LVGL](https://esphome.io/components/lvgl/)). **Tessera** (Nov 2026): open source, ESPHome-based dashboards for CYD, Guition and Waveshare boards with a drag-and-drop editor inside HA, camera views, HA Voice, OTA and stands to 3D-print ([CNX](https://www.cnx-software.com/2026/11/23/tessera-open-source-dashboard-for-home-assistant-runs-on-esp32-touchscreen-devkits/)). NSPanel: [nspanel-lovelace-ui](https://github.com/joBr99/nspanel-lovelace-ui), [NSPanel Easy](https://github.com/edwardtfn/NSPanel-Easy) | **Partial** | Tessera covers much of the "easy ESP32 dashboard from HA" pitch, on more boards. What Homespeak adds is the screen working *with the voice assistant*: the heard and reply text, recipes, route maps, timers, refusals. |
| Screen designer | A page editor on the web page: button, list, thermostat, dashboard and doorbell pages, taps described in words, a live WASM preview in the firmware's own theme, "Show on the screen now" (`src/homespeak/core/ui/screens.js`, `core/ui/preview/`). **Built**, not live until a screen is cut over | Sections dashboards (copy and paste sections, sections that fill themselves, 2026.11) for browsers and tablets; Tessera's drag-and-drop editor for ESP32 screens | **Partial** | A preview that uses the firmware's own renderer is a good feature, but Tessera is a direct, more mature competitor for ESP32 screens. |
| Data pages with templates and sparklines | HA-style Jinja rendered by Homespeak in a sandbox, from the states it already keeps; sparklines from the recorder (D68, `screens/templates.py`). **Built**, not live | HA templates and history graphs in any dashboard | **HA covers it** | This exists to drive our firmware without an admin token. It isn't a reason for anyone to pick Homespeak. |
| Voice output on the screen (heard, reply, recipe, route map) | A recipe card that stays until "close"; route maps on the screen paired with the voice device for 75 s; the "One moment…" cue (README rows "Recipes", "Travel times"). **Live** (route maps and recipes through voice_dev) | Satellites with a screen show the STT and TTS text on their own LVGL UI. Nothing sends a typed result (a route, a recipe) to a *different* screen | **Clear** | "Show me a recipe for chili" on the kitchen screen, or a route map, is something HA's voice doesn't do. |
| Photo screensaver | Immich, an album choice for the house, photos from the same time of year first, two portraits side by side, a frame made on the server for each board within a byte budget, the time, date, weather, photo date and place overlaid, quiet hours, a sealed SD cache (`src/homespeak/photos/`, D71 to D79). **Live** on the server, **not yet shown** (Immich isn't set up). In PRs: sharper 48 KB frames (**#74**), swipe for next or previous (**#76**), the saver taking over an already-idle screen (**#72**), card-state replay for the SD fill (**#73**) | The Immich integration is a media source with no slideshow ([Immich](https://www.home-assistant.io/integrations/immich/)). Slideshows come from community tools: [WallPanel](https://github.com/j-a-n/lovelace-wallpanel) (Immich source), Fully Kiosk's screensaver ([Fully Kiosk](https://www.home-assistant.io/integrations/fully_kiosk/)), [ImmichFrame](https://github.com/immichFrame/ImmichFrame), [Espframe](https://jtenniswood.github.io/espframe/home-assistant) (an ESP32 Immich frame) | **Partial** (clear on ESP32 screens) | On tablets, WallPanel and ImmichFrame already do this well. On a cheap ESP32 panel, frames made on the server for that board, same day in earlier years, and the overlay are a real edge. Espframe is the nearest rival. |
| Doorbell page | A doorbell page with quiet hours and a test ring, reading HA's camera proxy (`docs/screens.md`). **Built** (from the add-on); live audio and two-way talk are **ideas** | Camera player that works the same everywhere (2026.12), Matter cameras with talk-back (2026.11), automations to pop a camera onto Fully Kiosk or announce on satellites ([2026.11](https://www.home-assistant.io/blog/2026/11/04/release-202611/), [2026.12](https://www.home-assistant.io/blog/2026/12/02/release-202612/)) | **HA covers it** (HA better for audio and talk-back) | HA owns the cameras. Homespeak should only show HA's feed on its screens. |
| On-screen alerts ("weather warning", "whale alert") | **Planned**: an events interface with rules, quiet hours and severity (`docs/design/events.md`) | Fully Kiosk overlay message notify, `assist_satellite.announce`, the alert card (no YAML since 2026.11), phone notifications | **HA covers it** | HA already sends alerts. The useful Homespeak part is the small step of receiving an HA notify on its own screens, plus quiet hours across devices. |

### Integrations and data

| Capability | Homespeak | HA natively | Verdict | Why |
|---|---|---|---|---|
| Home control by voice | Only what `entities.yaml` lists, one room at a time, several targets in one step, read-only devices, "my lamp" for each device (D70, D91). **Live** | Device control with every exposed entity, areas, floors, "in 5 minutes" from any device (2026.12) ([LLM tools](https://www.home-assistant.io/integrations/llm/)) | **HA covers it** | Homespeak sits on top of HA here. Its "one room at a time" rule is a design choice, not a capability. |
| Calendar | CalDAV (Fastmail) read directly, with spoken names, owners and access levels; HA calendars as a second source (`src/homespeak/voice/cal/`). **Live** (access levels built) | "Get calendar events" for today or the next 7 days; CalDAV, Google Calendar, remote ICS calendars ([LLM tools](https://www.home-assistant.io/integrations/llm/), [CalDAV](https://www.home-assistant.io/integrations/caldav/), [Remote calendar](https://www.home-assistant.io/integrations/remote_calendar/)) | **Partial** | Reading a calendar is covered. Per-person access is the difference. |
| Weather, shopping list, music | Read and controlled through HA (the weather entity, an HA to-do list, Music Assistant). **Live** | Native intents and tools for all three ([LLM tools](https://www.home-assistant.io/integrations/llm/), [Music Assistant](https://www.home-assistant.io/integrations/music_assistant/)) | **HA covers it** | Homespeak calls HA for these, and should keep doing so. |
| Travel times and route maps | Ad-hoc places searched near home, a calendar event's location with its start as the arrival time, live traffic (TomTom), a map image on the paired screen, the home location kept out of the prompt (`src/homespeak/voice/travel/`, D34). **Live** (car; transit **planned**) | Waze and Google travel time sensors for **fixed** origin and destination pairs ([Waze](https://www.home-assistant.io/integrations/waze_travel_time/), [Google](https://www.home-assistant.io/integrations/google_travel_time/)) | **Clear** | "When do I need to leave for the soccer game?" isn't possible in HA without custom work. |
| Send to a phone | "Send that to my phone": the latest answer, route, recipe or list, sent through HA's companion app notify; whose phone comes from a name, the speaker's voice or the device's owner (`tools/phone.py`, D35). **Live** | `notify.mobile_app_*` exists; an LLM agent can call it through an exposed script, but there is no built-in "send that" with conversation content or whose-phone logic | **Partial** | It uses HA's delivery and adds the "that" and "whose" in the conversation. |
| Send to a car | Built in dry run through HA's Rivian path, which is retired (D42); the maker's API directly is **planned** (D49) | Through car integrations, if one exists | **Idea** for now | Not a differentiator until the path we control exists. |
| Mail | **Planned**, read-only and gated by person (`docs/roadmap.md`) | IMAP integration (sensor and events) | **Idea** | Only interesting with per-person gating. |
| Model choice and cost | Every model through OpenRouter, with an override per agent (D43) | OpenRouter, LiteLLM, cloud and local providers ([AI in HA](https://www.home-assistant.io/docs/ai/)) | **HA covers it** | Same breadth, and HA also has local models. |

### Platform

| Capability | Homespeak | HA natively | Verdict | Why |
|---|---|---|---|---|
| Config history and restore | Every save checked by the engine's own loader, then kept with who, when and a diff (`core/store.py`, D6, D7). **Live** | Backups; traces for automations; no per-save history of assistant settings | **Partial** | Useful for anyone who edits agents often. |
| Sign-in, SSO, scoped API tokens | Session cookie, CSRF, limited wrong tries, optional OIDC, tokens per scope (`core/auth.py`, `core/oidc.py`, D27, D32). **Live** (OIDC not configured) | HA users, MFA, long-lived tokens (not scoped); no native OIDC ([Authentication](https://www.home-assistant.io/docs/authentication/)) | **Partial** | Better scoped access for a server that stores voice turns and keys. Not a headline feature. |
| Standalone or add-on | One container today; an HA add-on in phase 4 (README roadmap) | — | — | Being installable as an add-on is a reach factor, not a feature. |
| MCP / "use the brain from other apps" | None | An MCP server (Claude, ChatGPT, Cursor can drive HA) and an MCP client (Assist uses other apps' tools) ([MCP](https://www.home-assistant.io/integrations/mcp/), [AI in HA](https://www.home-assistant.io/docs/ai/)) | **HA better** | HA is ahead here and moving fast; 2026.12 added setup tools for admins. |
| Enclosures | **Idea** (designs to live with the firmware) | Voice PE and Satellite1 ship with cases; Tessera offers stands to print | **Idea** | Only matters with shipped boards. |

---

## 2. Where HA is already enough, or better

Be careful not to claim these:

1. **Home control by voice.** Exposure, aliases, areas, floors, scheduled commands, bulk exposure (2026.11),
   broadcast to an area (2026.12). Homespeak calls HA for this; it doesn't improve on it.
2. **Local, private voice.** HA runs with no cloud (Whisper or Speech-to-Phrase, Piper, Ollama). Homespeak needs
   ElevenLabs and OpenRouter for every turn. "Private" isn't a Homespeak claim today.
3. **Voice hardware.** Voice PE, Satellite1 on stock firmware and ESP32-S3 boxes work out of the box with HA,
   with encryption, OTA, a setup wizard and a "stop" word. Homespeak has no satellite firmware in a room yet.
4. **False wakes and end of speech.** HA's Labs "next-generation voice" (2026.12) checks the wake word again on
   the server and needs no pause after it. Homespeak has nothing like this.
5. **Timers as part of the home.** Since 2026.12 a satellite's timers are a timer list entity: automations can
   use them, a dashboard card shows them, and a phone can be told when one ends. Homespeak's timers are
   more robust (they ring with the server down) but don't reach HA at all.
6. **Announcements and asking from automations.** `announce`, `ask_question` and `start_conversation` are
   finished. Homespeak's events design is on paper only.
7. **Dashboards on tablets and browsers,** including slideshows (WallPanel, Fully Kiosk, ImmichFrame).
8. **Easy ESP32 dashboards.** Tessera (Nov 2026) has a drag-and-drop editor in HA, more boards, cameras, HA Voice
   and OTA. That is close to the pitch for Homespeak's screen designer, and it ships today.
9. **Cameras and doorbells:** the camera player, Matter cameras with talk-back.
10. **Device sensors and OTA updates:** native in ESPHome.
11. **Weather, to-do lists, music, calendar reads:** native intents and tools.
12. **AI breadth:** MCP server and client, AI tasks, the troubleshooting and setup tools for admins.

---

## 3. The top differentiators

In order of how clear they are. **Status** is as of 2026-12-20.

| # | Differentiator, in plain terms | Who it's for | Status |
|---|---|---|---|
| 1 | **A bedroom-grade voice device.** Alarms with snooze, reminders, sleep sounds that keep playing and fade, timers that ring with the server or Wi-Fi down, stop without a wake word, quieter at night. | Anyone who wants an Alexa or Google Nest on the nightstand without the cloud speaker | **Live** on the server and the laptop and Mac clients; the Satellite1 firmware is **built**, not on hardware (**PR #78** in flight); the voice board firmware (#45) is **planned** |
| 2 | **It knows who is talking, and keeps people's things private.** "My calendar", "send that to my phone" and "my car" go to the speaker; an owner-only calendar is read only when its owner is there. Never used for locks. | Households with more than one adult, and kids | Speaker ID **deployed, inert** (nobody enrolled); calendar gate **built**, not set; people records and roles **planned** (`docs/design/people.md`, `permissions.md`) |
| 3 | **Answers you can act on, on the nearest screen and phone.** A route with live traffic for any place or calendar event, a map on the paired screen, recipe cards that stay up, "send that to my phone". | Families who plan the day at the kitchen or bedside | **Live** (car routes, maps, recipes, phone); transit, the `send_to` interface and screen targets are **planned** |
| 4 | **An assistant that is engineered and tested.** Several agents with personas, history and restore, voice preview, a base prompt that can't be loosened, server-side safe mode, untrusted web and calendar text, and about 333 eval cases per agent in CI. | The maintainer, and anyone who wants to change models or prompts safely | **Live** |
| 5 | **Cheap ESP32 screens that are part of the assistant.** Protocol 2 with small updates, a photo screensaver made for each board from Immich (same day in earlier years, two portraits, overlay), the voice overlay. | People with CYD-class or ESP32-P4 panels | Protocol 2 **live on one screen**; the photo screensaver **live on the server, not yet shown**; photo improvements in **PRs #72 to #76**; per-screen density in **PR #52**; the designer **built**, not live; other boards **planned** (phase 5) |

Not differentiators (yet): the screen designer on its own (Tessera), the doorbell, alerts, device sensors,
OTA, send to car, mail, enclosures.

---

## 4. Integration vs. replacement

Rule of thumb: **HA owns the home; Homespeak owns the conversation and the bedside and kitchen experience.** The
roadmap already says this ("Home Assistant only for what is closely tied to it", `docs/roadmap.md`). Below is
where to apply it more firmly.

**Lean on HA (don't duplicate):**

- **Entities and exposure.** Make HA's "Exposed to Assist" list and its aliases the source, and keep
  `entities.yaml` for what HA can't express: safe mode, read-only, "mine". The Voice access importer (D69) is
  the start; a sync that keeps running would be better than a one-off import.
- **Automations.** Don't build a rules engine. `docs/design/events.md` already says "Home Assistant does
  automations"; keep the events rules down to where an event lands and quiet hours.
- **Timers and alarms into HA.** Publish Homespeak devices' timers (and alarms) to HA, ideally as a timer list
  entity like 2026.12's, so "tea timer when the kettle stops" and "notify me when it ends" work.
  This is what a Homespeak HA integration should offer first.
- **Device sensors and health.** Report through the planned HA integration or MQTT discovery (phase 3); don't
  build history or graphs for them.
- **Cameras and the doorbell.** Use HA's camera entities and events; show them on Homespeak screens.
- **Announcements.** Give Homespeak devices `notify` or `assist_satellite`-style actions in HA (D54 already
  plans the `notify` entities), so HA automations can speak and show on them.
- **Weather, to-do lists, music, phone notifications.** Keep calling HA (the roadmap's "interfaces, HA as the
  first implementation" is fine; there's no need for a second implementation yet).
- **Firmware updates where ESPHome can do it.** For the Satellite1, look at whether ESPHome's own OTA plus
  Homespeak's signed manifest is enough, before building a separate pull-over-the-link path.

**Replace or go around HA (justified):**

- **The brain, its tools and its evals.** That is the product.
- **Satellites' timers, alarms, sleep sounds and offline behaviour** (`docs/protocol-comparison.md` explains
  why the ESPHome API doesn't carry them).
- **Per-person data** (calendars, mail, cars), with credentials Homespeak keeps (D42: HA has no per-user
  permissions and stores integration tokens unencrypted).
- **Ad-hoc routing** (TomTom), since HA's travel sensors are for fixed pairs.
- **Photo frames made for each board,** for ESP32 screens only.

**Bridge, both ways (cheap and high value):**

- **Homespeak's brain inside HA**: a Wyoming `handle` endpoint or a conversation-agent integration
  ("hybrid A" in `docs/protocol-comparison.md`; not built, as I found no Wyoming code in `src/`). Then a stock
  Voice PE in another room, the Companion app, a watch or a car gets the same brain, safe mode and evals, and
  Homespeak no longer depends on its own hardware to reach people. Device-only features (offline timers, sleep
  sounds) stay with Homespeak hardware.

---

## 5. Suggested focus

1. **Get the bedside device into a room.** Flash the Satellite1 (PR #78), enroll a voice, and try alarms,
   sleep sounds and offline rings in the bedroom. Differentiators 1 and 2 are mostly "built, not tried in the
   room"; until they are, they are claims.
2. **Ship the HA bridge both ways:** a conversation agent (Wyoming `handle` or an integration) so stock HA
   satellites and the Companion app use Homespeak's brain, and a Homespeak integration that exposes devices,
   timers and alarms (as a timer list), sensors and a `notify` action to HA. This turns HA's strengths
   (hardware, automations, dashboards) into reach for Homespeak instead of competition.
3. **Turn "who is talking" into something people use:** People records, roles, and per-person calendars (the
   roadmap's build order, steps 1, 2 and 6). This is the clearest gap HA has, and it is the base for mail and
   cars.
4. **Narrow the screen story to "the assistant's screen", not "a dashboard builder".** Put effort into the voice
   overlay, typed results (routes, recipes, lists), the photo screensaver and alerts on screens. Treat the generic
   designer as enough, since Tessera and HA dashboards win on general dashboards. Finish cutting the house's
   screens over from the add-on before adding boards.
5. **Watch HA's voice releases every month and re-check this table,** especially satellite timers ringing
   offline, any alarm or reminder intents, next-generation voice leaving Labs, and per-user permissions. Each
   of those would weaken a differentiator. 2026.12's timer list already narrowed one.

---

## Not checked

- Whether, after 2026.12's timer list, an ESPHome satellite still needs HA to ring a timer.
- Whether HA asks for confirmation before an LLM agent unlocks an exposed lock.
- What Music Assistant's integration offers by voice beyond `search_media` and `play_media`.
- Tessera's maturity beyond the CNX article, and how its voice support compares.
- Whether any HA release after 2026.12.3 (Dec 19) changes these findings.
