# Phase 0: status and how to run it

Design: [homespeak-hardware/docs/voice-assistant-design.md](https://github.com/TaskTask/homespeak-hardware/blob/main/docs/voice-assistant-design.md).
Wire protocol: [protocol.md](protocol.md). Deploying: [deploy.md](deploy.md).

## What's built (Dec 12 2026)

What a user can say, and what is live or untried, is kept in the README's
[What it can do](../README.md#what-it-can-do); this table is the parts.

| Part | State |
|---|---|
| Server: config, device and screen WebSockets, web page (admin password) | Done, tested |
| HA client (WebSocket, reconnects, snapshot fallback) and `voice-ents` | Done. `entities.yaml` (23 entities: bedroom, bathroom, closet) checks clean against live HA |
| Chain brain: Scribe realtime STT → Claude via OpenRouter → ElevenLabs TTS | Done. Evaluated live end to end: speech in, Scribe streaming STT, Claude, Flash TTS |
| Realtime brain (OpenAI Realtime protocol, OpenRouter's Realtime API) | Done against a local fake. Live runs blocked: OpenRouter returns 403 for the account |
| Tools: HA control/state (safe mode for locks and garage doors: status, lock and close only), timers (ring until stopped), alarms with snooze, timers until a clock time, web search (untrusted, gates side effects), sleep sounds with a sleep timer, weather (HA forecast, web search fallback), reminders (spoken with a chime), shopping list (HA to-do), calendar (read-only; event text untrusted), morning brief after a morning alarm, good night routine (bedroom only so far), music on HA speakers (none listed yet) | Done, tested. Alerts and voice stop not yet tried in the room; web search failed in the last live run and its fix (fc0b2d8) is unconfirmed |
| Turn log (SQLite + 14 days of audio), ratings, eval harness, fake HA, 288 text cases | Done. Judged and scored (judge rubrics, WER, latency budgets, baselines); re-recorded Dec 14, 288/288 for the default agent and for Rocky, and CI replays both |
| Laptop client (`voice-laptop`) | Done, unit-tested and tested against the real hub in-process; run against the live server for the spoken prompt runs (Dec 12) |
| macOS app (`voice-mac`, [clients/macos](../clients/macos/README.md), #18) | Built (Dec 13): Swift menu bar app, voice-processing echo cancellation, the screen's view in a popover. Protocol, framing, mixer, sounds and timer display unit-tested on CI (macOS 15, Xcode 16.4); release `macos-v0.1.0`. Server side (`caps.display`, `timer.snooze`) tested in pytest, not deployed. Not yet run on a Mac |
| Voice agents (#27): shared base prompt + persona + voice per agent, per-device choice; `default` and `rocky` (Fish Audio TTS) | Done, tested. Rocky passes the text evals (288/288, Dec 14 re-record; CI replays them with `--agent rocky`). Not tried in the room |
| Sleep sounds: `.nsnd` tooling, ocean (118 s) and rain (75 s), local-only overrides | Done. Nobody has listened yet |
| Screen overlay (homespeak-hardware) | Done, native tests and device build pass. Its settings for the live server are in deploy.md; not yet confirmed working on the nightstand |
| Container: image (CI to GHCR), compose, secrets plan | Deployed (Dec 11 2026); runs ce1374a (Dec 13). See [deploy.md](deploy.md) |

All model access is through one OpenRouter key; ElevenLabs is used for the chain's speech in and out.

## Eval results

Latest (Dec 14 re-record, chain-haiku, 288 text cases): 288/288 for the default agent and 288/288 as Rocky, from
`evals/replay/` (baselines in `evals/baselines/`). Recording it found that no recipe ever reached the screen (the
400-token answer cap cut show_recipe's arguments off; now 2000), and three prompt gaps, fixed in `prompts/base.md`:
a longer "stop listening" got a speech back, "play it on the display" dropped the speaker, and a "yes" after a
safe-mode refusal sometimes got just "Okay.". How to re-record: the README's Evals section.

The results below are from the Dec 11 set of 97 cases (the first scored run on fc0b2d8 passed 154/159 text cases
with chain-haiku).
97 cases: 92 text cases plus 5 audio cases (`say:`, mixed over the ocean sound), which need ElevenLabs.
Fake HA, fake web search, the eval clock fixed at 22:30 on a Thursday. Live text runs, Dec 11 2026:

| Brain | Passed | Cost per run | Time to action p50 / p90 | Time to reply done p50 / p90 |
|---|---|---|---|---|
| chain-haiku (Claude Haiku 5.5) | **92/92** | $0.015 | 735 / 1504 ms | 1315 / 2224 ms |
| chain-sonnet (Claude Sonnet 5.5) | **92/92** | $0.24 | 917 / 1134 ms | 1510 / 2031 ms |
| chain-opus (Claude Opus 5.5) | 91/92 | $0.46 | 1398 / 1772 ms | 2450 / 3143 ms |
| chain-gemini-flash (Gemini 3.8 Flash) | 90/92 | $0.25 | 2194 / 2830 ms | 3773 / 4602 ms |

Times are from the end of speech, measured in text mode, so STT and TTS time aren't included. Haiku and Sonnet
were re-run after a prompt fix: both had once turned "the lamp" into "my lamp", and now pass every case. The
Opus and Gemini runs were before that fix. Opus missed "all the lights off", turning off the bedroom but not the
bathroom vanity and the closet. Gemini Flash gave no reply when refusing the front door, and didn't set the volume
to its cap.

**Recommendation:** keep chain-haiku as the live brain and chain-sonnet as the fallback. Haiku passes everything at
1/16 of Sonnet's cost, with the best p50. Sonnet has the tighter p90 and is the safer pick for odd phrasing.

### Live speech (Dec 11 2026)

`voice-eval run --brain chain-haiku --live --speech live --say-all`: every case spoken. The utterance is synthesised
with Flash TTS, then streamed in real time (20 ms frames, 1 s trailing silence) through Scribe realtime
(`scribe_v3_live`, VAD commit at 0.5 s silence). It then goes to Claude Haiku, and the reply is spoken with Flash
(`eleven_flash_v2_5`, pcm_16000).

- **Passed 97/97** (99 spoken turns). The 5 audio cases, mixed over the ocean at volumes 3 and 8, passed 5/5.
- **STT accuracy:** 93 of 99 transcripts matched word for word. The other 6 differ only in how numbers are written
  ("20%" for "20 percent", "two" for "2", "7:00 a.m."), and every tool call was still right. Raw WER: mean 1.4%,
  semantic errors 0. These are clean synthetic voices, so real voices from the bed will do worse; capture some.
- **Latency, p50 / p90 (ms):**

| Stage | p50 | p90 |
|---|---|---|
| End of speech → Scribe commit | 752 | 848 |
| Commit → first LLM token or tool call | 774 | 1462 |
| End of speech → HA action (41 turns) | 1549 | 2262 |
| End of speech → first reply text | 2168 | 3139 |
| First reply text → first TTS audio | 269 | 373 |
| **End of speech → first audio** | **2479** | **3382** |

  Where the time goes: about 0.75 s is Scribe waiting out 0.5 s of silence; most commands need two LLM calls (the
  tool call, then the reply after its result); Flash's first chunk takes under 0.3 s. Things to try: a 0.3 s
  silence threshold, speaking a short reply in the same LLM call as the tool call, and not waiting for the HA result
  before speaking simple on/off confirmations.
- **Cost:** OpenRouter $0.0147 for the run (99 turns, about $0.00015 a turn). ElevenLabs: about 2,100 characters of
  test-utterance TTS (one-off, now cached), 3,740 characters of reply TTS (about 38 a turn), and about 4.5 minutes
  of streamed STT audio. The key can't read the account's usage (`/v1/user/subscription` returns 401), so ElevenLabs
  cost isn't measured; check the ElevenLabs usage page for Dec 11.

Realtime brains (gemini-live, gpt-live, eleven-rt): not run. OpenRouter answers the WebSocket handshake with
`403 Realtime is not available for this account`.

## Running things

```bash
pip install -e ".[dev,sounds,laptop]"
pytest -q                                            # 327 tests
voice-ents check                                     # entities.yaml against live HA (needs HA_URL, HA_TOKEN)
voice-eval run --brain chain-haiku --text-only       # needs OPENROUTER_API_KEY; add ELEVENLABS_API_KEY for audio cases
voice-eval run --brain chain-haiku --speech live --say-all   # every case spoken, streaming STT + TTS in real time
voice-eval run --brain chain-haiku --replay          # from the answer cache, no keys
voice-sounds build && voice-sounds info              # build/sounds/*.nsnd
voice-sounds play ocean --seconds 60                 # listen on this machine
voice-server token voice-laptop                        # a device token and its DEVICE_TOKENS entry
voice-server run                                     # the server on :8765 (ws://) and :8766 (wss://)
voice-laptop --list-devices
voice-laptop --input ReSpeaker --output <speakers> --server ws://<server>:8765
```

Locally, `OPENROUTER_API_KEY` and `ELEVENLABS_API_KEY` in the environment supply the keys. The deployed server
gets them from its own environment.

### Laptop client on the Surface Book (ReSpeaker as the mic)

```bash
git clone https://github.com/TaskTask/homespeak && cd homespeak
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[laptop]"                             # includes the wake word (onnxruntime); no openwakeword
voice-laptop --fetch-wake-model --wake-model hey_jarvis   # optional: download the wake-word models now
voice-laptop --list-devices                            # find the ReSpeaker and the laptop speakers by name
# 1. VAD calibration, no server needed: 60 s with the room as it is at night (radio/TV on is realistic too)
voice-laptop --input ReSpeaker --record 60 --record-out quiet.wav
# 2. Against your server (its address and pin as below; the token from voice-server token):
export VOICE_DEVICE_TOKEN=<token from voice-server token voice-laptop>
voice-laptop --input ReSpeaker --output "<laptop speakers>" --wake-model hey_jarvis --wake-threshold 0.5 --wake-patience 3
#    needs the server and its certificate pin (#19): --server wss://<server>:8766 --tls-pin <sha256 from
#    voice-server tls>, or put them in the config file below
#    Enter = talk (or silence a ringing timer or alarm), c+Enter = cancel, q+Enter = quit
#    A ringing timer also stops by voice: say "stop" or "OK" in the quiet between the beeps
#    "Stop listening", "never mind", "that's all" or "goodbye" end the conversation at once (no reply, no follow-up)
```

**Server and pin.** The client has no built-in server or pin. It connects to the `wss://` server it is given and
accepts only the certificate whose SHA-256 is the pin it is given (`voice-server tls` prints it, as does the server's
log); a server showing another certificate is never connected to. Give them with `--server`/`--tls-pin`, `VOICE_SERVER`/`VOICE_TLS_PIN`,
or `~/.config/nightstand-voice/laptop.toml` (`--config` or `VOICE_CONFIG` for another path), in that order:

```toml
server = "wss://homespeak.example.lan:8766"
tls_pin = "<64 hex digits from voice-server tls>"   # colons and either case are fine
```

Plain `ws://` (port 8765) is refused unless asked for with `--allow-plain` (`VOICE_ALLOW_PLAIN=1`,
`allow_plain = true`): it sends the token and the room's audio in clear, and only works while the server keeps
`VOICE_PLAIN` on (the live server has it off since Dec 14 2026).

The ReSpeaker opens as 2 channels at 16 kHz and the client uses channel 0. With `--wake-model hey_jarvis`, a local
wake word replaces Enter. The detector is fed all the mic audio, during turns too, and hits during a turn are
ignored: fed only between turns, it kept the wake word that opened the last turn and fired again as soon as that
turn ended.

**The activation sound** (D59). On a wake it accepts (and on Enter), the client plays the chime the server named in
`config.wake_sound` (the Devices page's "Activation sound" for this device, quieter or off at night) at once, and
logs `wake sound: soft at volume 5` when it changes. It ignores the wake word from the chime until 0.2 s after it (no echo
cancellation), but sends the mic as it is, so a request said in one breath comes through (`--wake-sound-gate`
silences the mic during the chime too, as the first version did). Nothing plays for a wake under the
server's `min_wake_score`, while muted, during a turn, or when Enter stops a ring; an older server sends no
`wake_sound` and nothing plays ([protocol.md](protocol.md#the-wake-sound)).

The wake word needs nothing beyond `pip install -e ".[laptop]"`. That installs onnxruntime, and the client runs
openWakeWord's models on it directly (`src/homespeak/voice/laptop/wakeword.py`). The `openwakeword` package isn't
used, because on Linux it requires `tflite-runtime`, which has no wheel for Python 3.12 or later. The three model
files (`melspectrogram.onnx`, `embedding_model.onnx`, `hey_jarvis_v0.1.onnx`, from openWakeWord's v0.5.1 release)
download on first use into `~/.cache/homespeak/openwakeword` (`HOMESPEAK_WAKE_MODEL_DIR` for another folder) and
are checked against pinned SHA-256 hashes. To fetch them ahead of time, for a machine that starts without network:
`voice-laptop --fetch-wake-model --wake-model hey_jarvis`.

**Built-in wake words.** `--wake-model` takes three names: `hey_jarvis`, `alexa` and `hey_mycroft`, each a model
file from the same v0.5.1 release (`alexa_v0.1.onnx` and so on) with its own pinned hash. They are the three that
microWakeWord also has, so the voice board will share the same names. Switching is the name alone, e.g.
`--wake-model alexa`; the new file downloads on the next start, or ahead of time with
`voice-laptop --fetch-wake-model --wake-model alexa`. All three are openWakeWord's pre-trained models and share its
CC BY-NC-SA 4.0 licence (non-commercial use only).

**Using another model.** Any openWakeWord `.onnx` model works by path: `--wake-model ~/models/computer.onnx` (the
wake word is named after the file), including openWakeWord's own `hey_rhasspy_v0.1.onnx` from the v0.5.1
release. The MIT-licensed community
[home-assistant-wakewords-collection](https://github.com/fwartner/home-assistant-wakewords-collection) has about
119 English ones under `en/`, such as `computer`, `hey_house` and `ok_computer`. Quality varies: run one for an
evening and watch for false wakes before keeping it, and raise `--wake-threshold` or `--wake-patience` if it
fires on the TV.

`--wake-threshold` (default 0.5) is the score an 80 ms chunk needs, and `--wake-patience` (default 3) is how many
chunks in a row must reach it. The server also ignores any wake below its `turns.min_wake_score` (0.5).

### The macOS app (voice-mac)

The menu bar app in [clients/macos](../clients/macos/README.md) is a second satellite for trying things from the
MacBook, with its own mic and speakers (no ReSpeaker). Setup:

```bash
voice-server token voice-mac       # keep the token safe, add the voice-mac=<sha256> entry to DEVICE_TOKENS
```

Then install `NightstandVoice.app` from a `macos-v<version>` release (or build it: [clients/macos](../clients/macos/README.md)),
open it (right-click › Open the first time), allow the mic, and paste the token in its Settings. ⌥ Space (hold) or
a click on the menu bar icon starts a turn. It is in the bedroom with no side and no screen: it shows the screen's
messages itself.

## Local-only sounds

`sounds.local.yaml` (git-ignored and docker-ignored) overrides or adds sounds for listening tests with audio we may
not ship. It currently points ocean at White Noise Ambience's Ocean Waves, "rain" at Rain on Porch, and adds beach
and four more rains. Builds go to `build/sounds-local/`. The evals, the Docker image and CI only ever use the
committed sounds. See [sounds/LICENSES.md](../sounds/LICENSES.md).

## What the owner needs to do

1. **OpenRouter Realtime:** enable Realtime (public alpha) for the OpenRouter account the server uses,
   or say to drop the realtime brains for now. OpenRouter's model pages also say Gemini 3.8 Live and GPT Live 1
   don't take tools, which would rule them out as brains here.
2. **HA token:** the server uses an existing Home Assistant token for now; a dedicated `voice` user is
   still open.
3. **Listen:** `voice-sounds play ocean` (and rain and the local ones) on a laptop now; on the real speaker at
   night volume once one is attached to the ReSpeaker. Pick the default "rain".
4. **Rooms:** which rooms besides bedroom, bathroom and closet should voice see.
5. **Screen:** confirm the overlay works on the nightstand (its voice server URL and token are in deploy.md).
6. **Try it from the bed:** a timer and an alarm ringing and stopped by voice, snooze, and a web search question.
7. **The Mac app (#18):** `voice-server token voice-mac`, keep the token safe, add its hash to `DEVICE_TOKENS`, deploy
   this commit, and try the app on the MacBook (talk, a timer ringing and stopped from the popover and by voice,
   snooze, a sleep sound with a sleep timer, a refusal).

Still: do not flash the ReSpeaker Lite's I2S firmware yet (see README).
