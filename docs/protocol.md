# Wire protocol

Protocol version **1.9** (see [Versions](#versions)). Two WebSocket endpoints on the voice server, on two ports
(see [TLS and the certificate pin](#tls-and-the-certificate-pin)): `wss://<host>:8766` (TLS, the way every client
should connect) and `ws://<host>:8765` (plain, only while clients move to TLS):

| Endpoint | Who | Auth |
|---|---|---|
| `GET /v1/device?name=<device>` | the voice satellite (the ReSpeaker board later; `voice-laptop` and the Mac app `voice-mac` now) | `Authorization: Bearer <token>` |
| `GET /v1/screen?name=<screen>` | the nightstand screen (ESP32-P4) | `Authorization: Bearer <token>` |
| `GET /v1/pair` | a device with no token yet, asking to pair ([Pairing](#pairing)); wss:// only | none: a person approves it on the Devices page |

Tokens: either typed in, or handed out by [pairing](#pairing). `voice-server token <name>` prints a random token
and the `name=sha256` entry to add to `DEVICE_TOKENS` (the server only stores hashes). A paired device's token is
kept as a hash in the data directory and may use the voice and screen names it was paired for; both kinds work side
by side. Device names come from `devices:` in voice.yaml; screen names from each device's `screen:`. The token is
checked before the name, so a token that doesn't open the name gets **401**: a bad token, a revoked one, a removed
device's (its paired tokens go with it), and a name no device has. A device can take three 401s in a row as "removed
from Homespeak, pair again". **404** (unknown name) comes only with a token that does open the name while no device
has it: a `DEVICE_TOKENS` entry left behind after its device was removed, or a server with `allow_open`. A token
revoked on the Devices page closes the links it opened with code **4004**; the device's reconnect then gets 401.

One link per device name: a new `/v1/device` link closes the open one with code **4005** (`another link for this
device took over`), so a device back from a restart doesn't wait for its old link to time out. From another address
that is two devices with one token, or someone else holding it: the server logs a warning and the Devices page shows
it for an hour (#24). A device name may open **6** links a minute; another upgrade gets **429** (`too many
reconnects`) until the oldest of them is a minute old. A client should take 429 like any failed connect and back off,
not as a reason to pair again.

Also HTTP: `GET /sounds/<id>.nsnd` (sleep-sound files, no auth: they're public-domain audio), `GET /healthz` and
`GET /tls/cert.pem` (the server's certificate, public) on both ports. The web page and `/api/*` need the admin
password: a browser signs in at `/signin` (a form; the session is shared with core's page on 8780, see
[config.md](config.md#the-web-page-core-port-8780)), a script sends HTTP Basic with `ADMIN_PASSWORD` (there is no
Basic challenge, so a browser never shows a password pop-up) and, with TLS on, are served only over `https://<host>:8766`: on the plain
port a GET is redirected there (308) and anything else is refused (403), so the password and the turn audio never
cross the LAN in clear.

## TLS and the certificate pin

(#19.) The server terminates TLS itself (aiohttp) on its own port, `server.tls.port` in voice.yaml (8766;
`VOICE_TLS_PORT`). The certificate is self-signed and **pinned** by every client; no CA, public or private, is
involved, and clients don't check names (the pin is stricter).

- **The certificate.** Made by the server on its first start with TLS on, in the data volume
  (`/data/tls/cert.pem`, `key.pem`, the key mode 0600 and never leaving the server): ECDSA P-384, signed with
  SHA-384, valid for 20 years, `CA:TRUE` (so TLS stacks that want a trust anchor take it as its own root),
  extended key usage serverAuth, and subject alt names for the host of `VOICE_PUBLIC_URL`, `VOICE_TLS_HOSTS`
  (comma-separated) and localhost. It is never renewed or replaced by the server; a new one (after deleting
  `/data/tls` or losing the volume) means pinning again on every client.
- **The pin** is the SHA-256 of the certificate's DER bytes: 64 hex digits, the same value as
  `openssl x509 -noout -fingerprint -sha256` and a browser's "SHA-256 fingerprint" (with colons). Clients accept
  either form and any case. It isn't secret. The server logs it at every start (`tls: ... certificate pin
  (sha256) AB:CD:...`), `/healthz` has it (`tls.pin`), and `voice-server tls` (in the container:
  `docker exec nightstand-voice voice-server tls`) prints it with the PEM.
- **A client** either compares the SHA-256 of the certificate the server presents with its pin (laptop client,
  Mac app, scripts), or holds the PEM as its only trust anchor (an ESP32's mbedTLS) and checks the pin of that PEM
  once when it is provisioned. Either way, the check happens in the handshake, before the bearer token is sent.
  A wrong pin never connects; there is no "trust on first use" and no fallback to ws://.
- **TLS versions.** TLS 1.3, or 1.2 with ECDHE and AES-GCM or ChaCha20 only (for an ESP32 build without 1.3).
- **Sounds.** A device gets `sound.fetch` URLs on the origin it connected to: `https://<host>:8766` on wss://, so
  the file comes over the same pinned TLS, and `http://<host>:8765` on plain ws:// (1.8; before, `VOICE_PUBLIC_URL`).
  Clients fetch from nowhere else ([Sound downloads](#sound-downloads)).

**Moving every client to TLS.** `server.tls.plain` (`VOICE_PLAIN`, default true) keeps ws:// open beside wss://.
The server logs once per link `... is on plain ws://; move it to wss://`, and `/healthz` lists the links still on
ws:// in `tls.plain_links`. When that list stays empty, set `VOICE_PLAIN=false`: the plain port then serves only
`/healthz` (the container's healthcheck), `/sounds/` and `/tls/cert.pem`, and refuses `/v1/*` with 403.

## Versions

(#21.) A version is `{"major": M, "minor": N}`. The major changes only when a peer that speaks the old one would
misread the new one (a message or field changes meaning, framing changes); adding a message or an optional field is
a minor change, since both sides ignore what they don't know. This document is 1.14 (1.14 added `by` to the device's `turn_end`, what ended the turn there; 1.13 added `diag`'s `drop`, why the last link ended, and `heap_min_during`, what was going on at internal RAM's low point, and the `diag` message's `music_started` and `music_stopped`; 1.12 added `show: banner` and `show_s` to the screen's `notice`, a banner alert, #185; 1.11 added `caps.screen{w, h, touch}`, `caps.ota` and `caps.timers` to the device `hello`, [What a device can do](#what-a-device-can-do); 1.10 added the device's `diag` message, its health while linked, and `diag`'s `heap_largest`, #166; 1.9 added music on the device: `caps.media`, `media.play`, `media.pause`, `media.resume`, `media.stop`, `media.volume` and `media.state`, [Music](#music); 1.8 added `sound.fetch`'s full
`sha256` and made its same-origin URL a rule, [Sound downloads](#sound-downloads); 1.7 added a voice device's `caps.notices`: alerts
and `doorbell` for its LED ring; 1.6 added the screen's `show`, `hide`
and `view`, for the built-in timer view; 1.5 added the screen's `notice`,
`notice.close` and `notice.ack`, for alerts; 1.4 added the wake pre-roll:
`wake`'s `pre_ms`, turn-0 mic frames after a wake, `caps.preroll` and `turn_reject`'s `low_score`, [The
pre-roll](#the-pre-roll); 1.3 added the device `hello`'s optional `board` and `variant`, for the firmware check, and
`diag` and `caps.playout_s`; 1.1 added the screen's
`mute.set` and the `device`/`screen` fields of `mute`; 1.2 added `min_wake_score` and `wake_sound` to the device's
`config` and the `config` message, [The wake sound](#the-wake-sound), the pair `hello`'s optional `model` and the
device's `sound.dropped`; an older peer just ignores them).

- The device sends `proto` in `hello`; the server answers with its own in `welcome`. If the majors differ, the
  server closes the link with code **4001** and a reason such as `protocol 2.0 not supported; server speaks 1.0`.
  A device should show or log the reason and not retry until it is updated (the server would refuse again). A
  device that sees another major in `welcome` should also stop.
- A `hello` without `proto` (clients from before versions) is taken as 1.0, with a warning in the server log.
  It will be refused from 2.0.
- **`hello` comes first.** Anything other than `hello`, `ping` or `pong` before it, a text message or audio, closes
  the link with code **4002** (`hello must come first ...`).
- **Mic frames are exactly 640 bytes of PCM** (20 ms, plus the 4-byte header). Any other size closes the link with
  code **4003** (`mic frames must be 640 bytes of PCM (got N)`): the VAD, the speech-start count and the quiet
  timer all count frames as 20 ms. Malformed binary frames (shorter than the header, odd PCM length, unknown kind)
  are still dropped silently.
- The screen link: the server's `hello` to the screen carries `proto`. A screen may send its own
  `hello{proto, fw}` (optional in 1.0); another major closes the screen link with 4001. A screen should check the
  server's major in the server's `hello` and stop if it differs.

Close codes 4000-4999 are the server's (4005: another link for the device took over, see above; 4006: its voice or display was turned off, [Pairing](#pairing)); the reason is
UTF-8, at most 123 bytes.

## Pairing

(docs/screen-protocol-2-only.md, step 1.) A device that has only Wi-Fi finds the server and gets its own token
with one approval on the web page; nothing is typed into the device.

**Finding the server.** The voice engine advertises `_homespeak._tcp` over mDNS: port 8766 (wss://), TXT `v=1`,
`pin=<first 16 hex digits of the certificate's SHA-256>` (the same pin as above, lower case) and `name=<the
server's name>`. A device browses for it once Wi-Fi is up; a typed URL still wins. It fetches the certificate the
server presents, checks that its SHA-256 starts with the advert's `pin`, and from then on talks only to that
certificate (trust on first use, confirmed by the approval below). The advert is on by default
(`HOMESPEAK_MDNS=off` turns it off; [deploy.md](deploy.md#mdns-the-_homespeak_tcp-advert) for containers). A
device pinning on first use this way trusts whichever server answered the advert, so it shows that server's short
pin with its code for the person approving to compare.

**The pair link.** `GET /v1/pair` over wss:// only (refused with 403 on ws://, and so when TLS is off, since the
token comes back on it), no
`Authorization`. The device sends first, within 10 s:

| Device → server | Fields |
|---|---|
| `hello` | `proto{major,minor}`, `hw` (the device's permanent ID, from its hardware, e.g. `nightstand-` and the last 6 hex digits of the MAC: 1-64 of `a-z 0-9 _ -`, starting with a letter or digit; it becomes the device's slot name, below), `kind` (`voice`, `display` or `both`), `fw`, `name` (a suggested label, at most 40 printable characters; default the `hw`), `model`? (1.2, optional: the hardware, 1-32 of `a-z 0-9 _ -`, e.g. `satellite1`; the Devices page names it, and says the device speaks its code; anything else is ignored) |
| `ping` | answered with `pong` (the server also pings every 10 s and drops a link silent for 30 s) |

| Server → device | Fields |
|---|---|
| `pair.code` | `code` (6 digits: show it), `pin` (the first 16 hex digits of the certificate's SHA-256: show it beside the code), `id`, `expires_in` (s, 600), `proto` |
| `pair.ok` | `token` (keep it: it is never sent again), `device` (the logical device), `voice` (the name for `/v1/device?name=`: always the `hw`, or null), `screen` (the name for `/v1/screen?name=`: always the `hw`, or null), `pin` (the full 64-hex pin: store it as today). The link then closes with 1000. A device may refuse a `pair.ok` whose `voice` or `screen` isn't its `hw` |
| `pair.rejected` | then close **4010** |
| `pair.expired` | not approved in 10 minutes, or the same `hw` asked again; then close **4011** |
| `pair.refused` | `reason`; then close **4002** (hello didn't come first), **4003** (a bad field), **4001** (another major) or **4029** (too many waiting) |

The Devices page shows "*name* wants to pair, code *123456*" with Homespeak's own short pin. Someone signed in
(password or OIDC; no API token of any scope) compares the code and the pin with the device's (a device paired by a
rogue server shows that server's pin, so the pin is what catches a spoofed advert), picks a new or existing logical device, its voice and/or display
slot, a friendly name and the area, and approves; or rejects.

**The `hw` is the slot name** (decisions.md D46). A paired device's voice and display slots are named by its `hw`,
never by its friendly name or anything typed: it connects as `/v1/device?name=<hw>` and `/v1/screen?name=<hw>`, its
token opens only that name, and its screen's config is `screens/<hw>.yaml`. A new device's ID is the `hw` and its
friendly name ("Bedroom") is only a label on the Devices page. Pairing onto an existing device sets the slots it
pairs for to the `hw` (a display slot keeps its pages: they are copied to `screens/<hw>.yaml` unless that file is
already there); whoever held the slot's old name counts as holding the slot. With no device picked, a device whose
slot already is that `hw` is the one paired, not a new one. The device then connects to `/v1/device` or `/v1/screen` with
`Authorization: Bearer <token>` like any other device (a device with `both` uses the one token on both). A slot
another paired device already holds needs an explicit Replace on the page (that device's token is revoked and its
link closed first); a name in `DEVICE_TOKENS` can't be paired over. If the engine can't approve after the page saved
the device (it left, or the request expired), the save is undone.

**Limits.** At most 5 new pair links per address in 10 minutes (more get HTTP 429 before the upgrade), 2 waiting
per address and 16 in all; a request lives only as long as its link and never longer than 10 minutes; nothing is
approved without a person. Pairing the same `hw` again replaces its earlier token (its links close with 4004);
removing the device, or revoking its token on its editor page, does too. Turning the device's voice or display off
keeps its token, and so does moving the hardware's voice or screen to another device, which the token then follows
(D143); another board paired onto the device's slot revokes it. A voice or screen turned off stops linking at once:
its link closes with **4006** and a new one gets 404 (not 401) until it is turned on again. A paired device's voice or screen id is
its `hw`: changing it by hand on the editor page leaves the device unable to connect until it pairs again.

Text frames are JSON objects with a string `"t"`. Unknown `t` values are ignored by both sides, so either side
can add messages without breaking the other. Either side may send `{"t":"ping"}`; the other answers
`{"t":"pong"}`. The server pings every 10 s and drops a link silent for 30 s.

## Audio frames (device link only)

Binary frames: a 4-byte header then 16 kHz mono signed 16-bit little-endian PCM.

| Byte | Field |
|---|---|
| 0 | kind: `0x01` mic (device → server), `0x02` speaker (server → device) |
| 1 | turn number, low 8 bits (0 = not part of a turn, e.g. an announcement; on mic frames, a wake's audio before `turn_start`, [The pre-roll](#the-pre-roll)) |
| 2–3 | sequence number, u16 LE, per direction per turn, wraps |

Mic frames are exactly 20 ms (640 bytes of PCM); another size closes the link (4003, [Versions](#versions)). The device sends mic audio while a turn is open (from
`turn_start` until `turn_end`), and from a wake until `turn_start` or `turn_reject` as turn 0 ([The pre-roll](#the-pre-roll)), including during `thinking`/`speaking`/follow-up; the server ignores what it
doesn't need. If the speech-to-text hasn't ended the utterance, the server stops listening after 3 s without speech
(or `max_turn_s`), and, with an STT that streams words (Scribe), after 4 s without a word. After a reply the mic is
open at most `follow_up_max_seconds` (10 s) unless words have been heard by then, room noise included; someone who has
started talking isn't cut off. "Stop listening", "never mind", "that's all", "goodbye", "be quiet" or a bare "stop"
(and close variants) end the turn at once with `turn_end` `done`: no reply, no `reply_end`, no follow-up. Speaker frames carry reply speech; the server paces them so at most ~400 ms is queued on the device, or, for a device whose hello says `caps.playout_s` (1.3), half of that, up to 1.5 s (the Satellite1 holds 4 s, so 1.5 s), so a short Wi-Fi stall doesn't break the reply up. The cap keeps the first burst (the lead's worth of frames, back to back) inside the 96 events the Satellite1's link queues ahead of its main loop, with room for control messages. The follow-up still opens only once the reply has played.
The device drops speaker frames whose turn isn't the open turn (except turn 0).

## Device → server

| t | Fields | Meaning |
|---|---|---|
| `hello` | `proto{major,minor}`, `fw`, `board`?, `variant`?, `mute`, `caps{wake_words[], sounds[{id,hash}], generated[], speaker, aec, display?, playout_s?, preroll?, notices?, media?, screen?, ota?, timers?}`, `diag`?, `sound{playing,sound,volume,ends_at}` | First message after connecting (nothing else may come before it, see [Versions](#versions)). `board`, `variant` (1.3, optional, 1-32 of `a-z 0-9 . _ -`): what the firmware image is for (`satellite1`, `std`), so the Devices page can compare `fw` with the newest release for it ([firmware-updates.md](plans/firmware-updates.md)); a screen says its board in its own hello. `sounds` = .nsnd files the device holds (hash = first 16 hex of sha256 of the file); `generated` = recipe ids it can synthesise itself. `display: true`: the device shows its own UI, so it also gets the screen's messages (below). `notices: true` (1.7): it shows alerts and the doorbell on its LED ring (below). `playout_s` (1.3, optional): seconds of reply speech the device can hold (above). `diag` (1.3, optional): the device's health when it connected, for the server's log and the Devices page: `rssi` (dBm), `bssid`, `channel` (the access point), `reset` (why it last restarted: `power_on`, `software`, `panic`, `task_watchdog`, `brownout`, ...), `uptime_s`, `heap_free`, `heap_min`, `psram_free` (bytes), `wifi_drops` (Wi-Fi lost since boot), `links` (times this link came up since boot), `heap_largest` (1.10: the largest free block of internal RAM); `heap_min_during`, `heap_min_at_s` (1.13: what was going on when internal RAM was at its lowest, as a comma list of `turn`, `reply`, `music`, `sound`, `fetch`, `offline` or `idle`, and the uptime then); `drop` (1.13, after a link ended: `why`, the device's reason in up to 96 printable characters, such as `no pong`, `wifi`, `server 1006` or the client's error text, `during` as above, `at_s`, and `heap_free`, `heap_min`, `heap_largest` at that moment), which the Devices page shows until the next hello; unknown or malformed fields are dropped. The server logs the hello's `sound` too (`sound at hello: ocean playing, volume 3`), so a sleep sound that kept playing through a server restart shows in the log. `media` (1.9, optional): the device plays music, [Music](#music); a device that can't sends none. `screen`, `ota`, `timers` (1.11, optional): [What a device can do](#what-a-device-can-do). |
| `wake` | `word`, `score` 0–1, `at` (ms, device clock), `pre_ms`? (1.4) | Wake word heard (or push-to-talk: `word: "push_to_talk"`, score 1). Ignored while muted or in a turn, and when `score` is below `turns.min_wake_score` (0.5 by default; a missing score counts as 0, so a device must send one). Wakes from several devices within `arbitration_ms` (150) are compared: a push-to-talk press wins, then the highest `wake_priority` (devices.yaml), then the highest score, then the last room used. A wake gets `turn_reject` at once when another device's wake opened a turn less than `late_wake_ms` (1500) before, or another device in the same room is in a turn; push-to-talk is never rejected for these ([config.md](config.md#the-config-directory), #83). |
| `mute` | `state` | Hardware mute switch. Muting ends any turn. |
| `turn_end` | `turn`, `reason`, `by`? | The device ended the turn (button, cancel). `by` (1.14, optional, `a-z _`): what ended it, `stop_word` (the stop word while a reply played) or `button`; the server logs it and puts it in the turn log's `ended` (`cancelled (device: stop_word)`), also when the turn ends while the reply is still playing after its row was written. |
| `sound.state` | `playing`, `sound`, `volume` 0–8, `ends_at` (server clock, s) or null | After any change, including fades finishing and the sleep timer running out. |
| `diag` | `why`, `diag` | (1.10, #166.) The device's health while linked, with the fields of hello's `diag`: every 10 minutes, and 5 s after a sleep sound starts or stops or a sound download ends and 5 s after music starts or stops (1.13) (`why`: `periodic`, `sound_started`, `sound_stopped`, `sound_fetched`, `music_started`, `music_stopped`). The server logs each one (`health (periodic), up 600 s, heap 64 kB (min 7 kB, largest 30 kB), ...`) and shows the newest on the Devices page, so the log shows where internal RAM goes between relinks. A device without health to report sends none. |
| `sound.fetched` | `id`, `ok` | Result of a `sound.fetch`. |
| `media.state` | `state` (`playing`, `paused`, `buffering`, `stopped`, `error`), `volume` 0–10, `error`? | (1.9) After any change to the music: it started, paused, ran dry, the track ended (`stopped`), or the stream failed (`error`, with a short reason). [Music](#music). |
| `sound.dropped` | `ids[]` | (1.2) The device let go of these downloaded sounds to make room for another; the server fetches one again before playing it. |
| `timer.rang` | `id` | The device started ringing a timer (from `ends_at`). The server marks it ringing if it hasn't already. |
| `timer.stop` | `ids[]`? | The talk button stopped the ring. The server drops those ringing timers (all ringing ones if no `ids`). Re-sent after `welcome` if it happened while offline. |
| `timer.extend` | `id`, `s`? | +1 min on a button: as the screen's `timer.extend` below. |
| `timer.snooze` | | A snooze button (the Mac app): as saying "snooze". Ringing alarms stop and come back in 9 minutes with the same name (a new id); ringing timers just stop. |

## Server → device

| t | Fields | Meaning |
|---|---|---|
| `welcome` | `proto{major,minor}`, `server_time` (epoch s), `config{follow_up_s, duck_db, max_turn_s, min_wake_score, wake_sound{sound, volume}}`, `timers[]` | Answer to `hello`. The device keeps `server_time − local time` to read `ends_at` values. `min_wake_score`: the server's floor for a wake (`turns.min_wake_score`). `wake_sound`: the chime to play on a wake, for now ([The wake sound](#the-wake-sound)). |
| `config` | `config{...}` (1.2) | The same `config` object as in `welcome`, sent again whenever it changes for this device: its settings were saved on the Devices page, or night started or ended. Replace the whole config with it. |
| `turn_start` | `turn` (1–255), `tap`?, `alert`? | A turn opened (after a wake, or a tap on the screen). Start streaming mic frames. `alert: true`: an alert turn, opened by the server while a timer rings so "stop" needs no wake word (below). |
| `alert` | | In an alert turn: waiting for "stop"; let the ring sound again. |
| `turn_reject` | `reason` (`other_device`) | Another device won arbitration. |
| `listening` / `thinking` / `speaking` | | Phase changes, for the LED ring / sounds. |
| `reply_end` | `follow_up_s` | Reply finished; listening for a follow-up without a wake word for this long. The server opens the follow-up (`listening`) only on 200 ms of steady speech, and keeps 300 ms from before it. It closes the follow-up's mic by `follow_up_max_seconds` (10 s) after `reply_end` with `turn_end` unless words were heard. The first 0.5 s of mic after `reply_end` is the reply's tail still sounding: the server neither counts it as speech nor keeps it before the words, and waits that much longer, so the window is still `follow_up_s` (#142). A device with a pre-roll keeps none of its own reply speech or cues (and 0.4 s after them) in its idle ring. |
| `stop_playback` | `turn` | Drop queued reply audio now (cancel, mute, barge-in). |
| `turn_end` | `turn`, `reason` (`done`, `timeout`, `cancelled`, `muted`, `error`, `false_wake` (1.4)) | The turn closed. Stop streaming mic audio. `false_wake`: the server's second check of the wake word rejected it ([The pre-roll](#the-pre-roll)); go back to idle with no error light and no sound. |
| `turn_error` | `reason` (`brain`) | Both the brain and the fallback brain failed, or the brain failed after it had acted and its written answer could not be said in the fallback's voice (D153: the turn is not run again); no `reply_end` follows it; the device should play its error earcon. The turn then ends normally. |
| `timers` | `list[{id,kind,label,name,clock,duration_s,ends_at,ringing}]` | The full timer list for this device, whenever it changes. `kind` is `timer` or `alarm` (an alarm rings with its own sound, for up to 10 minutes); `name` is what to call it ("pasta timer", "5 minute timer", "8 AM alarm"); `clock` is an alarm's time; `ringing` is true from `ends_at` until it is stopped. |
| `sound.play` | `sound`, `volume`?, `minutes`? | Play (or switch to) a sleep sound the device holds or can generate. Fade in ~2 s. `minutes` = sleep timer: fade out over the last 30 s. For the sound already playing it doesn't restart or fade: it only sets the sleep timer to `minutes` from now, or clears it when `minutes` is absent (how "stop the rain in 30 minutes" and "keep it on all night" reach the device). |
| `sound.stop` | | Fade out ~3 s. |
| `sound.volume` | `level` 0–8 | 8 is the cap; each step is 4 dB. A device starts at 6 (−8 dB: a loop plays about as loud as a spoken reply, #144) until it is told a level. |
| `sound.fetch` | `id`, `url`, `size`, `hash`, `sha256` (1.8), `then_play{...}` | Download a .nsnd (check the hash before keeping it, [Sound downloads](#sound-downloads)), reply `sound.fetched`, then act on `then_play` like a `sound.play`. The server waits up to 6 s for the answer. |
| `media.play` | `url`, `format` (`flac`, `mp3`, `aac`, `wav`), `rate` (Hz), `channels`, `kbps`?, `title`? | (1.9) Play this music stream, replacing what plays (a sleep sound the server has already stopped). The URL is the server's own ([Music](#music)). On a skip the server sends no `media.stop` first and keeps the old stream going about a second, so the device's player stops it itself; a device whose player is still idle a second after a `media.play` asks for the same URL once more (a refetch of the same id is allowed). `title` is outside text, for a display: show it as it is. |
| `media.pause` / `media.resume` | | (1.9) Pause the music, keeping the stream; carry on. |
| `media.stop` | | (1.9) Stop the music and let go of the stream. |
| `media.volume` | `level` 0–10 | (1.9) The music's volume, on the device's own scale. |

### Sound downloads

(1.8, #26.) Two rules for `sound.fetch`, so a sound can only be the server's own file, even over plain ws://:

- **Same origin.** `url` is always on the origin the device's link came in on: the same scheme (`https` for a
  wss:// link, `http` for ws://), host and port. A client refuses any other URL (another host, another port, a
  `file:` URL), follows no redirect, and answers `sound.fetched` with `ok: false`.
- **The full hash.** `sha256` is the file's whole SHA-256 (64 hex digits). A client keeps the file only if its
  SHA-256 is exactly that. `hash` stays the first 16 hex digits, for clients before 1.8, which compare only that;
  a 1.8 client checks `sha256` when it is there and falls back to `hash` (from an older server) only when it
  isn't, and refuses a `sound.fetch` with neither.

Hello's `caps.sounds[].hash` stays the 16-hex prefix: the server only uses it to know what a device holds.

### What a device can do

The server turns each device's hello into one answer per capability (yes, no or unknown, and where it came from:
`core/capabilities.py`, D124), so the web page shows only what the device can do and the voice agent offers another
device for what it can't. Nothing here is required: a device that sends none of it is described from its board, and
a feature it doesn't say it has (music, alerts on the ring) it hasn't, since its firmware has no messages for it.

- **Voice `hello` (1.11, all optional):** `caps.screen{w, h, touch}` for a device that shows Homespeak's screen in
  its own window or panel (`caps.display: true`): its size in pixels and whether it takes taps; `caps.ota`: how it
  gets new firmware, `homespeak` (it takes `fw.offer`), `app` (it updates itself), `esphome-usb` or `none`;
  `caps.timers`: `true` when it shows countdowns itself, `false` when it doesn't (absent: it does when it shows the
  screen).
- **Screen protocol 2 hello:** its `w` and `h`, its `board`, and the caps names `cardData`, `touch`, `doorbell`,
  `lux` (a light sensor was found at boot; its readings come in `sensor` messages, D142), `voice`, `photo`, `layout`, `cache` (an SD card it can use), and, from
  the homespeak-hardware build that adds them (D124), `swipe` (a nav tap that was a swipe says so, D118),
  `backlight-pwm` (the backlight dims; without it, on or off) and `ota` (it takes `fw.offer`). A name the server
  doesn't know is ignored. A screen that sends none of `swipe`, `backlight-pwm` and `ota` (a build from before them)
  is described from its board, never told it lacks them; one that sends any of them is from that build, so a name
  of the three it leaves out it hasn't (no `swipe`: no page groups, D147).
- **A new board or app** (the Raspberry Pi screen app): send its own `board` id, its real resolution, and the caps
  names for what it does, in the hellos above; the server needs no table row for it.

### Music

(1.9, D120, [the plan](plans/2026-12-22-music-on-every-device.md).) Homespeak is the only controller: one Music
Assistant player for each device that says `caps.media`, registered while its link is up. Music Assistant finds the
music and keeps the queue; the server passes the stream on to the device and the device's state back. With Music
Assistant 2.10 the player is a Sendspin client in the server (D131): Music Assistant pushes it FLAC frames, and the
server serves them to the device as one FLAC stream. Nothing of that reaches the device: it sees `media.*` and a URL.

- **`caps.media`** in hello: `{formats[], rates[], channels, buffer_s, max_kbps?}`. `formats` from `flac`, `mp3`,
  `aac`, `wav`, in the device's order of preference; `rates` in Hz; `channels` 1 or 2 (what its speaker has);
  `buffer_s` how many seconds of music it can hold; `max_kbps` an optional limit for a weak link. A device that
  can't play music sends no `media`.
- **The format** is the server's pick, per device, from what the music source can make: FLAC, 16-bit, 48 kHz (when
  the device lists 48 kHz) while the link and the board can carry it, and MP3 at 320 kbit/s on a weak link or a
  short board (Music Assistant's Sendspin makes FLAC and PCM only, so with it a weak link gets FLAC too): `max_kbps` below what
  FLAC needs (1100 kbit/s, half for mono), `buffer_s` under 4, or the hello's `diag` showing a signal under
  -75 dBm, 3 or more Wi-Fi drops, or under 24 KB of internal heap.
- **The URL** is `http://<the host the link came in on>:<plain port>/media/<id>` (an ESP32 board can't spare a
  second TLS session). The plain port serves `/media/` as it serves `/sounds/`, with or without `ws://` on it
  (`tls.plain`). A client takes a media
  URL only on the host its link came in on, path `/media/`; the server never redirects one, and a client should follow
  no redirect (the Satellite1's ESPHome media source does follow them: on plain http that only matters to someone on
  the LAN who could rewrite the stream anyway: plain http music isn't authenticated, so such a person could change
  the music, and nothing else; a media URL carries no token and opens nothing). The id is random and one per play: it stops working when the device is told to play something else or to stop, or its link goes, and only the address the device's link came from may fetch it (an id seen on the LAN is worth nothing from another address). The stream
  is a plain HTTP body in the given format (chunked, no length, no seeking). A second fetch of the same id (after a
  Wi-Fi gap) takes over from the first.
- **Music and the sleep sound replace each other**: the server stops one before it starts the other. Music ducks
  under the chime, a turn, a reply and a ring (`duck_db`), it isn't paused.
- **`media.state`** after every change. The server passes it on to Music Assistant, so its app and "what's playing"
  stay right. A device that restarts or relinks plays nothing until told again.

### Timers ring on the device

The server keeps the timer list (SQLite on the data volume, so it survives a restart) and pushes it on every
change. Any number of timers can run at once. The device rings timers itself from `ends_at`, so a timer still
rings if the server or Wi-Fi is down, and sends `timer.rang` when it starts. A timer rings until it is stopped,
or for 5 minutes (`RING_MAX_S`), then the server drops it; it stays in the list meanwhile with `ringing: true`.

A device should keep the last `timers` list, and the server's clock, across its own restart (#28: the
Satellite1/Voice PE component does, in NVS), so an alarm set before a power cut at night still rings with the
server down. It keeps the server's clock as an offset from a wall clock (SNTP, or the RTC through a software
restart), never from its uptime, and rings a kept timer only once it has that wall clock again; one that ended
during the restart rings late if it is still inside its ring time, else not at all. It doesn't restart a sleep
sound after a restart. The `welcome` replaces all of it.

Ways to stop a ring, all of which remove the timer from the list (the device stops ringing when a timer it
rang leaves the list):

- **Voice.** At `ends_at` the server opens an **alert turn** on the device (`turn_start{alert:true}`; not while
  muted or while another turn is open, in which case it opens when that turn ends). It says which timer finished
  ("The pasta timer is done.", or "The 5 minute timer and the tea timer are done." when several end together; a
  timer that ends while the alert is open is announced too), sends `alert`, and listens without a wake word.
  "Stop", "OK", "thanks", "got it" and the like stop every ringing timer at once, matched on the transcript
  without asking the model. Anything else goes to the brain as a normal exchange (it can still call
  `stop_timer_alert`, or set another timer), then the turn goes back to `alert`. The turn ends when nothing rings,
  or after 12 utterances. If the device or the screen cancels an alert turn while something still rings, the server
  opens a new one 0.5 s later (naming only timers not yet named), and any turn that ends while a timer it never
  named rings is followed by one, so voice can always stop a ringing timer. The wake word said over a ring holds
  the ring rather than stopping it (the ESPHome firmware, D143): in the alert turn the words after it ("add a
  minute", "snooze", "stop") go to that turn, the wake word itself taken off the transcript; with no alert turn open,
  the device sends `wake` and the turn it gets acts on the ring the same way. Nothing said: the ring sounds again.
- **The talk button** (Enter on the laptop) while ringing: `timer.stop`, instead of starting a turn.
- **The Mac app**: its hotkey, a click on its icon or its talk button while ringing (`timer.stop`), Stop next to a
  ringing timer (`timer.stop{ids}`), or Snooze (`timer.snooze`).
- **The screen**: `timer.cancel{id}` or `timer.stop`, or `timer.stop{ids}` (from its `rings`, its own device's only).
- **Another voice device**: an explicit request that names the ring ("stop the timer", "stop the alarm" or "turn off the kitchen timer") said there stops
  the rings on other devices when nothing rings on its own, by the server without asking the model
  (`stops_a_ring_elsewhere`, logged as `stop_timer_alert`). Several ringing elsewhere are all stopped. A bare "stop", "OK" or "thanks" never reaches another device: it does only what makes sense on the device it was said to (its own ring, its sound, ending the conversation).
- **A tool**: `cancel_timer` (by label, by original duration, or all) and `stop_timer_alert`.

The alert sound: three two-tone notes (1.2 s), then 2.8 s of quiet, repeating, distinct from the turn sounds.
The device holds it quiet while someone is talking or a reply plays (`listening`/`thinking`/`speaking`) and lets
it sound in `alert` and idle. A sleep sound is ducked by `duck_db` while a timer rings.

**No echo cancellation (the laptop).** The ring plays from the same laptop the mic is on, so the laptop sends
silence while a ring burst sounds (and 0.5 s after, for output latency and room echo), as it already does while a
reply plays. "Stop" is heard in the 2.3 s quiet part of each 4 s cycle; once the server hears speech it sends
`listening` and the ring holds until the answer is done. A board with echo cancellation doesn't need the gating,
but the quiet gaps still help.

### The pre-roll

(1.4, #82, decision D100.) So "hey jarvis, what time is it?" works said in one breath, a device that says
`caps.preroll: true` keeps the last 1.5 s of mic audio while idle (muted: none), and on a wake:

- sends `wake` with `pre_ms`: how much audio it held (up to 1500; 0 for push-to-talk, which sends nothing from before
  the press), then **at once** those frames as **turn 0**, oldest first, ending at the detection, then the live mic,
  still as turn 0, without waiting for the server;
- switches to the turn's number at `turn_start` (its sequence numbers start again), and stops at `turn_reject`
  (another device answered, or `low_score`: the wake was under `min_wake_score`) or 3 s after the wake with neither;
- sends no second pre-roll for a second wake while it streams (no `pre_ms` then).

The server holds a wake's turn-0 frames until arbitration decides (at most 5 s of them) and drops a loser's. The
winner's turn starts with them: all but the last 300 ms of the pre-roll (the wake word; 300 ms covers the detectors' delay) are cut from what speech to
text hears and kept only for who is talking (speaker recognition gets the wake word too); everything after goes to
the STT as if it had come in the turn. Turn-0 frames after the first frame with the turn's number are dropped. The
words heard lose a leading wake phrase ("Hey Jarvis," and the spellings Scribe writes for it,
`voice/devices/wakewords.py`), in follow-ups too, and heard as only the wake word, the turn listens once more for the
request. A device without `pre_ms` works as before (the mic opens at `turn_start`).

The server also checks the wake word again on the pre-roll and the 500 ms of audio after it (#81, D101,
`turns.wake_verify`; the half second after because a detection can come before the word ends, #186). With `log` it
runs in parallel with speech to text. With `enforce` the brain starts only after the verdict (that half second of
audio and under 100 ms for the check and its score; the request's audio waits in the queue), and a wake it rejects ends with `turn_end{reason: "false_wake"}` before anything is
heard or answered; the device's own chime has already played and nothing else is.

### The wake sound

(1.2, decision D59.) A device plays a short chime itself the moment it accepts its wake word, so the person knows
it heard them without waiting for the server. The setting is per device (`wake_sound:` in devices.yaml, the Devices
page; [config.md](config.md#the-config-directory)); the server sends what to play now in `config.wake_sound`:

| Field | Values |
|---|---|
| `sound` | `soft`, `bell`, `low`, or `off` |
| `volume` | 0-8 (the sleep sounds' scale: 8 is full scale, each step 4 dB); 0 plays nothing |

The server picks the day or night volume (`night:` in voice.yaml, the house's time zone) and sends `config` again
when night starts or ends, so the device needs no clock or time zone for it. The chimes are 16 kHz mono 16-bit, under
0.25 s, starting and ending at zero: `src/homespeak/core/ui/wake/<sound>.wav` (MIT, ours; `voice/sounds/wake.py`
makes them). A device that gets no `wake_sound` (a server before 1.2) plays nothing.

When the device plays it:

- **Only for a wake its own guards accepted** (the laptop: `--wake-threshold` 0.5 for `--wake-patience` 3 chunks in a
  row) **and whose score is at least `min_wake_score`**, so a near miss the server would ignore stays silent.
  Push to talk (score 1) chimes too.
- **Not** while muted, while a turn is open, or when the wake stops a ringing timer (it sends `timer.stop`
  instead). **Once per wake**: a second wake before `turn_start` doesn't chime again.
- **Nothing more** after it: if the server gives the turn to another device (`turn_reject`), or ignores the wake,
  the device plays no second ("error") sound. With two devices in earshot both may chime; only the winner listens.

**No echo cancellation (the laptop).** The chime plays from the laptop's own speakers, so from the chime's start until
0.2 s after its end (output latency and room echo) the laptop ignores its wake word. It does **not** silence the
mic for it: the first version did (silence from the chime's start to 0.2 s after, about 0.45 s after the wake), and
on Dec 17 "hey jarvis, what time is it" said in one breath was heard once as "Bye, visit." and once only from
"time" (the final put "what" back), while waiting for the chime was heard right both times. The chimes are short,
tonal and sit above most speech energy (nothing under 500 Hz), and score at room-noise level on the `hey_jarvis`
model (at most 0.3 for one 80 ms chunk, against a threshold of 0.5 for 3 in a row; `tests/test_wake_sound.py`).
`voice-laptop --wake-sound-gate` brings the silence back for comparison. A board with echo cancellation (the
ReSpeaker Lite's XU316) cancels the chime itself; check at bring-up (#45).

### Reminders

Reminders live only on the server (SQLite on the data volume); the device isn't told about them. At the due time,
when the device is connected and no turn is open and nothing rings, the server sends speaker frames with turn 0:
a three-note chime (about 0.9 s) and then the spoken reminder ("Reminder: take out the bins."), and the screen
gets `reply{text, final: true}` with the same words. If it can't then, it tries again when the device says
`hello` or a turn ends, for up to 6 hours. Nothing new is needed on the device: it already plays turn-0 audio.

### The "didn't catch that" cue

When a turn opened by the wake word or a tap heard words but got no reply and no tool call (#70), the server sends
`turn_end` and then two soft falling notes (about 0.56 s) as turn-0 speaker frames, unless a turn has opened or a
timer rings there by then. They are at the device's wake sound volume for the time of day (`night_volume` at night);
a device whose wake sound is off, or at 0 now, gets none. Follow-ups and turns that heard no words stay silent.

### Morning brief

When a morning alarm (one that rang between 4 AM and noon) is stopped by any of the ways above, but not snoozed,
and `morning_brief:` is on in voice.yaml, the server waits for the alert turn to end and then says the brief the
same way as a reminder (turn 0 audio, no chime, and `reply` to the screen).
`morning_brief:` is off in the house (the owner, Dec 13): the brief is said only when asked, as an ordinary turn
(get_briefing).

### Ducking

While a turn is open the device lowers its sleep sound by `duck_db` (18 dB) and restores it after `turn_end`.
A device may hush it instead (silent, keeping its place), from the wake it sends until the turn ends, and bring it
back after unless the turn stopped it: the ESPHome firmware does (D140), since a broadband sound like the ocean,
ducked by 18 dB, still took the start of "stop the sound" from the speech to text.

## Screen ↔ server

Binary frames on this link carry screen protocol 2 (CBOR, [screen-protocol-2.md](screen-protocol-2.md)) between
a screen whose firmware has it and the screen engine. The voice server does not read them: it relays them to the
screens process (`ws://127.0.0.1:8791/p2?name=<screen>`, the control token) from the screen's first binary frame,
replays the screen's last `hello` when that relay reconnects, and drops them while the screens process is down.
A screen is driven on protocol 2 only when its `screens/<name>.yaml` says `protocol: 2`; otherwise the hello goes
unanswered and the screen stays on 1.0 (MQTT).

The screen never carries audio. Server → screen:

| t | Fields |
|---|---|
| `hello` | `proto{major,minor}`, `server_time` |
| `satellite` | `online` |
| `mute` | `state` (muted at all), `device` (the device's own switch), `screen` (the screen's mute button, 1.1) |
| `state` | `phase` (`idle`, `listening`, `thinking`, `speaking`), `turn`, `follow_up`? |
| `level` | `db` (mic level, ~10 Hz while listening) |
| `heard` | `text`, `final`. Never sent empty: when nothing is heard (noise opened a follow-up window) the screen gets no `heard` at all, so the answer it shows stays |
| `reply` | `text`, `final`. A final `reply` with empty text only after words were heard (the model acted and said nothing); none when nothing was heard |
| `timers` | `list[...]` as above, in the order they were set (a screen never re-sorts them; the device link's `timers` is in the same order) |
| `rings` | `list[{id,kind,name,label,clock,duration_s,ends_at,device,room}]`: the timers and alarms ringing on the screen's own voice device (empty on a screen with no voice device), sent on connect and whenever it changes. A ring belongs to its device and shows nowhere else (D104, corrected 2026-12-21); other devices stop it by an explicit "stop the timer" (never a bare "stop") |
| `sounds` | `catalog[{id,display,icon,offline}]`, `default`, `last` |
| `sound` | `playing`, `sound`, `volume`, `ends_at` |
| `refused` | `reason` (`safe_mode`), `text`: the server refused a request (unlocking, opening the garage); show `text` as it is, whatever the reply says |
| `error` | `message` (a screen request failed, e.g. the speaker is offline) |
| `recipe` | `title`, `serves`?, `time`?, `ingredients[str]`, `steps[str]`: a recipe for the screen to show as a recipe (title, Ingredients, numbered Instructions) and hold like a long reply. Sent after show_recipe succeeds, before the spoken summary's `reply`; plain text, cleaned up by the server (no bullets, numbers or markdown in the items; at most 40 ingredients and 25 steps). Not sent to a device's own display |
| `notice` | `id`, `kind` (`alert`), `severity` (`info`, `normal`, `urgent`), `title`, `text`, `icon` (`mdi:...` or empty: the severity's), `category`, `source` (the line to show: "National Weather Service, via Home Assistant"), `expires_at` (epoch s: take it down then), `ack` (`required`: urgent, until Got it; `optional`): an alert for this screen (1.5). Sent when it comes in and on connect for each alert up. Title and text are untrusted text from outside: show them as they are. Urgent takes over until Got it or expiry; normal takes over for 60 s, then a chip; info is a chip only ([screen built-ins](ux/2026-12-20-screen-builtins.md#3-text-alerts)). `show: banner` and `show_s` (1.12, #185; never with urgent): a one- or two-line strip over whatever page is up for `show_s` seconds (5 to 60), dismissed by a tap, with no Got it and no chip after; the server closes it at `expires_at` (its show_s). A screen that doesn't know banners shows the info chip until then |
| `notice.close` | `id`: take that alert down (acknowledged on any screen or by voice, expired, deleted, or replaced by a newer one with the same `dedupe`) (1.5) |
| `close` | (none): close the long reply the screen holds. Sent only while the screen says `reading`, when "close", "close that", "done" or the like was said; that turn ends with no reply |
| `show` | `view` (`timers`), `focus` (a timer id or empty), `reason` (`asked`: "how much time is left?", list_timers with a timer running; `set`: a timer was just set): bring a built-in view up (1.6, #89). Over a page or a held reply `asked` shows it for 15 s and `set` for 5 s, then back; over the idle clock `asked` stays until closed or the timers end. A takeover (a ring, an urgent alert) wins over it |
| `hide` | `view`: take a built-in view down. Sent while the screen says `view{name, on}`, when "close", "done", "close the timer" or the like was said; and for `timers` when "close the timer" or "hide the timers" is said with a timer running on its device, whatever the screen said (1.6, D143) |

Screen → server: `hello{proto, fw}` (optional, see [Versions](#versions)), `tap_listen`, `cancel`, `sound.toggle`, `sound.play{sound}`, `sound.stop`,
`sound.volume{level}`, `sound.minutes{n}` (n = null clears the sleep timer), `timer.cancel{id}`, `timer.stop`
(stop every ringing timer of its device), `timer.stop{ids}` (stop those rings, whichever device they are on: any
screen, even one with no voice, can stop any ring in the house), `timer.snooze` (as the device's), `timer.extend{id,
s?}` (+1 min: add `s` seconds, default 60, to one of its device's timers; a ringing one, or one whose time is up, stops and runs again as a new
timer with the same name and a new id; an alarm isn't extended: it has `timer.snooze`), `reading{on}`, `mute.set{state}` (1.1), `notice.ack{id}` (1.5: Got it, or a dismissed normal alert; it goes down on
every screen it was shown on), `view{name, on}` (1.6: a built-in view went up or down, whether by `show`, a chip tap
or a timeout; "close" closes it while it is up).

**Alerts** (1.5, [events](design/events.md), #92). `POST /api/events` on core (a token of scope `events`) puts an
alert up on the screens its `to` names (device IDs from the hardware, the paired voice device's ID, or areas; none:
every screen). "Got it", "OK" or "dismiss the alert" said to a voice device while an urgent or normal alert is up on
its screen (sent to it on its link now) acknowledges the one shown, urgent before normal and then the newest, by the server without the model (`dismiss_alert`); with a ring on that device,
"stop" and "OK" stop the ring first. The alert's text never reaches the model. A voice device that shows its own UI (`caps.display`) gets
`notice` and `notice.close` on its device link too, and may send `notice.ack{id}` there; so does one with an LED
ring (`caps.notices`, 1.7, #95), which glows red while an urgent alert is up, shows nothing for normal and info
ones, and sends `notice.ack` when its button is pressed (a ring is stopped first). "OK" said to such a device
acknowledges an urgent alert its own ring shows as well as what its screen shows. The server sends what is up after `welcome`
(the device forgets what it had at `welcome`). A device with `caps.notices` also gets `doorbell` (no fields) when the
doorbell rings: a chime and one white sweep round its ring. The screen engine tells the voice engine
(`POST /doorbell {skip}` on its control port), once a ring, skipping a `quiet: always` device at night. A screen that doesn't take
an alert message within 2 s is skipped until it links again (it gets what is up then); the screens are sent to at once, so the API call answers within about 2 s.

**Muting from the screen** (1.1). `mute.set{state}` mutes or unmutes the screen's satellite on the server side:
while muted, its wakes are ignored, no turn opens (taps and alert turns included) and its mic audio is dropped; a
turn that is open ends with `turn_end` `muted`. The device itself isn't told and keeps its own switch; the server
mutes it if either says so. The screen mute is kept while the device reconnects (its `hello` with `mute: false`
doesn't clear it), but not across a server restart. The answer is `mute` with `state` (either), `device` and
`screen`: a mute button shows `state` and sends `mute.set` with `!screen` (unmuting from the screen leaves a
device muted by its own switch muted).

**Held replies.** The screen decides which replies to keep up after the turn (instructions: one that doesn't fit on
it, or a list of steps; homespeak-hardware `core/voice_state.*`) and says `reading{on: true}` while it holds one (or
is about to: the turn's final reply is one), `reading{on: false}` when it goes (closed, timed out, replaced), and
again after a reconnect. While it is `reading`, "close", "close it/that/this", "done", "I'm done", "all done",
"I'm finished", "dismiss that" (and filler: "okay, I'm done, thanks") end the conversation without asking the
model and send `close` (`devices/endings.py` `closes_screen`, logged as `close_screen`). A bare "stop" or "stop
listening" never close it: they end the conversation and the reply stays. Without a held reply these words
behave as before ("close that" goes to the model; "done" ends the conversation). The same words, and "close the
timer", "hide the timers", take down a built-in view the screen says is up (`view{name, on: true}`): `hide{view}`
for each, and `close` too if it also holds a reply.

### A device with its own display

A device that says `caps.display: true` in `hello` (the Mac app, voice-mac) gets the screen's messages on its own
device link as well: `state`, `level`, `heard`, `reply`, `refused`, `sound`, `sounds` and `error`, the same
messages and fields as above, whether or not a screen is paired with it. It doesn't get the screen's `timers`,
`mute` or `satellite` (it has its own `timers`, and knows its link and mute). It doesn't need the screen → server
messages: it starts turns with `wake`, stops rings with `timer.stop` and snoozes with `timer.snooze`.

For countdowns the screen uses `timers`: `ends_at` is in server time (from `hello`), `name` is the label to show,
and `ringing` marks the chips to flash. During an alert turn `state` carries `alert: true` with phase
`speaking` (the announcement) and `listening`, and `reply` carries the announcement text, after that `speaking`
state (a screen clears the words when a turn opens).

### The screen firmware: 1.0 and TLS

In [homespeak-hardware](https://github.com/TaskTask/homespeak-hardware) (`src/board/voice_link.cpp`, links2004
WebSockets on arduino-esp32, `core/panel_config.cpp`, `core/voice_state.cpp`):

1. **wss:// URLs.** The settings page's "Voice server" takes `wss://host[:port]` (default port 8766) or
   `ws://host[:port]` (8765, only while the server keeps plain on).
2. **The pin.** "Voice certificate pin (SHA-256)" takes the pin in either form (`AB:CD:...` or hex); blank means
   the default built into the firmware (`kVoiceDefaultPin`), if the build sets one. A wss:// URL with a pin that isn't 64 hex
   digits isn't saved. Moving the same host from ws:// to wss:// keeps the stored token; another host drops it.
3. **Connecting.** The screen opens one TLS connection without sending anything, takes the certificate the server
   presents, and keeps it only if the SHA-256 of its DER is the pin (a wrong pin logs the certificate it saw and
   retries every 30 s, never connecting). It then connects with `beginSslWithCA(host, port, path, pem)`, that
   certificate as mbedTLS's only trust anchor (it is `CA:TRUE`), so the bearer token goes only to the pinned
   server. The URL's host must be in the certificate's names (the voice host's IP is). The voice task's stack is
   12 KB on wss:// (6 KB on ws://), and mbedTLS allocates its buffers in PSRAM
   (`CONFIG_MBEDTLS_EXTERNAL_MEM_ALLOC`). The authenticated settings page shows the free memory and the link's
   state.
4. **Versions.** The screen sends `{"t":"hello","proto":{"major":1,"minor":0},"fw":"<git version>"}` first on
   every connect, reads `proto` in the server's `hello`, and stops the link (no reconnect until rebooted) if the
   major isn't 1.

### Firmware updates

(1.3; optional, so a device that doesn't know these messages ignores them.) Homespeak offers an update on the
device's own link, one device at a time, and only after Ryan approves it on the Devices page
([firmware-updates.md](plans/firmware-updates.md)). The same messages go to a screen on `/v1/screen` and to a
satellite on `/v1/device`.

Server → device:

| t | Fields | Meaning |
|---|---|---|
| `fw.offer` | `id`, `version`, `path` (`/v1/firmware/<id>.bin`), `size`, `sha256`, `board`, `variant`, `manifest` (the release's manifest, base64 of its exact bytes), `sig` (its Ed25519 signature, base64) | Update to this image. The device checks `sig` against the release key built into its firmware, finds its own `board` and `variant` in the manifest, and requires `version`, `size` and `sha256` to be that image's. A screen also requires the manifest's `build` to be above the last one it wrote, so an older signed release can't be replayed. It then GETs `path` from the link's own host and port, over TLS with the pinned certificate and its own token. Homespeak serves it only over TLS, only to the device the offer went to, and only while the offer stands (15 minutes). Before making the image bootable the device checks its sha256 (and a screen its board marker), then restarts into it on trial. |
| `fw.cancel` | `id` | Stop that download (a voice turn or the doorbell started, or Ryan pressed Stop). Whatever was written is left unbootable. |

Device → server:

| t | Fields | Meaning |
|---|---|---|
| `fw.progress` | `id`, `pct` 0–100 | Download progress, about every 10 %. |
| `fw.result` | `id`, `ok`, `error`? | `ok: true`: the image is written and checked, and the device restarts into it within a few seconds. `ok: false`: refused or failed, with the reason (bad signature, another board, busy, not confirmed yet, an older release, ...). |
| `fw.state` | `fw`, `ota` (`valid`, `pending`, `new`, `usb`, `unknown`), `rolled_back_from`? | What runs and whether it is still on trial. Sent when the link comes up and when the running image is confirmed. `rolled_back_from`: the version that failed to confirm, after a rollback. Homespeak uses it to mark the update confirmed or rolled back. |

Homespeak only accepts `fw.progress` and `fw.result` from the device the offer went to. While an offer stands it
cancels the offer when a turn starts on that device (a screen counts its satellite's turns). It doesn't offer at
all during a turn, within 60 s after one, while a timer rings, within 15 minutes of a timer or alarm, while a
sleep sound plays, or while the doorbell is up.

## .nsnd sleep-sound files

64-byte header, then IMA ADPCM. All little-endian.

| Offset | Size | Field |
|---|---|---|
| 0 | 4 | magic `NSND` |
| 4 | 2 | version (1) |
| 6 | 2 | codec (1 = IMA ADPCM) |
| 8 | 4 | sample rate (24000) |
| 12 | 4 | sample count |
| 16 | 4 | CRC32 of the data after the header |
| 20 | 2 | block bytes (512) |
| 22 | 1 | channels (1) |
| 23 | 1 | flags (bit 0 = loop; the loop point is the end of the file) |
| 24 | 8 | reserved (0) |
| 32 | 32 | id, UTF-8, zero-padded |

Each 512-byte block: int16 first sample, u8 step index, u8 0, then 1016 samples as nibbles, low nibble first
(1017 samples per block). `sounds/nsnd.py` and `sounds/adpcm.py` are the reference; `tests/test_sounds.py` has a
golden vector for the firmware to match.
