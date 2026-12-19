# Sleep-sound sources and licences

| File | What | Licence |
|---|---|---|
| `src/wave_0[1-4]_cc0-18363__jasinski__alkaibeach.flac` | Four wave crashes recorded at Alki Beach (Seattle) by **jasinski**, freesound #18363, cut into single waves by qubodup. From [opengameart.org/content/beach-ocean-waves](https://opengameart.org/content/beach-ocean-waves) (downloaded 2026-12-11). | **CC0 1.0** (public domain dedication) |
| `src/wave_0[1-4]_cc0-11505__transitking__wavesound.flac` | Four wave crashes by **transitking**, freesound #11505, cut by qubodup. From [opengameart.org/content/water-waves](https://opengameart.org/content/water-waves) (downloaded 2026-12-11). | **CC0 1.0** |
| `ocean_source.flac` | Made by `voice-sounds compose`: the eight CC0 crashes above, placed at random 6-11 s intervals with random level and ±10 % speed, over synthesised surf (pink noise with a slow swell, low-passed), plus a synthetic diffuse tail. Seeded, so it rebuilds identically. | Our own work from CC0 parts; no attribution needed. Credit to jasinski and transitking given here anyway. |
| `rain_source.flac` | Made by `voice-sounds compose`: fully synthesised (band-limited noise bed plus random drops). | Our own work |

Generated sounds (`surf`, `fan`, `brown`, `pink`) are recipes the device synthesises; no audio, no licence.

The wake sounds (`soft`, `bell`, `low`; the activation chime, decision D59) are our own recipes in
`src/homespeak/voice/sounds/wake.py` (sine partials with a decay); `src/homespeak/core/ui/wake/*.wav` are those
recipes rendered by `voice-sounds wake`. Our own work, MIT like the rest of the repo; nothing copied from any
product.

CC0 1.0: https://creativecommons.org/publicdomain/zero/1.0/

## Local-only overrides (never committed)

`sounds.local.yaml` (git-ignored and docker-ignored; see `sounds.local.example.yaml`) can point a sound at audio
we may not redistribute, for listening experiments on the owner's own machines. Since Dec 11 2026 the owner uses it to try
the Ocean Waves loop from the White Noise Ambience app (logicworks) as the ocean sound locally. That file is a
commercial app's asset: it is never committed to any repo, never published, and never put on a device in a
release. The Docker image is built only from the committed sources above.

Its shape is worth copying when we license or make real audio: a 26 s hand-edited seamless loop (four waves,
the end flows into the start at a quiet trough, dark spectrum around -5 dB/octave). Built as `seamless: true`
(used whole; speaker filter and compressor run circularly) it is 0.31 MB of ADPCM at -18 LUFS, a fifth of the
1.45 MB pinned slot that the 118 s committed loop nearly fills. A short loop made this way could leave room for
a second offline sound.

Dec 11 2026: also local-only from the same app: Beach Waves (53.8 s), Heavy Rain (8.1 s), Rain on Porch (8.2 s),
Rain on Car (15.8 s), Rain on Umbrella (19.7 s), Rain on Window (12.8 s). The local override points "rain" at Rain on
Porch. The short rain loops are dense and steady (little to recognise each time round), but 8 s is a short period:
listen before trusting them.
