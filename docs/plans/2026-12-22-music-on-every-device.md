# Music on every Homespeak device with a speaker

Approved Dec 22 2026 (path (a)): the devices talk only to Homespeak, Music Assistant finds and plays the music, and
Homespeak passes the stream on to each device. Protocol: [Music](../protocol.md#music) (1.9).

## The design

- **One Music Assistant player per Homespeak device that says `caps.media`**, registered while the device is
  linked and unavailable while it is offline, named and placed from devices.yaml. Music Assistant does the search,
  the queue, skip, Apple Music's decoding, and the encoding in the format Homespeak asks for on that player, so
  Homespeak only passes bytes on (no ffmpeg in the image).
- **The stream path:** Music Assistant's stream server (plain http, a session id in the URL) to Homespeak, then out
  under Homespeak's own origin, `http://<homespeak>:8765/media/<one-time id>`, to the device. Only the server talks
  to Music Assistant's stream port.
- **The format per device:** FLAC 16-bit 48 kHz, or MP3 320 kbit/s on a weak link or a short board
  (`voice/media/formats.py`).
- **Behaviour:** music and sleep sounds replace each other; music ducks rather than pauses; "good night" stops the
  music on the device it is said to; "volume 3" means whichever is playing. Stop rules (D120): "stop the music"
  with no speaker named acts only on the device it is said to; "stop the music on X" acts on X; a bare "stop" stays
  local.

## Built (server, Dec 22)

`voice/media/`: caps and format choice, each device's player (`controller.py`), the stream relay (`relay.py`), the
Music Assistant interface and the fake the tests use (`backend.py`). The music tools take a Homespeak device as a
speaker, and the hub's bare "stop" and the evals share one path (`tools/music.py`, `local_stop`).

## Left

1. ~~**The Music Assistant client**~~ built Dec 23 2026 (`media/music_assistant.py`, D131): each device a Sendspin
   player (aiosendspin 11, as Music Assistant 2.10 runs), the queue over Music Assistant's HTTP API, checked live
   against the house's Music Assistant with a stand-in device. It needs `MUSIC_ASSISTANT_URL` and
   `MUSIC_ASSISTANT_TOKEN` in the deploy.
2. **Satellite1:** the firmware is built (Dec 23: `caps.media`, `media.*` on the board's HTTP media player, the
   music's volume as its own mixer input's level, the 20 dB duck on top, a 1 MB stream buffer in PSRAM). Left: the
   update to the dev kit, then a test in the room: wake over music, ducking, Wi-Fi, an hour of play, and `diag`'s
   heap before and after.
3. Mac app, Voice PE, laptop client (deep duck, no echo canceller), in that order. The nightstand screens have no
   speaker path; at most a "now playing" card.
