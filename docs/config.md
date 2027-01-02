# Config, secrets and the web page

Homespeak keeps everything to restore in two directories, set by environment variables (the image sets them):

| Variable | Image | What |
|---|---|---|
| `HOMESPEAK_CONFIG` | `/config` | Plain files, no secrets, readable by people and agents; core is the only process that writes them |
| `HOMESPEAK_DATA` | `/data` | Backend only, never served: `secrets.yaml`, `voice/`, `core/` |
| `HOMESPEAK_RUN` | `/tmp/homespeak` | Per-boot files (the control token); tmpfs |
| `HOMESPEAK_APP_DIR` | `/app` | What ships with the code: `prompts/base.md`, `sounds.yaml` and the built sounds, `config.example/` |

Paired devices' tokens (decision D40) are SHA-256 hashes in `data/voice/device_tokens.json` (mode 600), never in
the config directory and never served. The `_homespeak._tcp` mDNS advert for pairing is set by `HOMESPEAK_MDNS`
(on; `off`), `HOMESPEAK_MDNS_NAME` (`Homespeak`) and `HOMESPEAK_MDNS_ADDRESS` (the IPv4 to advertise; default the
host's LAN addresses): [deploy.md](deploy.md#mdns-the-_homespeak_tcp-advert).

## The config directory

```
voice/voice.yaml      voice settings: Home Assistant, weather, shopping list, calendar, good night, music, travel, phones,
                      cars, brains, turns, night, time zone, server ports and TLS. ${VAR} comes from the environment.
voice/entities.yaml   everything voice can see or change (voice-ents check validates it against live HA)
agents/<name>.yaml    an agent's settings: description, human_name, tts, brain, llm, lines (legacy map_screen ignored)
agents/<name>.md      its persona: {rules} exactly once (the shared base prompt goes there), {human}
devices.yaml          default_agent, and devices: one record per device with capabilities ([voice], [display]
                      or both), room (its Home Assistant area, the only place a device has), the paired screen,
                      agent, wake_sound; board, sensors, note as they come. A leftover `side:` is ignored and
                      dropped on save
people.yaml           the household's people, one record each (written by the web page's People, D55, D67)
.history/             one JSON file per save: who, when, what, the changed files before and after
```

**People** (`people.yaml`, D55, D67; [design/people.md](design/people.md)): one record per person, added and changed
on the web page only (Settings > People: Add a person, Edit, Remove, and each person's voice; signed in, or a whole-API token (D137); never a
scoped token, never by voice). Until the page first saves
a person, people are voice.yaml's `phones: people:`; that first save writes them all to `people.yaml`, which wins
from then on (voice.yaml's `phones: devices:` still applies). The voice engine picks a save up between turns.

```yaml
people:
  alex:                              # the key: how voiceprints, calendars (owner:) and cars (drivers:) name them; fixed
    say: Alex                        # how to address them
    aliases: [dad]                   # other names for "send it to dad"
    role: adult                      # adult | kid | guest (D41); stored, not enforced yet
    phone: { notify: mobile_app_alex_phone, platform: ios }   # optional: where send-to-phone goes
    logins: [alex@example.com]       # the web sign-ins that are this person (D61); none: no sign-in is them
```

A calendar's `owner:` must be one of the people, so a person who owns a calendar can't be removed until the
calendar has another owner. Voiceprints stay in `data/voice/speakers.json`, keyed by the same key.

`voice/voice.yaml` may not hold `agents:`, `agent:` or `devices:` (they are read from `agents/` and
`devices.yaml`); `prompt:` and `sounds:` default to the code's own; `server.data_dir` defaults to
`$HOMESPEAK_DATA/voice`. `homespeak check` loads the directory exactly as the voice engine does.

**Activation (wake) sound** (`wake_sound:` on a voice device in `devices.yaml`; the Devices page's Voice section,
"Activation sound", "Volume", "At night", with ▶ Play to hear it): the short chime a device plays itself the
moment it accepts its wake word, before the server answers. Every key is optional and the default is on:

```yaml
devices:
  voice-laptop:
    wake_sound: { sound: soft, volume: 5, night_volume: 2 }   # the defaults; `wake_sound: off` turns it off
```

- `sound`: `soft` (two rising notes), `bell` (one note), `low` (two falling notes) or `off`. Each is under 0.25 s,
  made from a recipe in `voice/sounds/wake.py` (our own, MIT); the 16 kHz WAVs a firmware embeds are in
  `src/homespeak/core/ui/wake/` (`voice-sounds wake` writes them).
- `volume` (day) and `night_volume`: 0-8 on the sleep sounds' scale (8 is full, 4 dB a step); 0 is silent, so
  `night_volume: 0` means off at night. Night is `night:` in voice.yaml (`{start: "21:00", end: "07:00"}` by
  default, the house's time zone; the same window as the night reply volumes, which aren't used yet). The voice
  engine tells each device the sound and the volume for now, and tells it again when night starts or ends.
- The same volume is used by the server's own soft cues on that device: "didn't catch that" (D108) and, at night,
  the "working on it" chime that replaces a slow reply's spoken "One moment." (D115). At 0 or `off` neither plays.
- A save on the page reaches a connected device at once (a `config` message, [protocol.md](protocol.md)), no
  restart. Only the defaults? Nothing is written.
- Which devices play it: the laptop client (`voice-laptop`) now; the nightstand's voice board when its firmware
  has it (#45); the Mac app (`voice-mac`, push to talk) and the web page's Talk don't yet. When it plays and when it
  doesn't (false wakes, muted, a ringing timer): [protocol.md](protocol.md#the-wake-sound).

**What's switched off on a device** (`off:` on a device in `devices.yaml`, D124; the Devices page's "On this device"
switches): `off: [media]` and Homespeak never plays music there (its Music Assistant player goes, and the music
tool offers the nearest device that can instead); `off: [notices]` and alerts and the doorbell don't light its
ring. It only turns things off, and applies without a restart. Names this version doesn't know are kept (the
permissions design's per-device groups will use the same list, D41). What a device can do is on its page, under
Hardware, "What it can do" ([plan](plans/2026-12-23-device-capabilities.md)).

**Which device answers a shared wake** (`wake_priority:` on a voice device in `devices.yaml`; the Devices page's
Voice section, "When other devices hear it too"; #83, D99): when several devices hear one wake word, only one
answers. `wake_priority` is a whole number from -9 to 9, 0 by default (the page offers 1 "This device answers", 0
and -1 "Let the others answer"). A push-to-talk press always wins (it is meant for that device). Otherwise the highest priority wins whatever the scores, because scores from different wake
engines don't compare (the Satellite1 always reports 0.9); the score decides between equal priorities, then the room
used last. A save reaches the voice engine at once, no restart. The rest is in voice.yaml's `turns:`:

```yaml
devices:
  satellite1-a1b2c3: { room: bedroom, wake_priority: 1 }   # answers when the laptop hears it too
```

- `turns.arbitration_ms` (150): wakes within this long of the first are compared. Within a priority, when every
  device sent its pre-roll (protocol 1.4), the one whose wake word stands furthest above its room wins (speech over
  noise, measured on the server from the pre-roll: the loud end of the wake word against the quiet end of the
  second before it). Those within `turns.snr_tie_db` (3) of it tie: a device with a ringing timer, then the room used
  last, then the higher score. Without a pre-roll from all of them: the score, then the room used last. The turn
  log's `wake.arbitration` lists what was weighed (scores only).
- `wake_bias_db:` on a device (dB, -20 to 20, 0 by default) is added to its speech over noise, for a mic that is
  louder or quieter than the others; `earshot:` (a group name) makes devices in different rooms count as one room
  for the rules below (a laptop that hears the bedroom). Both are devices.yaml only for now (a save on the page keeps
  them). `quiet: always` on a device (a nightstand, or its screen) never breaks the night: its screen stays dark for
  the doorbell then and keeps a chip for the morning ([screens](screens.md), #93). A wake on a ringing device stops the ring there and sends `timer.stop` instead; another device in the same
  room or group then opens no turn from a wake for `late_wake_ms`.
- `turns.priority_wait_ms` (400): if the window's winner has an idle, unmuted device with a higher priority in its
  room that hasn't woken, the winner waits this much longer for it. Only a winner that holds its audio from the
  wake on (the pre-roll, protocol 1.4) waits; any other opens its mic at `turn_start`, and the wait would cut the
  start of the request.
- `turns.late_wake_ms` (1500): a wake this soon after another device's wake opened a turn is the same words heard
  late, and loses (`turn_reject`). 0 turns it off.
- `turns.wake_verify` (`log`): the server's second check of the wake word (#81, D101), sherpa-onnx's keyword
  spotter on the 1.5 s of audio that ended in the wake and the 0.5 s after it (#186; a device with the pre-roll,
  protocol 1.4; push-to-talk is never checked). `log` writes the verdict in the turn log's `wake.verify` (engine,
  passed, ms, and `score` next to `threshold`: the highest of a few thresholds the spotter still finds the word at,
  0 when it doesn't find it even at the lowest, so a near miss shows; a wake nobody spoke after gets a row of its
  own) and changes nothing. A miss on a pre-roll shorter than 1000 ms is no verdict (`passed: null`, reason
  `short_preroll`, D152): the clip can't hold the whole word, so it never blocks a wake; `enforce` waits for the verdict
  (the half second after the wake and under 100 ms, at most 1 s more) before the brain hears anything and ends a
  rejected wake quietly (`turn_end` `false_wake`: no reply, no partial transcript, the turn log row keeps the
  scores and **no audio**); `off` doesn't load the model. It found "hey jarvis" in 25 of 36
  synthetic clips and fired on none of 99 near misses (Dec 20 2026), so keep `log` until a week of real wakes says
  how often it would reject a real one. The image has the model (`homespeak wake fetch-model`).
- While a device is in a turn (its follow-up and alert turns too), another device in the **same room** can't open
  one from a wake: the person is talking to the first, and the second may be hearing its reply. Push-to-talk always
  opens a turn.
- `turns.keep_audio_days` (14) and `turns.keep_text_days` (90): how long the turn log (`data/voice/turns.sqlite` and
  `data/voice/audio/`) keeps a turn's audio, and its text: what was heard, the reply, the tool calls and their
  results, the model's responses, with the timer and reminder history from then. Older text goes at start (the log
  says how many turns and conversations first) and then once a day, a few hundred rows at a time so a turn never
  waits on it; a conversation goes when its last turn does, and the audio of a deleted turn goes with it (so a
  `keep_text_days` under `keep_audio_days` keeps audio that long only). A turn promoted to an eval case
  (`voice-eval capture`) keeps its text and audio. What a deleted turn cost stays (no text: its date, conversation id
  and whom it was charged to), so Reports > Cost and Monthly summary still add up the months before. `keep_text_days:
  0` keeps the text for good. A restart applies a change; the Conversations page says both (D122, item 275).

**Speech to text** (a chain brain's `stt:` block in voice.yaml): `keyterms:` is a list of words to bias Scribe
toward (names, places). Every live session also gets the sleep sounds' names from sounds.yaml (each display name and
its spoken names of two or more words: "ocean noise", "white noise"; D97), after the block's own keyterms, the whole
list cut to ElevenLabs' realtime limit of 50 terms and 1,000 characters. `sound_keyterms: false` leaves the sounds'
names out. While a timer rings, an alert turn's listening also gets the timer words first ("add a minute", "snooze",
"stop the timer"; `timers/alert.py` ALERT_KEYTERMS, D144), for that session only. ElevenLabs bills keyterm
prompting as a premium on the audio transcribed while a list is set.
`unsure_word_logprob` (default -1.0) and `unsure_mean_logprob` (-0.7) are where Scribe's per-word logprob, or a message's
mean, counts as unsure: the model is then told the message may be misheard and asks instead of staying silent
(D138). The server log has each commit's logprobs and their mean; the turn row keeps the words with them (`hearing`).
`fallback: false` turns off the local fallback (#34, D149): otherwise, when the image has the model (`homespeak stt
fetch-model`), a turn whose Scribe session fails (an error, no connection within 3 s, a socket that closes before
any words, no answer at all) is heard on the server by NVIDIA's Parakeet TDT 0.6B v3 instead, from the start of its
audio, and Scribe is skipped for the next 60 s. The audio never leaves the server. The turn row's `usage.stt` meter
names the engine that heard it (`local/parakeet-tdt-0.6b-v3`) and why (`fallback`), and the server log says so. It
hears less well than Scribe (8 % of words wrong against 5-6 % on our synthetic clips), takes no keyterms, and costs
about 620 MB of RAM from the first fallback on (the model is loaded then, not at start) and 0.2-0.8 s of two cores
per decode.

**Text to speech** (a brain's or an agent's `tts:` block): `local_fallback: false` turns off the local voice behind
an ElevenLabs voice (D154): otherwise, when the image has the model (`homespeak tts fetch-model`), a line ElevenLabs
fails to start (out of credit, a bad key, no internet, an error status, or no audio within 4 s) is said on the
server by Supertone's Supertonic 3 (voice 8) instead, and ElevenLabs is skipped for the next 15 minutes after a
quota or key error, 60 s after a network error, a timeout or a server error (a request's own 400 skips nothing).
The text and the audio never leave the server. The turn row's `usage.tts` entries name the engine that spoke each
line (`local/supertonic-3`, priced at nothing) and why (`fallback`), and the server log says so, with how long the
first audio took. A Fish voice's `fallback:` voice gets it too; the agent editor's voice preview never does. It
costs about 260 MB of RAM from the first fallback on and 0.4-0.6 s of two cores per sentence; audio tags aren't
performed (they are taken out).

**Local speech for testing** (D155): test traffic can be heard by Parakeet and spoken by Supertonic on the server, never by ElevenLabs or Scribe, so it costs no ElevenLabs credit. Agents and scripts testing Homespeak should always use it:

* one typed command: `POST /api/devices/<id>/say {"text": "What time is it?", "local_speech": true}`; its answer has `"local_speech": "requested"`;
* a device for a while: `POST /api/devices/<id>/test-mode {"minutes": 120}` (at most 120; `{"minutes": 0}` turns it off; the answer has `test_mode_until`, epoch seconds). Meanwhile every turn on that device, spoken (a Piper phrase played at it) or typed, and every announcement it plays, is local. It ends by itself, and a voice engine restart ends it; the Devices page shows it under the device's Voice link ("Local speech only until 3:45 PM", Turn off) and in the device list. Turn it off when done: the device also hears real requests;
* web chat: the Talk page's **Local speech (testing)** box (kept in this browser), or open it with `?local_speech=1`; the API's `api/chat`, `api/chat/speak` and the stream's start message take `"local_speech": true`, `api/chat/audio` takes `?local_speech=1`;
* a test process: `HOMESPEAK_LOCAL_SPEECH=1` in its environment, or `voice-eval run --local-speech` (`say:` steps are made by Supertonic and heard by Parakeet). Never set it on the live server.

A turn under it has `wake.local_speech` in the turn log (`requested`, `test mode` or `the environment`), and its speech meters name `local/parakeet-tdt-0.6b-v3` and `local/supertonic-3` with `fallback: "local speech only (...)"`, priced at nothing. A voice with no local model behind it (the model missing, `local_fallback: false`) fails the line rather than use ElevenLabs. Setting test mode needs a person on the page or a whole-API token, as for `/say`.

**Prices for Reports > Cost** (`costs:` in voice.yaml, #141; optional): the model's cost is what OpenRouter charged,
but speech is priced from a list in `voice/turnlog/cost.py` (ElevenLabs and Fish Audio API list prices, read Dec 23 2026). Set
your plan's own rate, or a model the list doesn't know, here; a model takes the price of the longest key it starts
with. A change prices every turn in the log again at the next reload. A web search's own model call is counted
with the turn's model cost (what OpenRouter charged). Speech the page asks for outside any turn (a reply read out
with "Speak replies" or ▶ Play, the agent editor's voice preview) is kept apart (`speech_spend` in the turn log) and
counted in the totals for the person signed in, as no turn and no conversation. The page's ranges (this month, last
month, this year...) are worked out on the server in the house's time zone, the same as the months.

```yaml
costs:
  stt_per_hour:        {elevenlabs/scribe_v3_live: 0.22}      # US dollars per hour of audio sent
  keyterms_per_hour:   {elevenlabs/scribe_v3_live: 0.05}      # the premium while a keyterm list is set
  tts_per_1k_chars:    {elevenlabs/eleven_flash: 0.04, elevenlabs/eleven: 0.08, fish/: 0.015}
```

**Travel times** (`travel:` in voice.yaml, nightstand-voice #30; every key optional):

```yaml
travel:
  provider: tomtom                 # the only one so far (voice/travel/providers.py)
  key_env: TOMTOM_API_KEY          # optional: where the key is (default TOMTOM_API_KEY)
  map_timeout_s: 75                # how long a route map stays up (10 to 600)
  places:                          # what "work" or "school" means: exact answers for the regulars
    work: 500 Example Way, Town ST
    school: { address: 100 Maple Ave, Town ST, say: Maple Middle School }
```

Without the key, travel questions say travel times aren't set up. The route starts at the home's exact location
from Home Assistant, which the tool keeps to itself. Route maps (along with recipes and text replies) go to the
screen paired with the voice device that asked (`screen:` in `devices.yaml`, or the device itself if it has both
`voice` and `display` capabilities); devices without a paired screen (like `voice-mac` or typed web chat) keep the
answer spoken/in chat without pushing to another screen. A provider change needs a
restart; places and the timeout apply after a reload.

**Send to a phone** (`phones:` in voice.yaml; optional): whose phone each Home Assistant notify service is, for
"send that to my phone". Each person is a key with the companion app's notify service (`notify.mobile_app_<phone>`,
with or without `notify.`), the phone's platform (`ios`, the default, or `android`: where a route link opens), how
to say their name, and other names for them. `devices:` says whose a voice device is, for a device one person uses.

```yaml
phones:
  people:
    alex: { notify: mobile_app_alex_phone, platform: ios, say: Alex, aliases: [dad],
            logins: [alex, alex@example.com] }     # the web page sign-ins that are Alex (D56, D61)
    sam: { notify: mobile_app_sam_phone, platform: android }
  devices: { voice-mac: alex }     # optional: "my phone" said at this device is Alex's
```

`logins:` says which web page sign-ins are the person (the SSO username or email the session carries): on
the Talk page that person is who "me" is, typed or spoken ([speakers.md](speakers.md#the-web-page-signed-in-is-you)).
**Only a listed sign-in is a person** (D61): a person without `logins:` is no one's sign-in, even one equal to their
key. The local `admin` login is nobody (D62) and API tokens can't be listed. A sign-in can belong to one person only.

### Calendars

```yaml
calendar:                       # read-only, over CalDAV (the login from the environment variables named here)
  caldav: { url: "https://caldav.fastmail.com/dav/", username_env: FASTMAIL_CALDAV_USERNAME,
            password_env: FASTMAIL_CALDAV_PASSWORD }
  home_assistant: true          # also Home Assistant's calendars (calendar.* entities), over the voice engine's link
  cache_minutes: 5
  calendars:                    # by display name, as the voice engine's log lists them at start
    - Family                                            # anyone may hear it
    - { name: Alex, say: Alex's calendar, owner: alex }  # owner: only Alex, present
    - { name: School, access: known }                    # any recognised person
    - { name: Holidays, access: off }                    # never read
    - { name: calendar.family, say: the family calendar }  # a Home Assistant calendar: by entity id
```

Settings > Integrations sets all of this from the page: Fastmail (the CalDAV account and its login) and Home
Assistant calendars are each an integration, and each one's page lists its calendars with Read, the spoken name, the
owner and who may hear it. A name that starts with `calendar.` is Home Assistant's; any other is the CalDAV
account's. Home Assistant calendars need the Home Assistant integration (no login of their own). When several of the
account's calendars share a display name (Fastmail can have two called "Calendar"), that name reads all of them.

`access:` is who may hear a calendar (D45, `voice/personal.py`): `owner` (only its `owner:`, present), `known` (any
present person), `anyone`, or `off`. Present means recognised by voice on a device (a clear match), or signed in on
the web page, in that browser's turns (D58, D64); a clear voice match with someone else in a signed-in browser is
nobody (D57). Without `access:`, a calendar with an `owner:` is `owner` and one without is `anyone`, how calendars
behaved before levels. A calendar the person present may not hear is never fetched: "what's on tomorrow?" reads the
rest and says private ones weren't read; "what's on Alex's calendar?" says it is private. The briefing follows the
same rule, and after an alarm (nobody asked) uses `anyone` calendars only. An answer read from an `owner` or
`known` calendar (or a briefing that used one) is withheld from the follow-up history, so whoever speaks next can't
get it back with "what was that?"; asking again reads the calendar again, through the gate. What that exchange left
to send ("send that to my phone", a route to the car) goes only to the person it was read for, when they are the one
asking (`tools/base.py keep_for_history`, D44). A convenience-grade gate, as speaker recognition is (D44); never read
by locks, doors, alarms or safe mode.

"My phone" is decided in this order: a name said ("send it to Sam"), who is talking (speaker recognition, below,
once that person has enrolled their voice), whose the device is (`devices:`), the only person listed. Otherwise the agent asks
whose phone. Without `phones:` the agent says sending to a phone isn't set up. Applies after a reload.

**Send to a car** (`cars:` in voice.yaml; optional; decision D49): the cars "send that to the Rivian" can send a
destination to, through the maker's own API, directly (Rivian only so far; never through Home Assistant, D42). Each
car is a key with its `provider`, how to say it, other names for it, who drives it, and its own `dry_run`; its login
is not here but in the secrets store, sealed, set by signing the car in on the page ([rivian.md](rivian.md)).
`devices:` says which car "my car" is at a voice device.

```yaml
cars:
  vehicles:
    rivian: { provider: rivian, say: the Rivian, aliases: [the truck], drivers: [alex],
              dry_run: true }      # the default: log what would be sent instead (nothing reaches the car)
    # vehicle: <id or name>        # only when the car's login has several vehicles
  devices: { voice-mac: rivian }   # optional: "my car" said at this device
  # dry_run: true                  # optional: keeps every car in dry run, whatever each says
```

What is sent: the place of the latest route (`get_travel_time`, kept 30 minutes), or a place said ("send Riverside
Park to the car", a calendar event's location), found the way travel finds one (named places, then a search near
home); always as coordinates, never text for the car to look up. Which car: one named ("the Rivian", an alias,
"Sam's car"), the only car, who is talking (speaker recognition, below, through `drivers:`), the
device's car (`devices:`); otherwise the agent asks. No recent place: it asks where to. A car that isn't signed in,
a refusal or no answer is said as such. A car's `dry_run` is on unless it says `false`; with it on no login is
needed. A `device_id:` left from the retired Home Assistant path is ignored. Applies after a reload.

### MCP servers

**Outside tools over MCP** (`mcp:` in voice.yaml; optional; #84, decision D113): remote MCP servers whose tools
agents may call during a turn. Settings > MCP servers on the web page adds, changes and removes them ("List its tools"
asks the server what it has); or write it here:

```yaml
mcp:
  servers:
    recipes:                              # a-z, 0-9 and _, at most 24 characters
      url: https://mcp.example.com/mcp    # streamable HTTP; https (http only for localhost)
      say: the recipe box                 # optional: how the agent names it
      agents:                             # per agent, the tools it may use; an agent not listed gets none
        default: [search_recipes, get_recipe]
      writes: [add_to_list]               # optional: tools that change something (see below)
      timeout_s: 8                        # optional, 2 to 30
```

- **Transport:** streamable HTTP only, both the stateless 2026-07-28 revision and the older ones with an
  `initialize` handshake and a session (found on the first request, per the spec's fallback). No stdio, and no
  fallback to the old HTTP+SSE transport (a URL ending in `/sse` is refused). Redirects are not followed.
- **Token:** `MCP_TOKEN_<SERVER>` in the secrets store (the page's Token field, write-only), sent as
  `Authorization: Bearer` to that URL only: it is kept bound to the URL it was entered for, so a voice.yaml whose URL
  changed (an edit, a restore from history) never gets it sent elsewhere, and a changed URL needs the token pasted
  again. The voice engine reads it from the store at each call, so it is never in a process's environment. Never in
  voice.yaml, a log or the model.
- **Who:** only known people. Each call first asks who is present (a recognised voice, or the signed-in person on the
  web page, as for private calendars) and needs them in people.yaml with a role other than `guest`. Anyone else,
  unknown voices included, gets "I can only use that for someone I recognise", and nothing is sent to the server.
  The tool list itself is fetched without anything from a turn (at start, then every 10 minutes behind the turns).
- **Read-only to start:** a tool is read-only only when the server marks it so (`readOnlyHint`). Any other tool is
  offered only when named under `writes:` as well as in the agent's list, and each call asks the same person for a
  spoken yes in the next exchange; never in an exchange that already read untrusted text.
- **Untrusted:** results are treated like web search results: nothing that changes the house runs in the same
  exchange, and they are left out of the follow-up history. Descriptions and results are cut short (300 and 2000
  characters) and cleaned, and input schemas are rebuilt from a strict subset (types, properties, short enums and
  descriptions), before the model sees them; at most 16 MCP tools per agent.
- **Nothing private goes out:** a call is refused in an exchange that read a private calendar, a web page, an
  invitation or another server's answer. Only a run of calls to one server, with no other tool in between, may
  follow its own answer (search, then the recipe found). An answer is the asking person's, like a private calendar:
  the reply is withheld from the follow-up history (the next speaker may be a guest) and "send that to my phone"
  sends it only to them.
- A server that is down just offers no tools; the turn goes on. Applies after a reload (no restart).

### Bug reports by voice

**"Report a bug"** (`bug_reports:` in voice.yaml; optional; #160, decision D123): saying "report a bug", "file a
bug" or "that was wrong, report it" to any voice device, with or without what went wrong ("report a bug: it played
the wrong sound"), drafts an issue on GitHub about the turn before it on that device and asks "Should I file it on
GitHub?" Only "yes" (or "file it", "go ahead") posts it, and the device says "Filed bug 150." (D145). The hub hears the words before the model, so it works when the model is what broke. Off until
`GITHUB_ISSUES_TOKEN` is set ("Bug reports aren't set up yet. Add GitHub under Settings, Integrations."): add it
under Settings > Integrations > Add integration > Bug reports > GitHub.

```yaml
bug_reports:               # all optional; these are the defaults (false turns it off)
  repo: TaskTask/homespeak
  labels: [bug, voice-assistant]
  transcripts: private     # private: no words heard or said in the issue; redacted: put them in, cleaned
  log_lines: 80            # server log lines around the turn, at most (0: none)
  per_hour: 4              # attempts at most, so a stuck loop can't spam
  per_day: 12
  dedupe_minutes: 5        # the same turn or description again within this gives back the issue already filed
```

- **The words:** the word "bug" itself (report, file, log, open, submit, raise, create or send a bug or a bug
  report), or "report it" after a complaint ("that was wrong, report it") or with "as a bug". "Create an issue for
  ...", "log that I took my pills", "send a bug report to Sarah" and "file a bug for the Henderson account" go to
  the model. With `bug_reports: false` all of them go to the model.
- **What the issue has:** a title from the turn's status and tools, the device and its board, the room, firmware,
  the server build (the image's `sha-` tag), the time in the house's zone and UTC, the reported turn's id, status,
  the kind of error, tool names with how long each took and whether it worked, timings, cost, and the server's log
  calls from 30 s before that turn to the report. It is labelled and says it was filed by voice. Never audio.
- **What it never has:** with `transcripts: private` (the default) no words heard or said (the spoken description
  included: it stays with the report turn), no tool arguments or results (calendar events, search results,
  messages), no error text (only its kind, `TimeoutError`; a tool's error only as "error", in either mode), and
  each log line only as its format string without the values (`%s: heard %r`; another library's line without
  values is withheld). Secrets (tokens, keys, passwords, the values of the process's secret variables) and private
  details (email addresses, phone, social security and card numbers, street addresses, IP and MAC addresses,
  coordinates, URL queries) are stripped from everything that goes, and so is any text from the turns of that time
  (on any device: announcements and reminders are logged as said) and anything quoted. `redacted` adds the
  description (as the title), what was heard and said, the error text and whole log lines, cleaned the same way;
  tool arguments and results still never go. Anything spoken is made inert markdown: no @mentions, #references,
  links, images or HTML.
- **Nothing is posted without a yes (D145):** the draft is the issue exactly as it would go (title and body, in the
  report turn's `report_bug` result on the Conversations page), kept for that device only. The next thing said there
  answers it: "yes", "file it", "send it", "go ahead" post that draft (`file_bug`); "no", "don't file it", "never
  mind", "cancel" drop it ("OK, I won't file it.", `cancel_bug`); anything else drops it unposted and goes on as a
  new request, so a later "yes" meant for something else can't file it. Any "no" word wins ("no, file it" drops it).
  A draft not answered within three minutes goes too. A typed turn can't answer it, and while a timer rings or an
  alert is up the words are the ring's or the alert's ("okay yes" stops the ring): they drop the draft.
- **Limits:** at most `per_hour` and `per_day` attempts; a failed one counts, and one cut short by a barge-in still
  finishes and counts. The same turn or description within `dedupe_minutes` answers "Already filed as bug N."
- **The full detail** stays in the turn log: the report turn's `report_bug` result has the draft, the reported turn's
  id and the log lines (secrets stripped only); the "yes" turn's `file_bug` result has the issue link. The
  Conversations page (signed in only) shows "Filed bug #150 about turn ..." on that turn, linked to the issue.
- **The token:** `GITHUB_ISSUES_TOKEN`, pasted under Settings > Integrations > GitHub (saved in the secrets store,
  write-only: the page shows only that it is set) or set in the server's environment (which wins, and then can't be
  replaced or removed from the page). A fine-grained token for that one repository with Issues read and write and
  nothing else. To make it, on github.com: your picture, Settings, Developer settings, Personal access tokens,
  Fine-grained tokens, Generate new token; resource owner TaskTask; Repository access, Only select repositories,
  TaskTask/homespeak; Repository permissions, Issues, Read and write (Metadata, Read-only, comes with it); everything
  else No access. Saving it on the page tests it first and restarts nothing: the voice engine reads it from the secrets
  store at each report (it is never put in the engine's environment), so "report a bug" works at the next report,
  and after Remove it stops at the next one.
  **Test** (and the status on Settings, checked when the page opens) reads the repository and then asks GitHub to
  make an issue with no title, which it turns away (422) only after checking the token may write issues: so it
  proves the token works without filing anything. The status says Works, Token rejected (wrong, revoked or
  expired) or Can't create issues (the wrong repository or only Read access), and Test shows when the token runs
  out. It is sent only to api.github.com, never logged, shown back or kept in the turn log.

**Speaker recognition** (`speakers:` in voice.yaml; optional, decision D37, nightstand-voice #14): who is talking,
from the exchange's own audio, on the server's CPU (CAM++ through sherpa-onnx, in the image). It does nothing until
someone enrolls. The people a voice can belong to are the keys of `phones: people:` and the cars' `drivers:` (a
voice enrolled under a name used nowhere still shows in the turn log). **It never gates anything**: locks, garage
doors, alarms, door openers and safe mode never read it, and nothing may (AGENTS.md).

```yaml
speakers:                  # all optional; these are the defaults
  enabled: true            # false: never try (voiceprints are kept)
  threshold: 0.55          # cosine score with the person's closest voiceprint (same person ~0.6 to 0.9)
  margin: 0.1              # above the next person's score, with two or more enrolled
  min_seconds: 1.0         # speech needed to try ("yes" alone is too short)
  voice_enrollment: true   # "learn my voice" on a device; false: the page only
```

- **Enroll by voice** (best: the device's own microphone): "learn my voice" (or "learn my voice, I'm Sam"); the
  agent asks the name if not said, then three sentences to repeat, each within the follow-up window. "Never mind"
  stops it and nothing is kept. By voice, someone already enrolled can only be re-enrolled by a voice that matches
  them (the page can replace it), and a voice that matches someone else enrolled isn't saved under a second name.
  "Who am I?" says who it thinks is talking.
- **Enroll on the page:** Settings > Voices > Enroll: hold the mic button and read each of three sentences. Each
  place (a nightstand, the page) keeps its own print, at most four per person; matching uses the closest.
- **Delete:** Settings > Voices > Delete, or `homespeak speakers delete <name>` (`homespeak speakers list` shows who
  is enrolled). Deleting takes effect at once.
- **Where it lives:** `data/voice/speakers.json` (mode 600): per print, 512 numbers, where and when it was made.
  No audio is kept for it: enrollment audio is dropped once the print is made. The voice data volume's backup
  includes the file.
- **What it does:** at the end of each thing said, the speech is matched (about 10 ms per second of audio).
  When the match is clear, the speaker's spoken name (`say` in `phones: people:`, else the capitalized key) is passed
  into the turn's prompt and context so the agent addresses who is actually speaking (overriding `human_name` /
  `{human}` for that turn), and "my phone" / "my car" use that person; otherwise it falls back to `human_name` and
  tools ask as before. The turns page shows who spoke and the score (`speaker`: `person`, `score`, `reason`: match,
  low_score, close_call or too_short). Push to talk on the page's Talk tab is matched the same way.
- **The model:** `/app/models/speaker/` in the image (`homespeak speakers fetch-model` elsewhere, hash-checked;
  `HOMESPEAK_SPEAKER_MODEL` points at another copy). Without it, or without sherpa-onnx, recognition is off and the
  page says why. It is loaded only once someone has enrolled (about 95 MB). `voice.yaml` changes need a restart.

Making one:

- **From nightstand-voice:** `homespeak import --from <checkout> --out <dir>`, run with the old stack's
  environment for the values it expanded (`VOICE_SCREEN`, `VOICE_DEVICE_AGENTS`, `HUMAN_NAME`, `ROCKY_FISH_MODEL`,
  `ELEVENLABS_VOICE`). The result gives every agent the same prompt, voice and lines and every device the same
  agent, room and screen as the old server (its `side:` is not carried over) (tested in `tests/test_homespeak.py`).
- **New:** `homespeak init --out <dir>` copies `config.example/`.

## The web page (core, port 8780)

HTTPS with the voice engine's certificate (the pinned one; the browser warns once: compare the fingerprint with the
pin in `/healthz`). All URLs are relative, so it can sit under a path later (Home Assistant ingress), and it works
behind a reverse proxy that ends TLS (`HOMESPEAK_WEB_TLS=off` and `X-Forwarded-Proto: https` from the proxy).

**Sign-in** (D27): `/signin` is a form (the password of `admin`, `ADMIN_PASSWORD`; a password manager fills it).
It sets one session cookie, `homespeak_session`: HttpOnly, SameSite=Lax, Secure whenever the browser is on https,
valid 7 days, and signed with `data/core/session.key`, which the voice engine's page reads too, so one sign-in
covers both pages (a cookie goes to every port of the host). Every change needs `X-CSRF-Token` (the page gets it
from `api/me`) and `X-Homespeak: 1`. Wrong passwords: 5 per client and 10 in all per 5 minutes, then 429. "Sign
out" revokes the session on the server (`data/core/revoked.json`), so a copied cookie stops working too. A new
`ADMIN_PASSWORD` signs everyone out. Without a password or OIDC configured, the page stays locked.

### Single sign-on (OIDC)

Homespeak supports any standard OpenID Connect provider (Authentik, Keycloak, Authelia, Okta, etc.) using the
Authorization Code Flow with PKCE (`S256`), discovery (`<OIDC_ISSUER>/.well-known/openid-configuration`), cached
JWKS verification (with automatic refresh on key rotation), and short-lived HttpOnly/SameSite=Lax transaction
cookies (`homespeak_oidc_txn`). When `OIDC_ISSUER` or `OIDC_CLIENT_ID` is unset, OIDC is disabled and behavior is
unchanged.

| Variable | Default | What |
|---|---|---|
| `OIDC_ISSUER` | *(unset)* | Provider issuer URL (e.g. `https://idp.example.com/application/o/homespeak/`). Required with `OIDC_CLIENT_ID` to enable OIDC. |
| `OIDC_CLIENT_ID` | *(unset)* | OAuth2/OIDC client ID. |
| `OIDC_CLIENT_SECRET` | *(unset)* | Optional client secret for confidential clients (leave unset for public PKCE clients). May also be stored in `data/secrets.yaml`. |
| `OIDC_REDIRECT_URI` | *(derived)* | Explicit callback URL (e.g. `https://homespeak.example.com/auth/oidc/callback`). If unset, derived from `PUBLIC_URL`, else `X-Forwarded-Proto` / `X-Forwarded-Host` / `X-Forwarded-Prefix`, else the request host. |
| `OIDC_SCOPES` | `openid profile email` | Space-separated scopes (`openid` is always included; `groups` is added automatically by default when `OIDC_ALLOWED_GROUPS` is set). |
| `OIDC_DISPLAY_NAME` | `SSO` | Button label on `/signin` ("Sign in with `<name>`"). |
| `OIDC_ALLOWED_GROUPS` | *(unset)* | Optional comma-separated list of allowed group names checked against the `groups` claim in the ID token (falling back to `userinfo_endpoint` if omitted from the ID token). |
| `OIDC_ALLOWED_EMAILS` | *(unset)* | Optional comma-separated list of allowed email addresses (case-insensitive; unverified emails with `email_verified: false` are rejected). |
| `OIDC_ALLOWED_SUBJECTS` | *(unset)* | Optional comma-separated list of allowed `sub` values. |
| `OIDC_DISABLE_LOCAL_LOGIN` | `false` | Set `true` to hide the local password form on `/signin` and reject `POST /api/login` (default `false` keeps `ADMIN_PASSWORD` as a fallback). |

When more than one allowlist (`OIDC_ALLOWED_GROUPS`, `OIDC_ALLOWED_EMAILS`, `OIDC_ALLOWED_SUBJECTS`) is set, every
configured allowlist must pass. Routes: `GET /auth/oidc/login` starts the redirect and `GET /auth/oidc/callback`
exchanges the code, validates the ID token (`iss`, `aud`, `exp`, `nonce`, asymmetric JWS signature), issues the
standard `homespeak_session` cookie, and redirects to `/` (or a safe relative `next` path). `POST /api/logout`
revokes the session and returns to `/signin` without an auto-login loop. Bearer `API_TOKENS` keep working unchanged.

- **Talk** (D26): pick an agent and type, or tap the mic and talk (D47): the words show as they are recognised, and
  it sends by itself when you stop talking (the nightstand's end-of-speech rules and timeouts), or at a second tap;
  Cancel drops it. The mic button shows the state (listening with a level meter, thinking, speaking) and the line
  above it says what is happening or what went wrong (microphone blocked, connection dropped). Replies stream in as
  text. ▶ Play says a reply in the agent's voice (its own TTS, as on its devices); "Speak replies" (on unless turned
  off; remembered per browser) speaks each one.
  "New conversation" starts over (a conversation is otherwise kept 30 minutes). The browser is device `web`: the
  voice engine runs the turn with the agent's brain, tools and safe mode, and logs it with device `web`
  (`wake.web`, the user, the agent; recordings are kept like a device's). Tools that need a nightstand (timers,
  alarms, reminders, sleep sounds, recipes on the screen, good night) aren't offered there.

- **Agents:** persona, default name (`{human}`), Mode & Model dropdowns (Standard vs. Realtime and friendly
  model choices with optional custom OpenRouter model ID and effort), Voice dropdowns (Server default, ElevenLabs, or
  Fish Audio with human-readable voice/model names and optional custom voice ID), and optional Static lines table
  (Timer / Alarm alert, Reminder — spoken directly by TTS when configured, or default ringing/chime when blank). New
  (a copy of the one shown), delete (not the default or one a device uses). History with diffs; restore any version.
- **Devices:** list of logical devices (Name, Home Assistant Area, Voice / Display capabilities, connection status,
  Add / Remove). Clicking a device opens the full-page Device Editor with General settings (display name, HA Area
  dropdown with offline fallback, notes), a Voice section (enable/disable, satellite ID, agent dropdown, connection
  status), a Screen section (on/off, brightness, dim after, Advanced: board, protocol 1.0/2, time zone, MQTT name,
  and pictures of the pages with **Edit pages**), and Hardware & history. The Screen Designer is its own page,
  `#devices/<id>/screen` ([screens.md](screens.md)), sharing the device's Save button and draft.
- **Settings:** the secrets the app knows, each shown as set from the environment, set in the store, or missing.
  Write-only: a value can be set, never read back. The environment wins.

A save is checked first (the voice engine's own loader on a copy of the directory), written, kept in `.history/`,
and then the voice engine is asked to reload: it waits for any turn under way and swaps the agents in, so the next
turn uses them, and reads entities.yaml again if it changed (what voice can see, D69). No restart, no redeploy. A
device added, removed or moved to another room or screen needs the
voice engine to start again: Settings > Advanced > System > **Restart the voice engine** (#3), which waits until no
device has a conversation under way and no timer or alarm is ringing, then the supervisor starts it again.

## API (for agents and scripts)

Two ways in, same API:

* **An API token** (agents, scripts): `Authorization: Bearer <token>`. No cookie, no `X-Homespeak` header. The
  server keeps only SHA-256 hashes, in the secret `API_TOKENS="name=<sha256>,..."` (an environment variable, like
  `DEVICE_TOKENS`). Make one with `homespeak api-token NAME` (prints the token and its entry), or hash a token you
  made with `homespeak api-token NAME --hash-only < token`. Add `--scope screens` or `--scope screens+agents` to
  limit it (`name=<sha256>:screens`); a token with no scope is the whole API, the settings included (`api/settings/`: integrations, their tests, secrets and
  `API_TOKENS`, people, voiceprints, MCP servers, cars; D137), while a scoped token never reaches them. It can start a firmware update
  (`POST /api/firmware/update`, D133) when the device has Updates from Homespeak on, and turn that setting on or
  off (`PUT /api/firmware/settings {"device": "<id>", "updates": true}`, D133), as the Devices page does, also after a
  device save moved the device to another voice id or screen and so turned its updates off. It can't stop an update
  or check the feed, and a scoped token can do none of these. It can also send a typed command into a device's voice session, as if said
  there, with the reply spoken on the device: `POST /api/devices/<id>/say {"text": "play white noise"}` (D134).
  It answers when the turn is over with what was `heard`, the `reply`, the `tools` called (name and `ok`, never
  their results) and `ms`; it starts from no history and nobody is identified by voice. 409 when the
  device is not connected, is muted, is in a conversation, is hearing a wake or is taking a firmware update (`code`
  says which). A scoped token can't, `agents` included. Add `"local_speech": true` for test traffic, and
  `POST /api/devices/<id>/test-mode {"minutes": n}` puts the device in test mode, both local speech only (D155,
  [Local speech for testing](#the-config-directory)). `--scope events` is
  only `/api/events` (alerts on the screens, for a caller other than Home Assistant, which uses MQTT since D141; [events](design/events.md#alerts-built)):
  name the token after the caller (`weather-script`), since each alert's source line says "via Weather Script".
  `--scope timers` is only `/api/timers` (the house's timers and rings, Stop, Snooze and +1 min, for a screen
  Homespeak doesn't draw: the NSPanels once they move over, #97); `--scope events+timers` for both. `--scope
  conversations` is the turn log, read only (D126): `GET` of `/api/conversations` (with the page's filters),
  `/api/conversations/<id>`, `/api/conversations/turns`, `/api/conversations/timers` and `/api/conversations/export`
  (JSON lines, each turn with its `wake`), for an agent investigating a device. It gets no turn audio, no reports and
  nothing else, and a token with no scope still can't read the turn log. History records the
  save as `api:NAME`. Secrets stay write-only for a token as for the page (status only, never a value). A token with no
  scope still can't use the chat, pairing, the voice engine's restart or the rest of `api/firmware/`. A wrong token is
  a 401 at once; it never falls back to the cookie.
* **The page's session cookie**, from `POST api/login {"password": ...}` (with `X-Homespeak: 1`; the answer has
  the session's `csrf`); changing requests need the headers `X-Homespeak: 1` and `X-CSRF-Token: <csrf>`.
  `POST api/logout` ends the session.

For example: `curl -k https://<host>:8780/api/agents -H "Authorization: Bearer $HOMESPEAK_API_TOKEN"` (better: pin
the certificate instead of `-k`).
The web app is HTTPS with the voice certificate (self-signed): check its pin, not a CA.

| Method and path | What |
|---|---|
| `GET healthz` | no login: version, whether the voice engine answers |
| `GET api/me` | who you are (`admin`, `api:NAME` or none); for a signed-in page, its `csrf` token |
| `POST api/chat` `{agent, text, conversation}` | the page only (not a token): one message to an agent; the answer is NDJSON events as they happen: `heard`, `delta` (reply text), `tool`, `wait` (a tool has run for over a second; once per message: the page shows "One moment…" and plays a soft earcon if Speak replies is on), `tool_result` (`refused`: safe mode's words, `needs_confirmation`), then `done` `{text, turn, ended}` or `error` |
| `POST api/chat/audio?agent=&conversation=` | the same from a recording: 16 kHz mono 16-bit PCM, at most 30 s; first `partial` and `heard` |
| `GET api/chat/stream` (websocket) | the page only: tap to talk. First message `{"t": "start", csrf, agent, conversation}` (a websocket carries no headers), sent once the mic is on; then binary 16 kHz mono 16-bit PCM as it is heard, and `{"t": "stop"}` (send now) or `{"t": "cancel"}`. Back come the same events as `api/chat` as JSON text messages, with `partial` as words are recognised and `listened` when the voice engine stops listening (the STT's end of speech, `QUIET_END_S` without speech, `NO_WORDS_S` without a word, or `max_turn_seconds`, as for a nightstand); it closes after `done` or `error`. Closing it early cancels the turn |
| `POST api/chat/speak` `{agent, text}` | a reply in the agent's voice, `audio/wav` |
| `GET api/agents` | agents (settings, persona, default, used_by) and the form's options (modes, models, cached TTS voices, static line events) |
| `GET api/agents/<name>` | one agent, and the options |
| `GET api/tts-voices`, `GET api/settings/tts-voices` | cached human-readable ElevenLabs and Fish Audio voice/model lists (fetches from providers when keys are set, degrades gracefully offline) |
| `POST api/agents/<name>/validate` `{settings, persona}` | the checks a save runs (the voice engine's loader on a copy), nothing written: 200 `{ok}` or 422 `{error}` |
| `POST api/agents` `{name, copy_from}` | a new agent, a copy of another |
| `PUT api/agents/<name>` `{settings, persona}` | save an agent (checked the same way; 422 with the reason if refused), then the voice engine reloads between turns |
| `DELETE api/agents/<name>` | delete one (not the default, not one in use) |
| `GET api/agents/<name>/evals` | the eval run going now (any agent's; one at a time), why this agent's last run didn't finish if it didn't, whether there's an OpenRouter key, and this agent's runs from the page, newest first: save (`history`), passed, ran, must-pass failures, cost, report link (#2, D150) |
| `POST api/agents/<name>/evals` | start a text eval run against the agent as saved: live answers through OpenRouter, about $0.15. 202, 409 while a run is going, 422 with no OpenRouter key; never a scoped token (403) |
| `GET api/agents/<name>/evals/<run>` | that run's HTML report |
| `GET api/history?path=agents/rocky.` | saves, newest first, with diffs |
| `POST api/history/<id>/restore` | put that save's files back |
| `GET api/devices` | devices.yaml (`devices`), normalized `logical_devices` (merging legacy paired voice+display entries), agents, voice & screen engine status |
| `POST api/devices` `{id?, name, area, voice, display}` | create a logical device (0-or-1 voice, 0-or-1 display); accepts `dry_run` |
| `GET api/devices/<name>` | one logical device, including its full validated screen config when Display is enabled |
| `PUT api/devices/<name>` `{name, area, note, voice, display}` | update a logical device (and its screen config atomically); accepts `dry_run` |
| `DELETE api/devices/<name>` | remove a logical device and its unreferenced screen file (`?keep_screen=1` keeps the screen file; history preserves both) |
| `PUT api/devices/<name>/agent` `{agent}` | a device's agent (`""`: the default); matches device key or `voice_id` |
| `PUT api/default-agent` `{agent}` | the default agent |
| `GET api/timers` | every timer and alarm in the house: `id`, `kind`, `name`, `label`, `clock`, `duration_s`, `ends_at` (epoch s), `ringing`, `device`, `room`, and the server's `now` (scope `timers`, #97) |
| `POST api/timers/stop` `{ids}` | stop those rings, whatever device they are on |
| `POST api/timers/snooze` `{id}` | Snooze for that ring's device: its ringing alarms come back in 9 minutes, a ringing timer just stops |
| `POST api/timers/extend` `{id, s?}` | +1 min: add `s` seconds (default 60) to a timer; a ringing one runs again as a new timer. An alarm is a 404 (it snoozes) |
| `POST api/events/<id>/ack` | Got it on a screen Homespeak doesn't draw: the alert goes down everywhere, acknowledged by the token (scope `events`) |
| `GET api/pairing` | the page only (no API token, any scope): devices waiting to pair (`id`, `code`, `name`, `hw`, `kind`, `fw`, `ip`, `expires_in`) |
| `POST api/pairing/<id>/approve` `{code, voice, display, area?, device? \| new: {id?, name?}, replace?}` | the page only: approve; `device` is an existing logical device, else `new` makes one. Turns on the chosen slots, sets the area, reloads, then the voice engine sends the device its token ([protocol.md](protocol.md#pairing)); undone if the engine then can't approve. 404 when the request is gone, 422 on a wrong code, 409 with `in_use` when another device holds the slot (`replace: true` revokes a paired one first; a `DEVICE_TOKENS` name can't be replaced) |
| `POST api/pairing/<id>/reject` | the page only: reject |
| `GET api/pairing/tokens?device=<id>`, `DELETE api/pairing/tokens/<tid>` | the page only: a device's paired tokens (hardware, names, when and by whom, last used; never the hash), and revoke one (its links close) |
| `GET api/ha/areas` | Home Assistant Area Registry names (falls back to cached snapshot when HA is offline) |
| `GET api/ha/entities` | Home Assistant entities for Screen Designer autocomplete (`?domain=` optional; never includes coordinates) |
| `GET api/voice-access` | voice access (D69): every HA entity (`entity_id`, `name`, `domain`, `area_id`, `device_id`, `on`, `room`, `names`, `via` `listed`/`area`, `security` (safe-mode class), `category`, `hidden`, `aliases`, `missing`), HA's `areas` and `devices`, the file's `rooms`, `missing` (lights, switches and covers in an area voice already uses that it can't use) and `problems`. HA's registries come from the voice engine (read now, at most every 30 s; `source: ha`), else its saved snapshot (`saved`) |
| `PUT api/voice-access` `{changes: [{entity_id, on, names?, room?}]}` | turn entities on or off for voice and set their spoken names: written into entities.yaml (comments kept), checked, kept in the history, then the voice engine reloads it between turns. Accepts `dry_run`. An `agents`-scoped token can call it, but can't turn on a script. Never changes safe mode or a `security:` |
| `GET api/voice-access/import` | Home Assistant's "Exposed to Assist" list as a proposal: `add` (exposed there, not used by voice, with HA's aliases as names), `already`, `only_here`. Nothing is applied |
| `GET api/settings/home-assistant`, `POST api/settings/home-assistant/test` | the page or a whole-API token (D137): the link's state (`connected`, `version`, `url`, `ha_entities`, `voice_entities`, `entity_error`, `token`: `environment`/`store`/`missing`, never the value), and a fresh round trip |
| `GET api/settings/secrets`, `PUT api/settings/secrets/<NAME>` `{value}` | secrets: status only; set (the page or a whole-API token, D137; never a scoped one) |
| `GET api/settings/people`, `PUT api/settings/people/<key>` `{say, aliases, role, phone: {notify, platform}, logins}`, `DELETE api/settings/people/<key>` | the household's people (people.yaml): the page or a whole-API token (D137), never a scoped one. A save is checked like any config save, kept in the history and reloads the voice engine; a scoped token can't restore a people.yaml version either |
| `GET api/settings/voices`, `POST api/settings/voices/<person>/enroll?clips=<bytes,...>` (16 kHz PCM16, back to back), `DELETE api/settings/voices/<person>` | speaker recognition: who is enrolled; enroll from recordings; delete (the page or a whole-API token, D137) |
| `GET api/screens` | each screen: enabled, topic, pages, whether the screen engine has seen it |
| `GET api/screens/<name>`, `PUT api/screens/<name>` `{doc}` | one screen. `?dry_run=1` (or `"dry_run": true`) checks and writes nothing |
| `POST api/screens/<name>/validate` `{doc}` | the same checks, nothing written: 200 `{ok}` or 422 `{error}` |
| `GET` / `PUT api/screens/<name>/pages` `{pages}` | the pages. PUT accepts `dry_run`. A save reloads the screen engine, not the voice engine |
| `POST api/screens/<name>/pages/validate` `{pages}` | check a new page list, nothing written |
| `PUT api/screens/<name>/settings` `{settings}` | brightness, sleep, paired voice, protocol, enabled, `ha_legacy_panel` (D127), `alert_quiet` (D136), `greeting` (D151). `dry_run` works here too |
| `POST api/screens/<name>/preview` `{page, doc?}` | the protocol 1.0 commands for a page, including a draft. Nothing is published |
| `POST api/screens/<name>/show` `{page}` | ask the screen engine to show that page (422 while the screen is disabled) |
| `POST api/screens/<name>/ring` | show the doorbell page even during quiet hours (a test ring) |

Every change answers `{"ok": true, "saved": {history entry}}`. A voice-agent save also has `reload` (the voice
engine, between turns; `reload.pending` means a conversation is under way). A screen save has `screens` instead:
the screen engine on 127.0.0.1:8791 reloads, and the voice engine is not touched. The history entry is the backup
(the files before and after). A `screens`-scoped token can read and restore only `screens/` files.

The voice engine's control API (`127.0.0.1:8790`, `Authorization: Bearer <run/control.token>`): `POST /reload`,
`GET /status`, Home Assistant (`GET /ha/status`, `POST /ha/test`, `GET /ha/catalog[?fresh=1]`, `GET /ha/assist`,
`GET /ha/areas`, `GET /ha/entities`), the chat (`POST /chat`, `POST /chat/audio`, `GET /chat/stream` websocket, `POST /speak`), `POST /screen-mute`
`{satellite, state}` (null state toggles), and pairing: `GET /pair/pending` (with the server's short `pin`),
`GET /pair/slots?voice=&screen=&hw=`, `POST /pair/<id>/approve` `{code, device, voice, screen, by, replace}`, `POST /pair/<id>/reject`, `GET /pair/tokens[?device=]`,
`DELETE /pair/tokens/<tid>`, `DELETE /pair/tokens?device=`. The screen engine's control API is `127.0.0.1:8791` with the same
token: `GET /status`, `POST /reload`, `POST /show`, `POST /ring`, `POST /mute`, `POST /preview`. Neither is
reachable from outside the container.

Screen config is `screens/<name>.yaml`. See [screens.md](screens.md). Not live until a screen is cut over
([deploy.md](deploy.md#moving-screens-from-the-old-add-on)).

### Photos (`photos.yaml`)

The photo screensaver's source and the albums it shows, for every screen set to Photos ([screens.md](screens.md#the-photo-screensaver)).
Written by the page (Settings > Integrations > Immich) or `PUT api/photos`; album ids only, never names, and never in a repo.

```yaml
source: immich
immich:
  url: https://photos.example.lan
albums: [<album id>, ...]
season_days: 21   # photos taken within this many days of today's date in earlier years come first; 0: off
```

`season_days` (0 to 120, default 21): up to 3 in 4 of each batch come from photos taken within that many days of
today's date in any earlier year (Immich's taken date, from EXIF), the rest from the whole of the albums (D77).

API: `GET api/photos` (the server, the album ids, `season_days`, and where the key is: `store`, `environment`,
`other server` (a key for another address, not used) or `missing`, never the key), `PUT api/photos`
`{url, key?, albums, season_days?}`, `POST api/photos/albums` `{url?, key?}` (connects and lists the server's albums
with their names and counts, to pick from; without a key it uses the stored one, and only for the server it was
entered for). A screens-scoped API token may read, change `albums` and `season_days`, and list the saved server's
albums; the server and the key are for a signed-in person or a whole-API token (D75, D137).

## Secrets

Environment first, then `data/secrets.yaml` (mode 600). Known names: `ADMIN_PASSWORD`, `OIDC_CLIENT_SECRET`,
`OPENROUTER_API_KEY`, `ELEVENLABS_API_KEY`, `FISH_AUDIO_API_KEY`, `TOMTOM_API_KEY`, `HA_TOKEN`, `HA_SCREENS_TOKEN`, `MQTT_HOST`,
`MQTT_USERNAME`, `MQTT_PASSWORD`, `DEVICE_TOKENS`, `API_TOKENS`, `FASTMAIL_CALDAV_USERNAME`,
`FASTMAIL_CALDAV_PASSWORD`, `GITHUB_ISSUES_TOKEN` ([bug reports](#bug-reports-by-voice)), `IMMICH_API_KEY`, `IMMICH_KEY_URL`.
`MCP_TOKEN_<SERVER>` (one per MCP server, set under Settings > MCP servers) and `CAR_LOGIN_<CAR>` are read from the
store by the voice engine at each use and never put in an environment ([MCP servers](#mcp-servers)).
`IMMICH_API_KEY` is Homespeak's own read-only Immich key (`album.read`, `person.read`, `asset.read`, `asset.view`;
made in Immich for Homespeak alone, so it can be revoked alone). It is set with the server under Settings > Integrations > Immich
(`PUT api/photos`, signed in or with a whole-API token), stored with `IMMICH_KEY_URL`, the server it was entered for, and sent only there; the
screen engine reads it at once (the store first, then the environment, where both must be set). A new server address
without a key clears both (D75). `IMMICH_KEY_URL` is never set on its own (`PUT api/settings/secrets/IMMICH_KEY_URL`
is refused, as `HA_URL` is). An API token can't move `MQTT_HOST` while `MQTT_PASSWORD` is set: clear the password,
move the host, set it again; nor Home Assistant's address while `HA_SCREENS_TOKEN` is in the server's environment (D137).
`HA_SCREENS_TOKEN` is the screens' Home Assistant token: for now the voice user's (D33), later the user
`homespeak-screens`. The MQTT values are
the login `home-mqtt-homespeak` (`MQTT_PORT` defaults to 1883 and is not a secret). They start nothing on their
own (D124): `HA_MQTT=on` in the environment publishes the devices to Home Assistant by MQTT discovery
([deploy.md](deploy.md#devices-in-home-assistant-mqtt-discovery)) and takes the alerts Home Assistant publishes on
`homespeak/alert` and `homespeak/alert/clear` ([deploy.md](deploy.md#alerts-from-home-assistant-by-mqtt-189-d130-d141), #189, D141; `MQTT_ALERT_TO`,
optional, is where one without `to` goes: device IDs or areas, comma separated, or `all`: for a banner every screen that
can show it, D135, for a text alert every screen), `SCREENS_MQTT=on` drives protocol 1.0 screens.
Leave the screen values unset until they are approved: the screen process does not connect without them, and it never uses
`HA_TOKEN` or another client's MQTT login. The supervisor gives each process the store's values where the
environment has none, so a secret set on the page applies when that process next starts.
