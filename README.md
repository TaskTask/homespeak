# Homespeak

One app for our voice agents and, from phase 2, our custom-firmware screens: a voice engine that talks to the voice
satellites, clients and the screens' voice overlay, Home Assistant and the cloud models, and a web page to edit the
agents and pick which one answers on each device. Home: [homespeak.app](https://homespeak.app) (nothing is
served there yet). Copyright (c) 2026 TaskTask LLC, MIT ([LICENSE](LICENSE); Rocky's persona and the Fish Audio
handling are adapted from cgro00/desk-robot, see [NOTICE](NOTICE)).

It grew out of `rgregg/nightstand-voice` (seeded from its `e02ba6b`; that repo stays as the record of the history
until it is archived, #1). The plan: `rgregg/nspanel-lovelace-ui`, `docs/plans/2026-12-14-unified-app.md`. What was
decided while building it: [docs/decisions.md](docs/decisions.md). Contributing and the definition of done:
[AGENTS.md](AGENTS.md).

| Doc | What |
|---|---|
| [docs/config.md](docs/config.md) | The config directory (agents, devices, voice settings, history), secrets, the web page |
| [docs/deploy.md](docs/deploy.md) | The image, the compose file, the environment, a first install and updates |
| [docs/adding-a-device.md](docs/adding-a-device.md) | Adding a device: discovery, network requirements, pairing and approving on the Devices page, revoking |
| [docs/protocol.md](docs/protocol.md) | The device protocol (1.2), TLS and the certificate pin; why ours: [protocol-comparison.md](docs/protocol-comparison.md) |
| [docs/screens.md](docs/screens.md) | Phase 2, built, not live: custom-screen engine, importer, designer, screen API |
| [docs/screen-protocol-2.md](docs/screen-protocol-2.md) | Phase 2.5, live on voice_dev: screen protocol 2 (layout once, CBOR deltas over the voice link) |
| [docs/screen-protocol-2-only.md](docs/screen-protocol-2-only.md) | Plan: protocol-2-only screens (no MQTT, mDNS discovery, Wi-Fi-only setup) |
| [docs/rivian.md](docs/rivian.md) | Send to a car: the direct Rivian provider (D49), its sealed per-car login, signing a car in, and turning its dry run off |
| [docs/roadmap.md](docs/roadmap.md) | Plan: one interface per domain (calendar, lists, media, weather, send-to, cameras, photos, mail, ...), today's provider and the next ones, and the build order |
| [docs/design/people.md](docs/design/people.md) | Plan: one record per person (voice, phone, cars, calendars, lists, mail) and one "who is me" |
| [docs/design/permissions.md](docs/design/permissions.md) | Plan: coarse permissions (roles, device capability groups, safe mode unchanged), mail only for its owner, an access level per calendar (D41, D44, D45) |
| [docs/design/events.md](docs/design/events.md) | Plan: events coming in (doorbell, weather warnings, cameras, calendar reminders), rules, quiet hours |
| [docs/design/content-types.md](docs/design/content-types.md) | Plan: typed results (route, place, recipe, list, event, photo), how screens render them, what each send-to target accepts |
| [docs/speakers.md](docs/speakers.md) | Who is talking: enrolling a voice (in person), checking, tuning, deleting; never for security |
| [docs/phase0.md](docs/phase0.md) | How the voice side was tried before the voice board (laptop client, spoken runs) |
| [esphome/README.md](esphome/README.md) | The FutureProofHomes Satellite1 as a voice device (build, flash, pairing, LEDs, buttons), on Ryan's dev kit since Dec 20 2026 |
| [esphome/README-voice-pe.md](esphome/README-voice-pe.md) | Built, not yet on the hardware: the Home Assistant Voice PE as a voice device, the same way (#29) |

## What runs

One image (`ghcr.io/tasktask/homespeak`, built by CI on every push to main after the tests and evals pass), one
container, three processes under a small supervisor (`homespeak run`), each restarted on its own:

| Process | Ports | What it does |
|---|---|---|
| **voice** | 8765 (ws://, http://), 8766 (wss://, https://) | The voice engine: device and screen links, wake arbitration, turns (speech to text, Claude with tools, text to speech), tools, timers, alarms, reminders, sleep sounds, calendar, safe mode, TLS with the pinned certificate. Takes agent changes between turns, without a restart. Runs the web page's chat as device "web". Its own page (recent turns, eval reports) on https://<host>:8766/, behind the same sign-in as core's. |
| **core** | 8780 (https, the same certificate) | The web page and its API: Talk, Agents, Devices, Screens, Settings. The config store (every save checked before it is written, and kept in `.history/`), the secrets store, the sign-in. Tells the voice engine, or the screen engine, to reload over a localhost API with a per-boot token. |
| **screens** | 127.0.0.1:8791 (localhost only) | Custom-firmware screens on protocol 1.0, or 2 per screen (relayed by the voice engine from the screen's link). Idle unless `HA_SCREENS_TOKEN` is set, or `MQTT_HOST` with `SCREENS_MQTT=on` (1.0 screens) or `HA_MQTT=on` (devices to Home Assistant by MQTT discovery, D124). Not connected in the live stack. NSPanel / Tasmota stay on the add-on. |

**Live:** Homespeak is the house's voice server since Dec 14 2026 (it replaced nightstand-voice, whose repo is
archived). How to run it: [docs/deploy.md](docs/deploy.md).

## What it can do

The voice engine is nightstand-voice at `e02ba6b`, unchanged in what it does; which house it runs in (rooms,
devices, entities, calendars) is config, kept on the server and out of this repo. The text evals cover every row (333/333 for both agents).

| Area | What you can say or do | Notes |
|---|---|---|
| **Talk to an agent (web page)** | Talk page: pick an agent (default, rocky, ...) and type, or tap the mic and talk: the words show as they are heard, it sends by itself when you stop (or tap again; Cancel drops it), the reply streams in as text and is spoken in that agent's voice ("Speak replies", on unless turned off; ▶ Play for any reply) | The browser is a device called `web`: the same brains, tools, safe mode and confirmations as a nightstand, through the voice engine's turn pipeline. Tap to talk streams the mic over a websocket (`api/chat/stream`) into the agent's own streaming speech to text, through the nightstand's listening loop, so it ends with the same end-of-speech rules and timeouts (D47); the mic button shows listening (with a level meter), thinking and speaking, and a blocked mic or a dropped connection is said in plain words. In the turn log as device `web` with the signed-in user. The signed-in account is who "me" is there ("Signed in as the owner" at the top), typed or spoken, only when it is listed in that person's `logins:` in `phones: people:` (D61; the local `admin` login is nobody, D62); a spoken turn's voice check shows under what was said, and a clear match with someone else makes the turn nobody's (D56 to D58, D63, [docs/speakers.md](docs/speakers.md#the-web-page-signed-in-is-you)). The agent is told who is talking and how every turn ("how do you know it's me?" gets "you're signed in", "I know your voice", or an honest "I'm not sure"; D65). Explicit list, the agent's Speaker line: **not live** until deployed. No timers, alarms, reminders, sleep sounds, recipes or good night there (nothing to ring or play on). Decision D26. Typed live since Dec 14 2026 19:29 (`d225a1f`); tap to talk live since Dec 17 2026 (`b416234`), **not tried on a phone** yet. |
| **Conversations (web page)** | Reports > Conversations (the old `#conversations` links lead there): every conversation (a device's turns within its 90 s follow-up window, a web chat's within 30 minutes) with its device, room, start, turn count and what went wrong; filter by device, room, outcome ("Problems only"), words, time; open one to read it as a chat: the wake and its second check, who was talking and the score, partial and final transcript, each tool call with its arguments and result (folded), the reply, the model's responses and token use, latencies, the error or why it ended, ▶ the audio both ways; timers and reminders set or rung in it in between; Live refresh; Export JSONL; Timer history | Red: an error, no reply, cut short (disconnected, taken over, muted), or interrupted by a restart; amber: nothing heard, a false wake, cancelled, a partial transcript only. Each exchange's row is written when it starts and kept up as it goes, so a crash or a cut-off still shows how far it got; after a restart a conversation still in its window goes on with its history. A signed-in person only (no API token); scripts read the voice engine's `/api/turns` (filters, `?offset=` paging, `/api/turns/export`) with the admin password (D116). **Live** since Dec 22 2026 22:55 (`sha-14d196a`); the signed-in page and the old rows' grouping not checked on the live server yet. Text is kept 90 days and audio 14 (`turns.keep_text_days`, `turns.keep_audio_days`; the page says both): older turns, their timer history and conversations left with no turn go at start and daily, in small batches; a turn promoted to an eval case keeps both, and what a deleted turn cost still counts on the Cost pages (D122, item 275; **live** since Dec 23 2026 12:42 (`sha-3b99d51`): the first start turned incremental vacuum on and found 0 turns, 0 conversations and 0 timer events older than 90 days, so nothing was deleted yet). |
| **Cost and monthly summary (web page)** | Reports > Cost: what the turns cost in a range (this month, last month, 7 or 30 days, this year, all time), per person, by part (the model through OpenRouter, speech to text, the keyterm premium, text to speech) and by model or provider, and each conversation's cost (latest or most expensive first, for one person); Reports > Monthly summary: each month's total, parts, conversations and turns, and per person and per model; each conversation and turn shows its cost on the Conversations page | The model's cost is what OpenRouter charged for each call (`usage.cost`); speech is priced from what each turn sent (seconds of audio to Scribe, with the keyterm premium when a keyterm list was set; characters to ElevenLabs or Fish, per model) and a list price (Dec 2026), which voice.yaml's `costs:` can change ([docs/config.md](docs/config.md#the-config-directory)); so speech is an estimate, not the bill. A turn is charged to the person the voice recognised, or on the web page the person signed in. Turns from before the meter are priced once from what they hold: the model's cost is exact; speech to text is estimated from how long the turn listened, text to speech from the reply, and whether keyterms were on, the fillers and the announcements' voice are unknown. A web search's own model call counts with the turn; speech the page asks for outside a turn (Speak replies, ▶ Play, voice previews) counts for the person signed in. Months and the ranges in the house's time zone. Agents moved under Settings (Settings > Agents; `#agents` leads there). A signed-in person only (no API token). Decision D119, #141. **Live** since Dec 23 2026 10:01 (`sha-056bd14`); the signed-in pages not checked on the live server yet. |
| **Sign-in (web page)** | a sign-in page with the Homespeak icon (no browser password pop-up), optional OIDC single sign-on ("Sign in with SSO"), "Sign out" | One sign-in for both pages (8780 and the voice engine's turns page on 8766): an HttpOnly, Secure, SameSite=Lax session cookie, a CSRF token on every change, limited wrong tries (5 per client, 10 in all, in 5 minutes), sign-out ends the session on the server. Optional generic OIDC Authorization Code + PKCE (`S256`) login with discovery/JWKS validation and group/email/subject allowlists ([docs/config.md](docs/config.md#single-sign-on-oidc), decision D32; **not live** until configured). Scripts keep HTTP Basic on 8766 and API tokens on 8780. Local sign-in live since Dec 14 2026 19:29 (D27). |
| **Agents (web page)** | Agents page: edit an agent's persona, Mode & Model dropdowns (Standard vs. Realtime, friendly LLM/realtime choices), friendly Voice dropdowns (Server default, ElevenLabs, Fish Audio with cached human-readable voice names), ▶ Preview beside the voice (hear the chosen voice, saved or not, say a greeting to you or your own line), default name (`{human}`), and optional Static lines table (Timer / Alarm alert, Reminder); make, copy and delete agents | Saved with history (who, when, a diff), restorable. Live from the next turn, no redeploy: core checks the change with the voice engine's loader, then the voice engine swaps it in between turns. The shared base prompt (tools, the house, safety) ships with the code and can't be loosened from the page. A voice preview uses the server's own ElevenLabs or Fish key, with no fallback voice (a voice that fails says why); the same voice, settings and text are kept for 6 hours so clicking again costs nothing, and each person gets at most 6 new previews a minute and 40 an hour; signed-in people only, not API tokens (decision D66). Two ElevenLabs voices with the same name (a Voice Library voice saved under a built-in one's name, like the two Rivers) show the library one as "… (library)"; live since Dec 20 2026 (`sha-93d559e`). |
| **Restart the voice engine (web page)** | Settings > Advanced > System: **Restart the voice engine** (asks first), after a key or a device change the voice engine reads only at start | It waits until no device has a conversation under way and no timer or alarm is ringing (up to 11 minutes: an alarm rings at most 10), then the supervisor starts it again; devices and screens relink by themselves, and the page says when it is back. A save that needs it says so. Only for a person signed in on the page, never an API token (#3, D110). **Live** since Dec 22 2026 18:56 (`sha-b0f80c2`); **not tried** from the page yet. |
| **Pairing a device (web page)** | a device with only Wi-Fi finds Homespeak on the LAN and shows a 6-digit code; the Devices page says "A new nightstand wants to join" with its code, and **Add nightstand…** (check the code and the server's pin, give it a name and a room; replacing a broken one is folded away) or Not now; each device's editor lists its paired tokens with last use and Revoke | mDNS advert `_homespeak._tcp` (port 8766, TXT `v=1`, `pin=`, `name=`), `/v1/pair` over wss:// ([docs/protocol.md](docs/protocol.md#pairing)). Only someone signed in approves (no API token, whatever its scope); a slot another paired device holds needs an explicit Replace, and a `DEVICE_TOKENS` name can't be paired over; requests expire in 10 minutes and are limited per address. Tokens are hashes in `data/voice/device_tokens.json`; `DEVICE_TOKENS` devices keep working unchanged. A revoke, or removing the device, closes its links. Turning a device's voice or display off, or moving its voice or screen to another device, keeps its token, and a changed or removed screen pairing applies without a restart (#221, #222, D143, **live** since Dec 28 2026 17:38 (`sha-6a23529`), not tried yet). `tools/pair_test.py` plays the device. How to: [docs/adding-a-device.md](docs/adding-a-device.md). Decision D40. **Deployed** since Dec 17 2026 (`sha-824b0bb`): the advert comes from the host's avahi-daemon (`tools/homespeak-avahi.sh`; the container's own is off) and is seen on the default LAN and on the screens' network; a live pair request got its code; **no firmware pairs yet** (step 2). |
| **Activation sound (wake chime)** | say the wake word and hear a short soft chime at once; Devices page > a device > Voice: "Activation sound" (Off, Soft, Bell, Low), "Volume" with ▶ Play, "At night" (a lower volume, or off) | On by default (Soft, volume 5, 2 at night). The device plays it itself the moment its own wake guards accept (threshold 0.5, patience 3) and the score meets the server's floor, so there's no round trip; nothing for a wake the server would ignore, while muted, or in a turn, and no second sound if another device gets the turn. Night is voice.yaml's `night:` (21:00-07:00), sent to the device when it starts and ends. Our own chimes, under 0.25 s ([docs/config.md](docs/config.md#the-config-directory), [protocol](docs/protocol.md#the-wake-sound), decision D59). The laptop client ignores its wake word during the chime but sends the mic as it is (silencing it cut the first word of "hey jarvis, what time is it" said in one breath, Dec 17). Laptop client only for now; the voice board's firmware is #45; not the Mac app. **Deployed** since Dec 17 2026 21:17 (`sha-1a8fa5f`); the laptop client (voice-laptop) runs it: spoken wakes opened turns with no re-trigger; **not yet heard in the room**. |
| **One device answers a wake** | say "hey jarvis" where two devices hear it, and only one answers; Devices page > a device > Voice: "When other devices hear it too" (This device answers, The one that heard it best answers, Let the others answer) | The device with the higher `wake_priority` wins; then, when the devices sent their pre-roll, the one whose wake word stands furthest above its room (speech over noise, measured on the server; `wake_bias_db` for a hotter mic, ties within 3 dB to a ringing device, then the room used last), else the higher wake score, then the room used last. `earshot:` groups rooms that hear each other, and a wake word that stopped a ring counts as the room's wake. A wake that comes up to 1.5 s after another device's winning wake is the same words heard late and loses, and while a device is in a turn no other device in its room opens one (so one can't answer the other's reply); push-to-talk always opens a turn. [docs/config.md](docs/config.md#the-config-directory), decision D99, #83. **Live** since Dec 20 2026 20:44 (`sha-da00ff0`); **not tried in the room**. |
| **Say it in one breath** | "hey jarvis, what time is it?" with no pause after the wake word, and no second prompt | The device keeps the last 1.5 s of its mic while idle and sends it with the wake, then the live mic, without waiting for the server (protocol 1.4, [docs/protocol.md](docs/protocol.md#the-pre-roll)); the wake word is cut from what speech to text hears (kept for who is talking), a leading "hey Jarvis" is taken off what was heard (follow-ups too), and only the wake word heard means it listens on for the request. The laptop client and the Satellite1 firmware send it; the Mac app (no wake word) doesn't need it. Decision D100, #82. **Live** on the server since Dec 20 2026 20:44 (`sha-da00ff0`); the Satellite1 runs `satellite1-056bd14` (its hello at the Dec 23 2026 10:01 relink; since `satellite1-14d196a`, #134), which sends the pre-roll a piece per loop and no longer takes a stale mute reading for a mute (#134); **not tried in the room**. |
| **A second check of the wake word** | nothing to say: it runs by itself on every wake word from a device that sends its pre-roll | The server runs sherpa-onnx's keyword spotter (Apache-2.0, in the image) on the 1.5 s of audio that ended in the wake and the 0.5 s after it (so a word whose end the device's detection cut off is still found; #186), while speech to text already listens, so it costs no time (about 20 ms of CPU). `turns.wake_verify: log` (the default) only writes the verdict in the turn log; `enforce` ends a wake it rejects quietly (back to idle, no sound, the row keeps the scores and no audio). Found "hey jarvis" in 25 of 36 synthetic clips with no false hits in 99, so it stays on `log` for now ([docs/config.md](docs/config.md#the-config-directory)). Decision D101, #81. **Live** since Dec 20 2026 20:44 (`sha-da00ff0`); with the 0.5 s after the wake **live** since Dec 23 2026 17:11 (`sha-1c66ea7`, #186; before it the check turned down 7 of 9 real Satellite1 wakes on `log`), a fresh week of verdicts from then. |
| **Integrations (web page)** | Settings > Integrations lists the services set up (type, provider, status checked when the page opens); **Add integration** picks a type (Model, Voice, Home Automation, Maps, Calendar, Photos, Bug reports), then a provider (OpenRouter; ElevenLabs, Fish Audio; Home Assistant; TomTom; Fastmail, Home Assistant calendars; Immich; GitHub), then connects. GitHub holds the token for "report a bug" by voice (`GITHUB_ISSUES_TOKEN`): paste it (with plain steps for a fine-grained token, TaskTask/homespeak only, Issues read and write), Test checks it can create issues there without filing one, the status says Works, Token rejected or Can't create issues, and saving or removing it restarts nothing: the voice engine reads it at each report (live since Dec 26 2026 13:28, `sha-2984e42`; before that it restarted the voice engine) (D125; live since Dec 23 2026 14:25, `sha-0193909`; no token saved yet, so its Test is **not tried against GitHub**). Each has its own page: its keys (write-only, "Saved · never shown"), Test connection, its settings (Home Assistant's address, weather and shopping list, the screens' token; each calendar provider's calendars with spoken name, owner and who may hear it; Immich's albums), what uses it, and Remove (asks first, listing what stops working) | Nothing new is stored: an integration is there when its key or config is, so existing settings show up as they are. Voice and Calendar may have several providers, the rest one; Voice's default is ElevenLabs (it does the listening). A key from the server's environment wins and can't be replaced or removed here. A key change restarts the engines that read it (devices relink). Home Assistant calendars are read over the voice engine's Home Assistant link. Decision D80. |
| **Voice access and Home Assistant (web page)** | Settings > Integrations > Home Assistant: connected or not, its version, how many entities, the address, the token set or not, Test connection. **Choose what voice can use** (`#settings/voice-access`): every Home Assistant entity and device by area, search and kinds (lights, switches, shades, climate, speakers, scenes, sensors, locks and doors), a switch per entity and per device, spoken names ("kitchen lights, ceiling lights"), a "Missing for voice" note for lights, switches and shades in rooms voice already uses that aren't on, and Import from Home Assistant (its "Exposed to Assist" list, ticked and added to the draft, nothing applied until Save) | Writes `voice/entities.yaml` (still the only list; comments kept), checked and kept in the history like any save, and the voice engine takes it between turns with no restart. New Home Assistant entities start off. Locks, garage doors, alarms and door openers keep safe mode whatever is turned on, and say so beside the switch. The agent API can do the same (`api/voice-access`, `agents` scope; not scripts). Decision D69. **Not live** until deployed. |
| **Firmware check (Devices page)** | each device shows the firmware it runs against the newest release for its board: "9a567cc · newer firmware: 1a2b3c4 (Dec 19), 12 commits newer", "up to date", or "not a release build"; the list says "newer firmware available" | The **Update** button, the screens' and the Satellite1's signed pull and the per-device **Updates from Homespeak** switch (D98; the lock was removed, D107, live since Dec 21 2026 21:55 (`sha-2d179cd`)) are deployed since Dec 20 2026 20:44 (`sha-da00ff0`); updates are off on every device and none has been run yet ([plan](docs/plans/firmware-updates.md), #53). CI publishes every main build of the screens (homespeak-hardware, six images) and the Satellite1 as a signed GitHub release (D87, D88); core polls them hourly and keeps only manifests that verify. A screen says its board and version in its hello; the Satellite1 says `board` (protocol 1.3). An offline device shows what it last ran. **Live** since Dec 19 2026 21:35 (`sha-cb19125`). The Firmware box no longer shows "null" lines around Update, and its toggles are spaced apart (#117, live since Dec 21 2026 20:29 (`sha-e8074e1`)). |
| **Agent per device (web page)** | Devices page: pick the agent each voice device answers with, and the default | Same: from the device's next turn. The page shows which devices are connected, over wss:// or ws://, and their firmware. |
| **Agent API (no SSH)** | an agent or script reads, validates and saves voice agents and sets each device's agent over HTTPS on 8780 with its own token | Same checks and history as the page (saves recorded as `api:<name>`); tokens can't touch secrets. [docs/config.md](docs/config.md#api-for-agents-and-scripts), decision D25. |
| **Screen designer** | Devices > a device > Edit pages (`#devices/<id>/screen`): pages grouped by how you reach them (drag the swipe order), Buttons / List / Thermostat / Dashboard / Doorbell camera, each button edited in words (When tapped: turn on and off, open a page, mute), the clock as examples, a preview in the firmware's own theme (click a button in it to edit it), Show on the screen now | The preview is the MIT firmware build from homespeak-hardware. **Not live** until a screen is cut over. A thermostat page can have a button of its own to another page (`nav:`, imported from a hidden `cardThermo`'s `navItem2`, D117, #136): in the server since Dec 22 2026 23:27 (`sha-595932c`), **not tried on a screen**. [docs/screens.md](docs/screens.md). |
| **Custom screens (protocol 1.0)** | pages, taps, lights, covers, climate, sensors, doorbell, mute, screensaver, brightness and the clock, over MQTT | Custom firmware only. An imported screen is `enabled: false`, so the add-on keeps driving it. **Not live**: no MQTT login and no Home Assistant token are configured. Decision D30. |
| **Photo screensaver** | a screen set to Photos (Devices > a device > Edit pages > When idle > Photos) shows family photos from the albums picked under Settings > Integrations > Immich (an Immich server and its own read-only key) after 2 minutes idle, a new one every minute, photos from around today's date in earlier years first, two portraits side by side on a landscape screen, with the time and date bottom left and the weather, the photo's date and place bottom right; a tap goes back to the pages, a swipe left or right shows the next or the previous photo, a voice reply shows over them and the next photo waits | Photos 7:00 to 22:00 (the clock outside those hours); each frame made on the server for the board (up to 48 KB on the 4.3"; it was 20 KB, which made every photo blurry), previews only, never an original; the frames are cached in the data volume (200 MB, 7 days). Needs homespeak-hardware with the photo page (protocol 2, caps `photo`); with older firmware, or with no photos to show, the screen stays on its pages. [How it works and its privacy rules](docs/screens.md#the-photo-screensaver), D71 to D78. **Live** (sha-2872a6e); the sharp frames, the SD card frames and swipe since Dec 20 2026 20:44 (`sha-da00ff0`). After that deploy `nightstand-d1b804` showed a photo a minute (from its card, about 1.4 s each); `nightstand-a884fc` got them live, didn't acknowledge them within 30 s, and its link closed every few minutes. Swipe **not tried on a screen**. A screen that was on the photos when its link dropped (a reboot) goes straight back to them on reconnect instead of its pages and the 2-minute wait again (live since Dec 23 2026 12:42, `sha-3b99d51`; **not tried** on a screen reboot yet; after the server restart at the Dec 23 2026 13:45 deploy, `sha-2349638`, `nightstand-a884fc` relinked in 5 s and was on the photos again, its first photo 91 s later from its card, then one a minute); a hello onto the clock (a server restart) now shows a photo at once, from the card when the screen has one (#164, **live** since Dec 23 2026 14:25, `sha-0193909`: after that server restart `nightstand-a884fc` showed its first photo from its card 1.5 s after it relinked, and `nightstand-d1b804` 1.6 s, then one a minute; a screen reboot **not tried** yet). |
| **Screen density and split home** | Devices > a device > Screen: Density (Comfortable, Compact) and Home layout (Classic, Split clock) | `density:` and `home_layout:` in the screen's file, sent as protocol 2 screen keys 5 and 6 to firmware whose hello caps say `layout` (homespeak-hardware `6520365`); older firmware and 1.0 screens draw as before. Comfortable keeps the 4.3"'s tile size on every panel, compact fits more; the split home puts the clock and up to 4 sensors left and up to 6 tiles right. [docs/screens.md](docs/screens.md#what-a-screen-file-holds). Live since Dec 20 2026 (`sha-c061b10`); of the screens only `nightstand-a884fc` (7-inch, `f645c18`) runs firmware with `layout`; **not tried on a screen** yet. The designer's preview doesn't show them yet. |
| **Screen agent API** | read, validate, dry-run and save screen configs, show a page, send a test ring | Token on 8780, same history backups as agents. A screen save reloads the screen engine only. Optional scope `screens`. **Not live** until cutover (#9). |
| **Home control** | "turn on my lamp", "close the shades", "set the AC to 68", "is the window open?", "turn off the kitchen lights", "which lights are on in here?", "turn off whatever lights are on in the kitchen" | Only what `voice/entities.yaml` lists, one room at a time ("all the lights" gets "which room?"), by room, with names, "my lamp" per device (`mine:` names the device), groups and read-only devices; chosen on the Voice access page (above) or by hand. What voice can see is listed with its state now, and can be narrowed to a room, a kind or a state, so "which lights are on" is one step; several devices in one room can change in one step (all refused if one is unknown, read-only, refused by safe mode, or in another room; #58, D91). **Live** since Dec 19 2026 22:20 (`sha-7136156`); **not yet tried in the room**. |
| **Locks and garage doors (safe mode)** | "is the front door locked?", "lock the front door", "close the garage door" | Status, lock and close only; unlock, open, disarm and "turn off safe mode" are refused by the server before Home Assistant is called. Set only in `entities.yaml`, never by voice. |
| **Questions** | "is the pharmacy open?", "what's six plus nine?", "what time is it?" | Web search (untrusted: nothing in the house changes while a result is in the conversation), general knowledge, time and date; the home's town for local questions. |
| **Weather** | "will it rain tomorrow?", "what's the weather this week?" | Home Assistant's weather entity with a fallback entity, then web search. |
| **Timers and alarms** | "set a pasta timer for 10 minutes", "timer until half past three", "add two minutes to the pasta timer", "wake me at 6:30", "snooze", "cancel all timers" | Several at once, named; ring until stopped ("stop", "OK", talk button); snooze 9 minutes. A ring sounds and shows only on the device it was set on (with its paired screen); "stop the timer", "stop the alarm" or "turn off the kitchen timer" said to any other voice device stops it, every ring elsewhere at once if several, while a bare "stop" only acts on the device it was said to (D104, live since Dec 21 2026 21:55 (`sha-2d179cd`), **not tried in the room**), and +1 min or Snooze is sent from its screen (#88, live since Dec 20 2026 21:33 (`sha-8c1536a`), **not tried in the room**). "How much time is left?" brings the screen's timer view up, a new timer shows on it for a moment, and "close the timer" takes it down (#89, live since Dec 21 2026 15:10 (`sha-0286166`), needs screen firmware with the timer view); said over the timer view the screen shows while a timer runs, it closes the view and never cancels the timer (the bench run of Dec 28 cancelled it; D143, **live** since Dec 28 2026 17:38 (`sha-6a23529`), **not tried in the room**), and with several timers that view shows their cards, not only the last one set (#87, homespeak-hardware, **not live**). "Add a minute", "two more minutes" while a timer rings runs it again for that long, by the server without the model (#90, live since Dec 21 2026 15:10 (`sha-0286166`), **not tried in the room**). On the Satellite1 and the Voice PE the wake word over a ring holds it, so "Hey Jarvis, add a minute" and "Hey Jarvis, snooze" reach it; it used to stop the ring at once (D143: the server since Dec 28 2026 17:38 (`sha-6a23529`); the firmware side in `satellite1-6a23529` and `voice-pe-6a23529`: the Satellite1 runs `satellite1-6a23529` (its hello at the Dec 28 2026 19:22 relink), the Voice PE not yet, **not tried in the room**). While a timer rings, a short request is about the timer: "add a minute" as speech to text hears it over the ring ("add a mint", "at a minute") is the minute, never mint on the shopping list unless the list is named; the alert turn's speech to text gets the timer words as keyterms (that turn only); and a listen that heard nothing (the ring's own notes) no longer uses up the alert turn's 12 utterances (#224, D144, **live** since Dec 28 2026 19:22 (`sha-70c9ee1`), **not tried in the room**). "Add two minutes to the pasta timer" while nothing rings is the `extend_timer` tool, picked by the timer's label or original duration (#90, live since Dec 22 2026 18:56 (`sha-b0f80c2`), eval cases not recorded yet). The Satellite1 and the Voice PE keep their timers and Homespeak's clock in flash, so a timer or alarm set before a power cut still rings after it with Homespeak down, once the device has the time again (SNTP, or its RTC after a software restart; never a guessed time), and a sleep sound doesn't restart (#28, **not live**: in the next firmware update, **not tried in the room**). |
| **Timers and alerts by API** | A screen Homespeak doesn't draw (the NSPanels, once they move over to Homespeak) | Lists the house's timers and rings and sends Stop, Snooze, +1 min and Got it through `GET/POST /api/timers` and `POST /api/events/<id>/ack` (scope `timers`, [config](docs/config.md), #97, live since Dec 21 2026 15:10 (`sha-0286166`); no screen uses it yet). |
| **The doorbell at night** | The doorbell rings at 2 AM | A nightstand (`quiet: always` on its device in devices.yaml) stays dark and keeps a "Front door rang 2:14 AM" chip for the morning; other screens show the doorbell as by day, and a ringing timer waits under it as a chip ([screens](docs/screens.md), #93, D105, live since Dec 21 2026 15:10 (`sha-0286166`), **not tried in the room**; the screens judge the night in the house's time zone, voice.yaml's `timezone: ${TZ:-America/Los_Angeles}` expanded, since Dec 21 2026 15:51 (`sha-177ba0b`, #116; before that their night ran in UTC, 8 hours early)). |
| **Alerts on screens** | An HA automation publishes "High Wind Warning" on MQTT `homespeak/alert` (or posts it to `/api/events`); "got it", "OK", "dismiss the alert"; a BirdNET line on the office frame | Urgent, normal and info text alerts, also from Home Assistant on MQTT `homespeak/alert` with `"show": "card"` and taken down on `homespeak/alert/clear` by `dedupe`, on Homespeak's own MQTT login with no token or rest_command (D141, PR #218, server **live** since Dec 28 2026 00:31 (`sha-6db0d4a`), **not tried** on the live server yet; HA's automations unchanged); in a screen's alert quiet hours a normal one is only a chip there, urgent still takes over (D141); and banners (`show: banner`: a strip over the page for 15 s, no Got it, nothing left after; also published by Home Assistant on MQTT `homespeak/alert` with no token, #189, D130, **live** since Dec 23 2026 23:42 (`sha-1da5cbc`): a test publish on that topic was drawn on `pi-60fbc6` (screenshot, 23:51); Home Assistant publishes its BirdNET and Orca Watch banners there for `pi-60fbc6` since Dec 24 2026 10:43 (item 293, `mqtt.publish` beside the old ImmichFrame steps for a week, #182), a test of each logged as delivered to and shown on `pi-60fbc6` (14:41 and 14:42), no screenshot of them; to every screen with `"to": {"screens": "all"}` or `MQTT_ALERT_TO=all`: the enabled screens out of their alert quiet hours, not a nightstand at night, online, on firmware that draws banners, the rest skipped and counted in one log line; a dark room stays dark (D135, live since Dec 24 2026 16:14 (`sha-a74137f`); only `pi-60fbc6` runs firmware that draws banners so far, so it alone gets one sent to all; a test to all at 16:17 was delivered to `pi-60fbc6` only, the bedroom and the other nightstands skipped as no banner, one offline, not seen on the panel); a screen's alert quiet hours (`alert_quiet`, "Quiet for alerts from ... Until" on the device page (since D141; "No banners from" before), house time, may cross midnight) keep every banner off it, a named one too: the bedroom screen (`nightstand-6cafc0`) none from 20:00 to 07:00, set Dec 24 2026 16:15 (D136, live since Dec 24 2026 16:14 (`sha-a74137f`); a named test banner to `pi-60fbc6` was delivered at 16:15, not seen on the panel); #185, protocol 1.12, server **live** since Dec 23 2026 21:38 (`sha-433fbc7`), the screens draw it from homespeak-hardware 17d59a4, `firmware-38-1`, on the office Pi only so far: paired Dec 23 2026 21:59, a test banner to `pi-60fbc6` was delivered and drawn over its photos (headless screenshot, 22:00); Home Assistant doesn't send any yet), on the screens their `to` names (device IDs or areas), with the source line Homespeak builds ("via Home Assistant"); Got it on any screen, or "got it" said to the voice device, takes it down everywhere; expiry and `DELETE /api/events` too. A token of scope `events` ([events](docs/design/events.md#alerts-built), #92, live since Dec 21 2026 15:10 (`sha-0286166`), an `events` token `agent-alerts` is set and `GET /api/events` answered, **not tried in the room**; the screens draw it from homespeak-hardware 9c9c678). On the Satellite1 and the Voice PE an urgent alert is a red glow on the LED ring until "OK" or the button, the doorbell is a chime and one white sweep (skipped on a `quiet: always` device at night), and a timer's last minute pulses (#95, protocol 1.7, live since Dec 21 2026 15:10 (`sha-0286166`), **not tried in the room**). |
| **Reminders** | "remind me to take out the bins at 7 pm", "move that to 8", "what reminders do I have?" | Kept on the server per device; a chime and the reminder in the agent's words. |
| **Shopping list** | "add milk to the shopping list", "do we need coffee?", "I got the milk" | A Home Assistant to-do list. |
| **Calendar** | "what's on tomorrow?", "what's next?", "what's on this week?", "what's on my work calendar?" | Read-only over CalDAV, for the calendars named in voice.yaml; event text is untrusted. "This week" names only the notable events (one-offs and all-day ones) and sums up the routine, repeating ones in a phrase, or says it's a quiet week (#32, D132; **live** since Dec 24 2026 14:32 (`sha-64dda4f`), **not tried** on the live server yet). Each calendar can be private (`access: owner` with an `owner:`), for any recognised person (`known`), for anyone (the default without an owner) or off: a private one is read only when its owner is present, recognised by voice on a nightstand or signed in on the web page in that browser (D44, D45, D64, [docs/config.md](docs/config.md#calendars)); otherwise it isn't fetched and the answer says it is private. The briefing follows the same rule. Access levels **not live** until deployed, and **not set** on the house's calendars yet (all still `anyone`). |
| **Travel times and route maps** | "how long will it take to get to Maple Middle School?", "what's my drive to work like?", "when do I need to leave for the soccer game Saturday?" | Live traffic from a routing provider (TomTom first; `travel:` in voice.yaml, key `TOMTOM_API_KEY`), from home's exact location (from Home Assistant, kept inside the tool: never in the prompt, logs or turn log); named places in config, anything else searched near home, a calendar event's location with its start as the arrival time. It names the place it found and never guesses: no key, no route or the provider down is said as such (never web search). Route maps (like recipes and replies) pop up on the screen paired with the activating voice device (`devices.yaml` `screen:`, or the device itself if `voice` + `display`) for 75 s or until tapped; devices without a screen (like `voice-mac` or typed web chat) answer without pushing to another screen. nightstand-voice #30. Live since Dec 16 2026 (`sha-5d66a90`). |
| **Send to a phone** | "send that to my phone", "send me the recipe", "text me the directions", "send the shopping list to Sam" | The latest answer, route, recipe or list from the conversation (kept on the server for 30 minutes; the model doesn't rewrite it) as a notification through the phone's Home Assistant companion app (`notify.mobile_app_*`). A route opens in Apple Maps (iOS) or Google Maps (Android) when tapped; long text is split into at most three notifications. Whose phone: a name said, else who is talking (speaker recognition, below, once they've enrolled), else the device's owner or the only person in `phones:` (voice.yaml, [docs/config.md](docs/config.md)); otherwise it asks "whose phone?". Nothing recent to send is said as such. Decision D35. Live since Dec 16 2026 (`sha-cd1ff1d`, `phones:` for the owner's iPhone): checked by text with rocky, an answer pushed at 12:44:29 and a route with its Apple Maps link at 12:44:42 (HA's `notify` calls seen); **not tried in the room**. |
| **Send to a car** | "send that to the Rivian", "send it to my car", "send Riverside Park to the truck", "put the soccer game in the car" | The latest route's destination (or a place said, or a calendar event's location, found the way travel finds places) to the car's navigation, always as the coordinates of the place it named aloud, **through Rivian's own API, directly** (decision D49, D109; never through Home Assistant, D42). Each car has its own login, signed in with two-factor from the page's API and kept **sealed** (AES-256-GCM) in the secrets store; the password is never kept. **Each car's `dry_run` is on until the owner turns it off for that car**: it logs what it would send and says it's in test mode, and nothing reaches the car. Provider-neutral (`voice/cars/`; Rivian only so far, Tesla is #124). Which car: one named, the only car, the car of who is talking (speaker recognition, below, through `drivers:`), else it asks. No recent place: it asks where to; a car not signed in, a refusal or no answer is said as such. `cars:` in voice.yaml ([docs/config.md](docs/config.md)); the sign-in and the API it uses in [docs/rivian.md](docs/rivian.md). The Rivian client is **built Dec 21 2026 and tested on recorded fixtures only: never run against Rivian**; the sign-in form on the page, the owner's sign-in and the first real send are #123. The earlier Home Assistant path was deployed in dry run Dec 16 2026 (`sha-2ea59b8`) and is removed. Deployed Dec 22 2026 18:56 (`sha-b0f80c2`) with no car signed in, so **inert**; **not tried in the room**. |
| **Who is talking (speaker recognition)** | "learn my voice", "learn my voice, I'm Sam", then three sentences to repeat; "who am I?"; then "send that to my phone" or "send it to my car" goes to whoever said it | Local, on the server's CPU: 3D-Speaker's CAM++ through sherpa-onnx (in the image, ~10 ms per second of speech, ~95 MB once loaded). At the end of each thing said, while the model thinks, the speech is matched against the enrolled voiceprints; a clear match (score ≥ 0.55, 0.1 above anyone else) picks whose phone or car "my" means, anything less asks as before. **Does nothing until someone enrolls.** Enroll by voice on a device ("never mind" stops it) or on the page (Settings > Voices: three recordings), delete there or with `homespeak speakers delete`. Voiceprints (numbers, never audio) only in `data/voice/speakers.json`; the turns page shows who spoke and the score. **Never for security**: locks, garage doors, alarms, doors and safe mode never read it ([AGENTS.md](AGENTS.md)). Synthetic-voice eval in CI (`homespeak speakers eval`: 16/16 named, no stranger named). `speakers:` in voice.yaml; enrolling, tuning and deleting: [docs/speakers.md](docs/speakers.md). Decision D37, nightstand-voice #14. **Deployed, inert** since Dec 16 2026 14:19 (`sha-925f51e`): checked on the server, the Voices panel says nobody is enrolled (`available: true`, `active: false`), a typed turn answered, the turns page has the Who column (empty); **nobody enrolled yet** (needs the owner in person, [docs/speakers.md](docs/speakers.md#enrolling-in-person)), **not tried in the room**. |
| **Outside tools (MCP)** | whatever an added server offers, e.g. "find me a pancake recipe" from a recipe server; "add eggs to my list there", then "yes" | Remote MCP servers over streamable HTTP only (no stdio, no SSE-only), added under Settings > MCP servers or `mcp: servers:` in voice.yaml, each with an allow list of tools per agent; the token is write-only, in the secrets store, bound to the URL it was entered for. Only people the house knows use them (a recognised voice or a signed-in person in people.yaml, never a guest or an unknown voice), and nothing is sent to the server otherwise. Answers are untrusted like web results: nothing that changes the house runs in the same exchange, nothing read from a private calendar, the web or another server is sent to a server, and an answer is the asking person's only (withheld from the follow-up history, like a private calendar). Read-only to start: a tool the server doesn't mark read-only is offered only when named under `writes:`, and each call asks for a spoken yes from the same person (#84, D113, [docs/config.md](docs/config.md#mcp-servers)). Deployed Dec 22 2026 18:56 (`sha-b0f80c2`) but **inert**: no server added yet, eval cases not recorded yet. |
| **Briefing** | "good morning", "brief me" | Weather and the first event, only when asked. |
| **Music** | "play Norah Jones on the kitchen speaker", "pause the music", "move the music here", "stop the music on the office satellite" | Home Assistant speakers listed in entities.yaml, through Music Assistant. "Stop the music", "pause" or "skip" with no speaker named act only on the device they are said to (its own music, or its room's speaker; "No music is playing here" otherwise), never another room's; a bare "stop" stops only this device's music or sleep sound (D120). In the server since Dec 23 2026 10:01 (`sha-056bd14`, `/healthz` says protocol 1.9); music on Homespeak's own devices waits for the Music Assistant client; **not tried in the room**. |
| **Good night** | "good night" | The routine in voice.yaml: lights off, shades closed, the usual sleep sound; it can only turn off, close and lock. |
| **Sleep sounds and sleep timer** | "play rain for an hour", "volume 3", "stop the rain in 30 minutes" | Ocean, rain, surf, fan, brown and pink noise, played on the device; fades out. Speech to text is biased toward the sounds' names so "ocean noise" isn't misheard (D97): live since Dec 20 2026 (`sha-93d559e`; the live Scribe session gets the 13 sound names), **not tried in the room**. A downloaded sound is checked against its full SHA-256 and fetched only from the server the device is linked to, on plain ws:// too (protocol 1.8, #26; the server's side live since Dec 22 2026 18:56 (`sha-b0f80c2`, `/healthz` says 1.8); the Satellite1 runs it since `satellite1-056bd14`, seen at the Dec 23 2026 10:01 relink; the Voice PE **not flashed**). Starting a sound is the answer: "play white noise" or "ocean sounds" starts it with nothing said, and the turn ends with no follow-up window, so the device goes back to idle (#143). A sound that can't play is still answered, a request that also does something else is answered as before, and a bare "stop" still stops the sound on that device at once. A device starts at level 6 (−8 dB), so a sound plays about as loud as a reply; at the old level 3 (−20 dB) the ocean was 13 dB under the speech, measured Dec 22 (#144, D121). **Live** since Dec 23 2026 10:01 (`sha-056bd14`); the Satellite1 runs `satellite1-056bd14` (level 6); **not tried in the room**. |
| **Quick translations** | "how do you say where is the train station in Spanish?", "translate good morning to French", "what's thank you in Japanese?", "what does gracias mean?" | One word or a sentence or two (#36, option 1): the model translates (through OpenRouter, as always) and `say_translation` speaks the translated line in that language, in its own ElevenLabs request with the language set (the agent's own model if it speaks that language, else Flash v2.5, else Eleven v4 Turbo; a Fish voice hands the line to its ElevenLabs fallback), and the reply on the paired screen shows both languages ("Spanish: ¿Dónde está la estación de tren? — “Where is the train station?”"), with the romanization for a language the screen's Latin font can't draw. No interpreter mode and no language detection of what you say. **Live** since Dec 22 2026 18:56 (`sha-b0f80c2`), **not tried in the room**, eval cases (`translate.yaml`) not recorded yet (G1). |
| **Recipes and instructions on the screen** | "show me a recipe for chili", then "close" | A recipe card (ingredients, steps) or a long answer stays on the paired screen until closed. |
| **Ending the conversation** | "stop listening", "never mind", "that's all" | Ends at once, silently, matched by the server before the model. |
| **Report a bug** | "report a bug", "file a bug", "that was wrong, report it", "report a bug: it played the wrong sound" | Files a GitHub issue on TaskTask/homespeak about the turn before on that device and says "Filed bug 150." (#160, D123). Matched by the server before the model. The public issue has no transcripts, spoken description, tool results or audio by default (`bug_reports: transcripts: private`): the device, room, firmware, server build, time, status, the kind of error, tool names and timings, cost and the log calls' format strings; the full detail stays on the Conversations page, where the report turn links the issue. At most 4 an hour; the same turn twice within 5 minutes is one issue. Needs `GITHUB_ISSUES_TOKEN`, set under Settings > Integrations > GitHub ([config](docs/config.md#bug-reports-by-voice)); without it the device says "Bug reports aren't set up yet. Add GitHub under Settings, Integrations." In the server since Dec 23 2026 12:42 (`sha-3b99d51`) but **off** until the token is pasted under Settings > Integrations > GitHub (live since Dec 23 2026 14:25, `sha-0193909`); **not tried in the room**. |
| **Follow-up** | just say the next thing within 5 s | The mic closes by 10 s after a reply unless words were heard. The window starts after the reply's tail: for 0.5 s after the reply has played by the server's clock, the mic is not heard, and the audio kept from before the words never holds the reply (#142: on Dec 22 the Satellite1 heard its own "...all night" over the ocean as "All noise"; **live** since Dec 23 2026 10:01, `sha-056bd14`). The Satellite1 also keeps none of its own speech or cues, nor 0.4 s after them, in the idle pre-roll it sends with a wake (in `satellite1-056bd14`, which it runs at the Dec 23 2026 10:01 relink; **not tried in the room**). Only the newest request is acted on: a tool call from an earlier one isn't run again (#71, live since Dec 22 2026 18:56 (`sha-b0f80c2`), eval case not recorded yet). |
| **"Didn't catch that" cue** | "hey jarvis", then something it hears but can't make out | Two soft falling notes when a turn opened by the wake word or a tap heard words but got no reply and no action, at the device's wake sound volume (its night volume at night, none when that is off). A follow-up, and a wake with no words, stay silent (#70, D108, live since Dec 22 2026 18:56 (`sha-b0f80c2`), **not tried in the room**). Words the speech to text was unsure of ("Tap for sound" over the ocean sound) get a short question instead, "Stop the sound?", in a turn opened by the wake word or a tap (D138, item 264, live since Dec 27 2026 18:52 (`sha-70caa6a`), **not tried in the room**). |
| **Requests that take several steps** | "what's on tomorrow and how long to drive there?" | The model can call tools for up to 5 rounds per request, on both the standard (chain) and realtime brains. The last round has tools off and tells the model it has no steps left, so it always ends with an answer (what it found and what it could not finish); if it still says nothing, a fixed line is said ("Sorry, that took more steps than I can do at once...", #56, D89). Tools that only read (the house's state, weather, calendar, travel times, the web, lists, the clock) asked in the same round run at once; anything that changes something runs alone, in the order asked, after the reads before it (#57, D90). A tool round still running after a second gets one cue per request, never over the answer: "One moment." in the agent's voice on the standard brain (only if the model said nothing before the tools), a soft two-note earcon on the realtime brain, and "One moment…" plus the earcon on the Talk page (#59, D92). **Live** since Dec 19 2026 22:20 (`sha-7136156`); **not yet tried in the room**. The same one cue now also comes when nothing is said 2 s after the end of speech, whatever the wait is (a recipe the model is still writing out, a slow model), so a reply that takes longer than the 2.5 s budget is never silent, and one whose first words come sooner never hears it. At night the cue is a soft two-note chime at the device's night wake sound volume, or nothing if that is 0, instead of the spoken line; the paired screen stays on "thinking" until the answer itself plays (#31, D115, live since Dec 22 2026 18:56 (`sha-b0f80c2`), **not tried in the room**). |
| **How replies sound** | (every spoken reply on the standard brain); Agents page > Voice model: Eleven v4 Turbo, Eleven v4; Agents page > Voice (ElevenLabs): "How this voice sounds", Stability, Similarity, Style, "Audio tags" | A reply is spoken in a few longer requests rather than one per sentence: the first sentence at once, then what the model wrote while it played, each with the words around it (ElevenLabs `previous_text` and `next_text`) so the intonation runs on, fetched ahead of playback and sent in whole frames (no more short silences padded into the middle of words). Measured with `tools/tts_gaps.py`: first audio 369 to 304 ms on Flash v2.5, 383 to 276 ms on v4 Turbo (D93). Eleven v4 Turbo (real time, audio tags) and Eleven v4 (best quality, not real time) are in the voice model list; Turbo v2.5 is marked deprecated (D94). Picking an ElevenLabs voice fills in its own description, which the agent is told after its persona; stability, similarity and style can be set per agent (blank: the voice's own saved settings, which ElevenLabs uses when none is sent; setting one sends the voice's saved values for the rest, and Eleven v4 takes stability and similarity only; D95). With "Audio tags" on an Eleven v3 or v4 model, the agent may add one tag like [laughs] or [sighs] to a reply now and then; tags are performed by the voice and taken out of what screens show, the history and the turn log, and out of what any other voice says (D96). Live since Dec 20 2026 (`sha-93d559e`): the default agent (Rachel) is on Eleven v4 Turbo, and a two-request reply from the server took 279 ms, then 186 ms, to first audio; the others stay on Flash. **Not heard in the room**. |
| **Mute from the screen** | the Mute tile on a paired screen | `mute.set` (protocol 1.1). |
| **Private links (TLS)** | (how everything connects) | wss:// and https:// on 8766 with the server's own certificate pinned on each client; plain ws:// is off (since Dec 14 2026: 8765 serves only /healthz, sounds and the certificate). The web page on 8780 uses the same certificate. |
| **Link takeovers (Devices page)** | (how everything connects) | A new link for a device closes its open one. From the address the open link came from that is the device back after a restart and is only logged; from another address (two devices with one token, or someone else holding it) the log warns, and for an hour the device's status says "Needs attention: another connection is using its voice link" with the addresses under Hardware & history. A device may open 6 links a minute; more get HTTP 429 until a minute has passed (counted there as held back), so two devices on one token can't swap the link every few seconds. The closed link gets close code 4005 ([protocol](docs/protocol.md)). Decision D114, #24. Voice links only, not screens. **Live** since Dec 22 2026 18:56 (`sha-b0f80c2`); no takeover seen yet. |
| **Clients** | the laptop client (`voice-laptop`), the Mac menu bar app ([clients/macos](clients/macos/README.md)) | Stand-ins for the voice board; each its own device with its own token. The Satellite1 ([esphome](esphome/README.md)) has been paired and used in the room on Ryan's dev kit since Dec 20 2026: wake word, turns and replies. Its fixes for quiet mic audio and broken-up replies (the mic boosted x4 with a limiter, reply audio sent up to 1.5 s ahead, Wi-Fi modem sleep off) and its health in the hello are merged; the dev kit runs `32bffb6` (the boost, the health, a 2 s reply lead) and its health shows on the Devices page since Dec 20 2026 20:44 (`sha-da00ff0`); the 1.5 s lead and the pre-roll are **not flashed**, and none of it is **tried in the room** (Planned). |

The realtime brains (gemini-live, gpt-live, eleven-rt) are built but OpenRouter refuses them for this account.

## Planned

Homespeak issues: [all open](https://github.com/TaskTask/homespeak/issues). New ideas and bugs go there too. As of
Dec 17 2026:

- Verify the nightly backup covers the server's config and data
- A DNS name for the voice host
- Run the text evals from the agent page on save
- Phase 2.5: screen protocol 2 (live on voice_dev; left: the bedroom and the lab wall; [plan](docs/screen-protocol-2.md))
- Voice board firmware: play the wake sound from `config.wake_sound` (added Dec 18 2026)
- The Raspberry Pi screen (item 279, #177 to #183, [plan](docs/plans/2026-12-23-raspberry-pi-display.md)): the frame Pi
  (hass-hub-01) off ImmichFrame onto Homespeak as a screen, the firmware's UI built natively for Linux
  (homespeak-hardware `src/linux`); the server's board `rpi-hdmi-1024x600` (#178) in this repo; the Home Assistant
  notifications the frame shows moved onto Homespeak (#180) before the cutover (#181) (added Dec 23 2026). **Cut over**
  Dec 23 2026 22:02 at Ryan's word: the app owns the panel as `pi-60fbc6` (firmware-38-1), ImmichFrame and the desktop
  are off (disabled, purge after a week, #182), and the photos, the clock, the Office pages and a test banner were
  checked on the panel. Home Assistant's BirdNET and Orca Watch banners go to it by MQTT (`homespeak/alert`) beside
  the old ImmichFrame steps since Dec 24 2026 (item 293, the dual run, #180). Left: a reboot of the Pi, and the
  one-week check (Dec 30), when the ImmichFrame steps go
- Firmware updates from the Devices page (#53, [plan](docs/plans/firmware-updates.md)): the read-only check is live
  (steps 1 and 2). The Update button, the screens and the Satellite1 pulling the signed image over their pinned
  link, the per-device lock and Ryan's approval are live since Dec 20 2026 (`sha-da00ff0`, steps 3 to 5, D98; updates
  off on every device). The rollout, spare screen first
  (step 6), is not (added Dec 20 2026). A whole-API token can start an update too (#195, D133): **live** since Dec 24
  2026 15:28 (`sha-7607603`), not used yet. A whole-API token can turn a device's Updates from Homespeak on or off
  (`PUT /api/firmware/settings`, D133 amended Dec 28 2026), also after a move to other hardware turned them off
  (#220): **live** since Dec 28 2026 10:59 (`sha-e714da5`), not used yet
- A typed command into a device's voice session by API (#196, D134): `POST /api/devices/<id>/say {"text"}` runs one
  exchange there as if it were said (its agent and conversation, the reply spoken and shown on the device; 409 when
  offline, muted or in a conversation), for a person on the page or a whole-API token only. **Live** since Dec 24 2026
  15:28 (`sha-7607603`), with the review fixes holding it to D134 (#198) live since Dec 24 2026 16:36 (`sha-d225a50`);
  **not tried** on the live server yet
- The settings by API (#208, D137): a whole-API token (no `:scope`) can use everything under `/api/settings/`
  (Integrations' save and test, the secrets write-only, `API_TOKENS` too, people, voiceprints, MCP servers, cars) and
  set the photo server and key; a scoped token still can't. **Live** since Dec 26 2026 14:33 (`sha-105bad3`), not used
  by a token yet
- The FutureProofHomes Satellite1 as a voice device ([esphome/README.md](esphome/README.md)): firmware built in CI
  (pairing with a spoken code, the pin built in, wake words on the device, timers, the chime, sleep sounds, the LED
  ring); on Ryan's dev kit since Dec 20 2026 and being tuned in the room: the mic boosted x4 with a limiter (speech
  to text misheard its quiet audio), its health (Wi-Fi signal and access point, last restart, uptime, memory) in its
  hello and on the Devices page, reply audio sent up to 1.5 s ahead so a short Wi-Fi stall doesn't break it up
  (kept within the 96 frames the device's link queues), and Wi-Fi modem sleep off (it held every packet to the
  next beacon, about 100 ms) (the dev kit runs `satellite1-7c8fb2b`, seen at the Dec 23 2026 15:53 relink; health on the Devices page live since
  Dec 20 2026; the 1.5 s lead **not tried in the room**). Health while linked (protocol 1.10 `diag`, every 10 minutes
  and 5 s after a sleep sound starts or stops or a sound download ends, with `heap_largest`) and the sound state in
  the log ("sound at hello", each `sound.state` change) (#166, #137): server **live** since Dec 23 2026 15:00
  (`sha-67e294c`); the device side, with #174 (the link tried again forever; a failed mDNS lookup goes back to the
  known address), is on the dev kit (`satellite1-7c8fb2b`, relinked 2 s after the Dec 23 2026 15:53 server restart). Why a
  link ended (protocol 1.13 `diag.drop`: the client's error, internal RAM then and what was going on;
  `diag.heap_min_during`), with sends on their own task so a slow socket doesn't drop the link (#203): server **live**
  since Dec 24 2026 20:09 (`sha-4bbd1af`), the Satellite1 on `satellite1-4bbd1af` (its hello at that relink); no drop
  seen since. A turn the device ends while its reply plays says why (#204: the server logs "the device
  ended turn N (cancelled, stop_word)" and the saved turn row gets the reason; protocol 1.14 `turn_end.by`, optional):
  server **live** since Dec 24 2026 20:59 (`sha-32df343`); the Satellite1's `by` is not on the board yet. A Scribe commit
  that ends in a cut-off word ("S-") carries on into the next instead of ending the words (#206): server **live** since
  Dec 26 2026 13:28 (`sha-2984e42`); the stop word listening while the Satellite1 thinks (#206) is firmware, not on
  the board yet (it runs `satellite1-0c75c11`, which has the 0.85 stop-word cutoff over music, #205). Saving the GitHub
  token under Settings > Integrations restarts nothing (#207, D125): **live** since the same deploy. Wi-Fi's and
  lwIP's buffers and the mixer's and resamplers' task stacks in PSRAM (#166: music starting as a sleep sound stopped took internal
  RAM's low point to 1 kB on Dec 26 2026; #211): firmware, on the Satellite1 (`satellite1-9f4ecc6`, its hello at the
  Dec 26 2026 21:59 relink). The wake word's end heard as a
  word (Piper's "Hey Jarvis" as "Yes." or "This." when the speaker paused) listens again on the same audio, and
  "resume" while the music plays says it is already playing (#209): server **live** since Dec 26 2026 14:33
  (`sha-105bad3`). Where the words started is now taken from Scribe's word timings (`include_timestamps`, up to 0.3 s
  wait after the commit), not the energy VAD, which never saw quiet in a room above -50 dB, with the wake word's tail
  at 0.45 s of audio (#212): server **live** since Dec 26 2026 21:59 (`sha-8677839`), **not tried** in the room yet.
  A request the speech to text was unsure of ("stop the sound" heard as "Tap for sound" over the ocean sound, Dec 27
  2026) gets a short question ("Stop the sound?") instead of silence: every Scribe session asks for each word's
  logprob, the server log has each commit's scores (not its words), the turn row keeps them (`hearing`), and words
  under -1.0, or a mean under -0.7 (`unsure_word_logprob`, `unsure_mean_logprob`), go to the model with a note. A
  command word heard surely inside the wake word's time ("Stop." then "the sound") is kept as the request's start
  (D138, item 264): server **live** since Dec 27 2026 18:52 (`sha-70caa6a`; Rocky's live persona has the new line
  too), **not tried** in the room; the evals were re-recorded for it on Dec 27 2026
  (366/366 for both agents).
  The second listen starts again just after the wake word's end (its word timings plus 0.25 s) and hears again what
  the first Scribe session read past its commit, so a request said after a pause keeps its first sound ("stop" had
  come back as "Top", D139, item 264): server **live** since Dec 27 2026 19:46 (`sha-2c37dca`), **not tried** in the room.
  The Satellite1 and Voice PE firmware hushes the sleep sound from the wake until the turn ends (it was ducked 18 dB
  only from turn_start, and "stop the sound" over the ocean still came back as "Top for sound"), and brings it back
  unless the turn stopped it (D140, item 264): **not live**.
  The note goes only into a turn opened by the wake word, a tap or the web page's mic, never a follow-up window or an
  alert's open mic
- Music on Homespeak's own devices ([plan](docs/plans/2026-12-22-music-on-every-device.md), D120): one Music
  Assistant player per device with a speaker, protocol 1.9 (`caps.media`, `media.*`), the format picked per device
  (FLAC 48 kHz, MP3 320 on a weak link), the stream passed on under Homespeak's own origin, music and sleep sounds
  replacing each other, "good night" stopping it. The server side is built and tested against a fake Music
  Assistant; the Music Assistant client (each device a Sendspin player, D131) is built and checked live against the
  house's Music Assistant 2.10 with a stand-in device (Dec 23 2026), and **live** since Dec 24 2026 00:15
  (`sha-8f04fbf`, `MUSIC_ASSISTANT_URL` and `MUSIC_ASSISTANT_TOKEN` in the deploy): the Satellite1's Sendspin player
  connected at its relink and Music Assistant made its universal player 16 s later. On Music Assistant 2.11 the
  player is found by its native Sendspin player and the voice server stops at once (#199): **live** since Dec 24 2026
  16:36 (`sha-d225a50`), the Satellite1's player found at its relink. From the typed run on the Satellite1 (#201):
  a skip on a radio station or past the end of the queue says it can't skip, "turn it down" stops at 1 and "turn
  it up" at 10, and a genre ("play some jazz") plays a playlist before an album, a track or a station: **live**
  since Dec 24 2026 17:35 (`sha-5c45568`), **not tried** on the device yet. A skip no longer stops after
  15 s (#192: a new stream while music plays is `media.stop` then `media.play`; media state logged at INFO): server
  **live** since Dec 24 2026 01:03 (`sha-1373f97`); its firmware half is not on the board yet. A skip plays the next
  track (#194: no `media.stop` before the new `media.play`, the old stream kept 1 s so the player stops it itself; the
  firmware retries a URL its player dropped): server **live** since Dec 24 2026 14:32 (`sha-64dda4f`), and the Satellite1
  runs `satellite1-64dda4f` (its hello at that relink); **not tried** with real music yet. A play at volume 0 turns it
  up and says so, the floor's words are fixed, every music command is `music_control`, and a Satellite1 is called by
  its own name (#202): **live** since Dec 24 2026 20:09 (`sha-4bbd1af`). The Satellite1's side is built and host-tested (caps.media, `media.*` on its HTTP media player, the
  music's own volume and duck): the Satellite1 runs `satellite1-056bd14` and offers its music player (FLAC 48 kHz)
  at the Dec 23 2026 10:01 relink, with the server side live since then (`sha-056bd14`). Left: a test in the room
  with real music, then the Mac app, Voice PE and laptop (added Dec 22 2026)
- The Home Assistant Voice PE as a voice device (#29, [esphome/README-voice-pe.md](esphome/README-voice-pe.md),
  [plan](docs/plans/voice-pe.md)): Nabu Casa's config pinned to 26.11.0 with our component, 16 MB and 8 MB builds in
  CI beside the Satellite1; not yet flashed or tried on the hardware (added Dec 20 2026)
- Saying the request straight after the wake word: pre-roll, the wake word cut from speech to text (#82, added Dec 20
  2026; live since Dec 20 2026, `sha-da00ff0`; the Satellite1 runs it since `satellite1-14d196a`, seen Dec 22 2026 23:27)
- A second check of the wake word on the server, sherpa-onnx, scores only for a rejected wake (#81, added Dec 20 2026;
  live in log-only mode since Dec 20 2026, `sha-da00ff0`; enforcing waits for a week of real wakes)
- Picking the nearest device by speech over noise when several hear a wake (#83 step 2, added Dec 20 2026;
  [plan](docs/plans/2026-12-20-wake-continue-arbitration.md); live since Dec 20 2026, `sha-da00ff0`)
- "Report a bug" by voice (#160, D123): built and tested against a fake GitHub; in the server since Dec 23 2026 12:42 (`sha-3b99d51`); needs its token (`GITHUB_ISSUES_TOKEN`), to be pasted under Settings > Integrations > GitHub (D125, live since Dec 23 2026 14:25, `sha-0193909`) (added Dec 23 2026)
- Built-in screens: timers and alarms full screen and as chips, ringing views, takeover priorities, the doorbell and
  text alerts (#87 to #97, [design](docs/ux/2026-12-20-screen-builtins.md), D103 to D106; added Dec 20 2026)

The voice assistant's own issues moved here from nightstand-voice on Dec 17 2026 (#1; nightstand-voice is archived
and its issue links redirect): [voice-assistant issues](https://github.com/TaskTask/homespeak/issues?q=is%3Aopen+label%3Avoice-assistant).
Old number to new (the old numbers are nightstand-voice's, written `archive#N` here so they can't be mistaken for
this repo's): archive#1 to archive#4 are #6 to #9, archive#6 to archive#26 are #10 to #30, archive#28 to archive#34
are #31 to #37 (so archive#30, travel times, is #33). Elsewhere in this README "nightstand-voice #N" is an old number.
Reminders, recipes (looked up on the web, step by step), timer countdowns on the screen, the morning brief, sleep
timer, music, safe mode with a real lock, weather, calendar, shopping list (each built, open until tried in the room:
#6 to #15); a custom wake word (#16); sleep sounds when the server is down (#17); speaker ID (#18: deployed Dec 16,
inert, open until the owner enrolls and it is tried in the room); a greeting when the room comes alive (#20); ultrasound
presence (#21); the Mac app (#22); every client on wss:// and ws:// off (#23); protocol
versions (#25); XIAO OTA secrets (#27); Home
Assistant voice devices on our backend (#29); MiciMike boards (#30);
travel times and route maps (#33); offline-first voice (#34); local speech-to-text (#37);
the car sign-in form, the owner's Rivian sign-in and the first real send (#123); send to a Tesla (#124).

## Roadmap

The owner's feature list (Dec 2026), mapped to the plan's phases. Phase 1 is this repo today. Providers per domain and the
build order for people, permissions, events and content types: [docs/roadmap.md](docs/roadmap.md).

| Feature | Where it lands |
|---|---|
| Agents edited on a web page, an agent per device | **Phase 1: done** (Agents and Devices pages) |
| Talk to an agent from the web page, typed or by voice (tap to talk, live words, ends when you stop) | **Done** (Talk page, Dec 14 2026; tap to talk Dec 17 2026) |
| The Homespeak icon (web page, app icon, homespeak.app) | **Done** (`brand/`, decision D28) |
| Standalone container | **Phase 1: done** (one image, three processes, a compose file) |
| Display only, voice only, voice and display: one device record with capabilities | **Phase 1: the model** (`devices.yaml` capabilities); display devices are driven from phase 2. Capabilities from what each device says (#159): what a device last said kept in `data/devices/caps.json` and the page hiding what a screen can't do (phase 2, #169), the `off:` switch and music offering the nearest device that can (phase 3, #171), the hello's `caps.screen`, `caps.ota` and `caps.timers` (protocol 1.11) and the CrowPanel's on/off backlight (phase 4, #172), the editor previewing an unknown board at the nearest size it reported (phase 5, #173): **live** since Dec 23 2026 15:00 (`sha-67e294c`); `/api/devices` gives 22 capabilities for each of the five devices, the screens' from their protocol 2 hellos; the Satellite1's audio ones unknown (not linked at that deploy) |
| Our custom-firmware screens (pages, doorbell, data pages, the WASM preview) | **Live on `voice_dev`** over protocol 2 (#7, #9, #10); the other screens are still on the add-on. Data pages with Home Assistant-style templates and recorder sparklines (the lab wall's pages): **not live** |
| Screen protocol 2: a page's layout sent once and cached, then small state deltas (CBOR) on the screen's wss link instead of whole pages over MQTT; about 95 % less traffic, and no page rebuild per update | Phase 2.5: **live on voice_dev** since 2026-12-16, the other screens on 1.0 (#10, [docs/screen-protocol-2.md](docs/screen-protocol-2.md)); `protocol: 2` per screen, off for every screen; 1.0 removed in phase 5 |
| Device sensors (light, temperature and humidity, mmWave presence) reported to Home Assistant; devices, firmware updates and health in HA | Phase 3. Devices with Connected, Wi-Fi signal, Firmware, Last restart and a screen's Page by MQTT discovery from the server: **live** since Dec 23 2026 15:53 (`sha-7c8fb2b`; #75, D124; `HA_MQTT=on`, broker login `homespeak`): six devices in Home Assistant. A protocol 2 screen takes over its old panel's entities, with their history and entity IDs, once its file names the panel (`ha_legacy_panel:`, D127, #176): **live** since Dec 23 2026 16:29 (`sha-2e1b00c`), set on `nightstand-d1b804` (`voice_dev`) and `nightstand-fea44c` (`homelab_display`), whose `sensor.<panel>_firmware` moved to the Homespeak device with its history at 16:30; the other screens' old entities are not taken over. Illuminance (lx), Backlight (%) and a live Wi-Fi signal from a protocol 2 screen's `sensor` message (`[40, kind, value]`, #163, D142), with a dead band in the publisher, and the old panel's Illuminance and Backlight entities taken over: server **live** since Dec 28 2026 10:59 (`sha-e714da5`); no new entity in Home Assistant yet, since the firmware that sends them, homespeak-hardware #19, is on no screen yet (`sensor.voice_dev_backlight` and `sensor.homelab_display_backlight` still unavailable); OTA with update entities later |
| Home Assistant add-on | Phase 4 (after 4 weeks on the app with no rollback) |
| Display boards beyond our ESP32-P4: Cheap Yellow Display (ESP32), Raspberry Pi | Phase 5 with protocol 2 (from phase 2.5) and screen classes, then per board. The Raspberry Pi is first, as a native Linux build of the screen firmware, not a browser kiosk (item 279, #177, D128): the office frame runs it since Dec 23 2026 22:02 |
| Calendar and mail from Google, Outlook and Fastmail as pluggable sources | Later: the calendar is a source behind `cal/` (Fastmail over CalDAV today), per person with [people](docs/design/people.md); mail is new; mail only for its owner, recognised as the speaker, and each calendar at an access level (D44, D45, [permissions](docs/design/permissions.md)) |
| Weather | **Today** (Home Assistant's weather entity); other providers later behind the same tool |
| Home Assistant control: switches, lights, climate, covers, locks (safe mode), scenes | **Today**; automations (run, turn on and off) later, behind the same entity list |
| Speech to text and text to speech, cloud and local; real-time streaming models | Cloud today (ElevenLabs, Fish Audio; realtime brains built, waiting on OpenRouter); local engines later as `speech/` vendors |
| Doorbell: an alert and sound when pushed, the camera's live image on the screen | Phase 2 (the add-on's doorbell page moves in, from the owner's own `doorbell.py`); dark on a nightstand at night with a morning chip is built (What it can do, #93); the doorbell as an event with a chime on voice devices, live audio, then two-way talk, later |
| Alerts and notices: on-screen pop-ups with an icon and text, sent by a Home Assistant notify action to one screen or all (weather warnings, camera motion, whale alerts, calendar reminders) | Text alerts are built (What it can do, #92). Still planned as [events](docs/design/events.md): the rules (which screen, sound or not), quiet hours and night, sounds, 1.0 screens, and the other kinds (doorbell, camera, calendar) |
| Photo screensaver from Immich, Google Photos or OneDrive, with time, date, weather and the photo's date and place | **Built** Dec 18 2026 with Immich (see What it can do; `photos/` `PhotoSource`, D71 to D78); Google Photos (Picker API) and OneDrive later as more sources |
| Travel time and maps: "how long to the airport by car / by transit?", the route and a map on the screen | **Live** by car since Dec 16 2026 (`get_travel_time`, TomTom, D34); transit later |
| "Send that to my phone": an answer, a route (opens in Maps), a recipe or a list as a phone notification | **Live** since Dec 16 2026 (`send_to_phone`, D35); whose phone by speaker recognition: deployed (D37), waiting for an enrollment |
| Speaker recognition: who is talking picks whose phone, car or "my ..." something is (never security; the convenience-grade gate for calendars is built, D64, and mail will use it, D44, D45) | **Deployed, inert** Dec 16 2026 (`sha-925f51e`, `voice/speakers/`, D37, nightstand-voice #14) until someone enrolls |
| "Send that to the Rivian": a route's destination to the car's navigation | **Built** Dec 21 2026 through Rivian's own API (`send_to_car`, D49, D109, #35), each car's login sealed, `dry_run` per car; tested on recorded fixtures only. Left: the sign-in form on the page, the owner's sign-in and the first real send (#123); Tesla (#124) |
| ESPHome voice devices (Voice PE and the like) on our backend | The Voice PE: built, not yet on the hardware (#29, [esphome/README-voice-pe.md](esphome/README-voice-pe.md)) |
| 3D-printable enclosures, desktop and wall-mount | Alongside the boards; designs live with the firmware (homespeak-hardware) |

## Layout

```
src/homespeak/
  cli.py          homespeak run | voice | core | screens | check | import | init
  supervisor.py   the three processes, each restarted on its own
  paths.py        HOMESPEAK_CONFIG, HOMESPEAK_DATA, HOMESPEAK_RUN, HOMESPEAK_APP_DIR
  importer.py     a config directory from a nightstand-voice checkout and its environment
  core/           web.py (page and API), store.py (config and .history), secretstore.py, auth.py, oidc.py, ui/ (the page)
  screens/        the screen engine (a stub until phase 2)
  voice/          the voice engine (was nightstand_voice): app.py, control.py (reload and chat API), webchat.py
                  (the page's Talk: the browser as device "web"), config.py, agents.py,
                  devices/, brains/, speech/, tools/, ha/, timers/, reminders/, cal/, sounds/, turnlog/, evals/, laptop/,
                  travel/ (routing providers), cars/ (car providers: send_to_car), speakers/ (who is talking: #14)
prompts/          base.md (the shared base prompt, ships with the code) and agents/ (the personas a new config starts with)
config.example/   a starting config directory for a new install (homespeak init)
sounds.yaml       the sleep-sound library (sounds/: sources and licences)
evals/            the evals' house (evals/house), cases, HA snapshot and fixtures, the replay cache, baselines
deploy/           Dockerfile, compose.yaml
brand/            the icon (SVG sources; build.sh makes the PNGs, favicon.ico and the web page's copies)
clients/macos/    the macOS menu bar app (Swift; .github/workflows/macos.yml)
esphome/          the Satellite1 and Voice PE firmware: the vendors' configs plus our homespeak component (.github/workflows/satellite1.yml)
tools/            laptop_client.py, tts_latency.py
```

## Commands

```
pip install -e '.[dev,sounds]'
pytest                                        # unit tests, no keys needed
homespeak init --out config                   # a starting config directory (or: homespeak import, docs/config.md)
HOMESPEAK_CONFIG=config homespeak check       # load it as the voice engine would
HOMESPEAK_CONFIG=config HOMESPEAK_DATA=data HOMESPEAK_RUN=run homespeak run   # all three processes
voice-ents check | show bedroom | snapshot    # an entity file against live HA (--entities config/voice/entities.yaml)
voice-eval run --text-only --replay           # the evals from the cache, no keys (the evals' house)
voice-server token voice-left                 # a device token and its DEVICE_TOKENS entry
homespeak api-token NAME                      # an agent's API token and its API_TOKENS entry
voice-server tls --config ...                 # the TLS certificate's pin and PEM
```

The laptop client, with its wake word (Python 3.12 or later, macOS or Linux; the full steps are in
[docs/phase0.md](docs/phase0.md#laptop-client-on-the-surface-book-respeaker-as-the-mic)):

```
pip install -e '.[laptop]'                    # sounddevice and onnxruntime; no openwakeword or tflite-runtime needed
voice-laptop --fetch-wake-model --wake-model hey_jarvis   # optional: the models otherwise download on first start
voice-laptop --pair --wake-model hey_jarvis    # find Homespeak (mDNS), show a code to approve on the Devices page
voice-laptop --pair --server homespeak.lan    # the same with a typed-in address, when the server's advert is off
voice-laptop --wake-model hey_jarvis --wake-threshold 0.5 --wake-patience 3     # later: uses the kept token
```

`--pair` (#38) asks you to confirm you approved it and the page showed the same pin (not when you gave the full
`--tls-pin`), then keeps the server, its certificate pin, the token and the device name (`laptop-` and six hex digits
of the machine's MAC) in `~/.config/nightstand-voice/laptop.toml`, mode 600. `voice-laptop --find` lists the servers
it sees. A typed-in token (`VOICE_DEVICE_TOKEN=... voice-laptop --name voice-laptop ...`) still works.

The built-in wake words are `hey_jarvis`, `alexa` and `hey_mycroft` (openWakeWord's v0.5.1 models, downloaded by
name and hash-checked), the three microWakeWord also has, so the voice board will share the same names. They share
openWakeWord's CC BY-NC-SA 4.0 licence: non-commercial use only. Any other openWakeWord `.onnx` model works by path
(`--wake-model ~/models/hey_rhasspy_v0.1.onnx`, `--wake-model ~/models/computer.onnx`), for example from the
MIT-licensed [home-assistant-wakewords-collection](https://github.com/fwartner/home-assistant-wakewords-collection)
(`en/` has about 119, such as `computer`, `hey_house` and `ok_computer`); quality varies, so test it for false wakes.

Keys come from the environment (the server's, or your shell's locally) or from the
secrets store set on the Settings page; never from a file in the repo or the config directory.

## Agents

Every brain's system prompt is a voice agent's persona wrapped around one shared base. The base,
[prompts/base.md](prompts/base.md), is everything the voice engine can do: tools, the house rules, brevity and
safety. It ships with the code (it describes the tools of that version) and a persona never repeats or loosens it.
An agent is two files in the config directory, edited on the Agents page:

```yaml
# agents/rocky.yaml (agents/rocky.md is the persona: {rules} once, where the base goes; {human} is human_name)
human_name: Sam
tts: { vendor: fish, voice: 6dd07916890445e59c5f019ad0fc7879, model: s2.1-pro-free }   # or vendor: elevenlabs
brain: chain-sonnet                     # optional: another brain from voice/voice.yaml
llm: { model: anthropic/claude-sonnet-5.5, effort: low }   # optional: that brain's model for this agent only
lines: { reminder: "{text} I remember for you, {human}." }  # optional: reminder, alert ({text} required)
```

An ElevenLabs voice can also carry how it sounds and how it is played (all optional, set on the Agents page):

```yaml
tts: { vendor: elevenlabs, voice: 21m00Tcm4TlvDq8ikWAM, model: eleven_v4_turbo,
       about: "Warm, calm, unhurried.",   # told to the agent after its persona (filled in from ElevenLabs, D95)
       stability: 0.4, similarity_boost: 0.75, style: 0.2,   # 0-1; left out: the voice's own saved setting
       tags: true }                       # audio tags ([laughs], [sighs]...) on an Eleven v3 or v4 model (D96)
```

`devices.yaml` gives the default agent and each device's own. After a change on the page, `/healthz` on the voice
engine shows `agent` and `device_agents`; turn records name the brain as `rocky/chain-haiku`. An agent's voice
replaces the chain brains' voice for it (theirs is the fallback); realtime brains keep their own. Wake words are
the devices' own. A new persona should pass the text evals in its voice (`voice-eval run --text-only --live --agent
NAME` with the persona in `evals/house` and `prompts/agents`): the house and safety cases must still pass.

## Testing

- `pytest`: unit and in-process server tests, no keys.
- `voice-eval`: the main test of what the assistant does. Text first: about 290 cases against a fake house, each
  checked on its tools, HA calls, timers, reply, a model-judged rubric where the answer is open-ended, and a latency
  budget, and scored into a report with a baseline to diff against. Cases marked `must_pass` fail the run. Model
  answers and verdicts are cached in `evals/replay/`, so CI replays the text set with `--replay` on every push, no
  keys, for the default agent and for Rocky (`--agent rocky`). Re-recorded Dec 27 2026 (the misheard-request rule, item 264): 366/366 for both. How to re-record
  after a prompt or tool change: [Evals](#evals). `tests/scripted_cases.py` also runs the cases for the Dec 13 features (weather, sleep timer, reminders,
  shopping list, calendar, morning brief, good night, music) through the runner with a scripted model under pytest,
  which checks the cases and the tools, though not what the real model does.
- `tests/prompts`: ten acoustic prompts played into the real mic through the live server (voices, accents, noise,
  and timers and an alarm ringing in the room). Run by hand.

## Evals

The evals' house is `evals/house/` (its voice.yaml and entities.yaml: the config the replay cache was recorded with; the live house is in the config directory). `evals/cases/*.yaml` are scored text (and spoken) cases against a fake house: the real HA registry snapshot (plus
a made-up lock, garage door, alarm and scene from `evals/ha/extra_devices.yaml` for the safe-mode cases, and a
made-up weather entity, forecasts, shopping list, a fake CalDAV account's calendars and music library from `evals/ha/fixtures.yaml`, which a case can change with
`ha_data:`), a
fixed clock (Thursday 22:30, or a case's `now`; `advance_s` moves it and rings what came due), a timer store, fake
search. Each case gets pass or fail from its checks: tools and their arguments, HA calls and states, timers,
alarms and what rings, device messages, the reply, a model `judge:` rubric for open-ended answers (a cheap model
through OpenRouter), and `wer_max` for spoken steps. Reply latency over the budget (2.5 s, 6 s with a web search,
none for a step that shows a recipe (D115), or the case's `latency_max_s`) is a soft fail, listed separately. The report (`<data_dir>/evals/<run>/report.md`)
gives the pass rate overall, per file, tag and voice, must-pass failures first, latency p50/p90, and the diff
against the previous run and the saved baseline. `voice-eval` exits non-zero when a must_pass case fails.

The runner plays the hub's part where the hub answers without the model: "stop" or "snooze" while something
rings, the endings ("stop listening", "never mind", a bare "stop", `devices/endings.py`), and "close" or "I'm done"
while the screen holds a recipe. A show_recipe that went through sends the paired screen `recipe` and the screen
holds it. Cases check these with `by_server` (`end_conversation`, `stop_sound`, `close_screen`...; `false`: the
model answered), `screen` / `no_screen` (messages to the screen) and `screen_holds`.

`--agent NAME` runs the set as another voice agent (#27): its persona around the same base prompt, its own lines
("I remember for you"). Runs and baselines are kept per agent (`chain-haiku@rocky`). The cases check tools,
house changes and what is said, not the persona's wording, so every agent should pass the same set.

Model answers and judge verdicts are cached in `evals/replay/` (committed), so `--replay` needs no keys; CI runs
the text set that way on every push, for the default agent and Rocky, and skips cases that aren't cached.

```
OPENROUTER_API_KEY=... .venv/bin/voice-eval run --text-only                    # scored run; fills evals/replay
.venv/bin/voice-eval run --text-only --replay                                  # the same from the cache, no keys
.venv/bin/voice-eval run --text-only --replay --agent rocky                    # as Rocky
.venv/bin/voice-eval baseline <run-dir>                                        # later runs diff against it
OPENROUTER_API_KEY=... ELEVENLABS_API_KEY=... .venv/bin/voice-eval run --say-all   # + speech
```

**Re-recording.** Anything in the model's request (`prompts/base.md`, a persona, a tool's description or schema,
`TOOLSET_VERSION`, the entity file, the fixtures) changes the cache keys, so every case skips under `--replay`
until it is recorded again (`tests/test_agents.py` pins the default prompt's hash so a change is deliberate). To
re-record, start from an empty cache so no stale entries stay behind, and record both agents:

```
rm -rf evals/replay && mkdir evals/replay
export OPENROUTER_API_KEY=...
.venv/bin/voice-eval run --text-only -j 8
.venv/bin/voice-eval run --text-only -j 8 --agent rocky
.venv/bin/voice-eval run --text-only --replay; .venv/bin/voice-eval run --text-only --replay --agent rocky
```

A recording run calls the model once per step, so a failure is one sample: re-run a failing case a few times with
`--live --cases ID` (no cache) before calling it a regression or a stale expectation. When a case or its `judge:`
rubric changes, re-run just that case without `--replay` (its old verdict file stays behind: delete it from
`evals/replay/judge/`, they hold the rubric). Then save the replay runs as the baselines (`voice-eval baseline`,
one per agent) and commit `evals/replay/` and `evals/baselines/`. The whole set costs about $0.10 per agent.

## Spoken test prompts

What the assistant does with words is tested by the text evals (`evals/cases`, `voice-eval`;
`evals/cases/spoken.yaml` holds the earlier spoken prompts as text cases). `tests/prompts` is the acoustic smoke
set: ten prompts played through the laptop speakers into the mic, picked for mic, voice and accent coverage, plus
timers and an alarm ringing in the room while "stop" or "OK" is said. `prompts.yaml` lists them (text, voice,
expected outcome, alerts); the WAVs beside it are 16 kHz mono from espeak-ng and Piper (the alarm and
timer-until prompts name a time a minute or two ahead, so their WAVs are made when the run starts). The run
presses talk in the client, reads `/api/turns`, waits for each alert, and writes `tests/results/<date-time>.md`
(git-ignored). It needs the device's token and the admin password in the environment:

```
VOICE_DEVICE_TOKEN=... VOICE_ADMIN_PASSWORD=... \
    .venv/bin/python tests/prompts/run.py --keep          # --only timers, for a subset
tests/prompts/play.sh hesitant-time                        # just play one (or `all` for four)
.venv/bin/python tests/prompts/generate.py                 # make the WAVs for new manifest entries
```

The runner cancels the device's timers and alarms before the first timer prompt and at the end. When a wrapper
holds output back until exit, follow
`tests/results/<date-time>.log`, or pass `--log-file` to `voice-laptop` when running the client by hand.

