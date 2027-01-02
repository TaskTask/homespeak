# A local text to speech fallback: research and recommendation

2027-01-01. Asked for by Ryan: "Can we find a local speech engine we can use for text to speech for when the token
runs out or the internet is offline".

**Decided and built (D154).** Ryan, the same day: "Yes, build it with Supertonic voice 8". What was built differs
from the plan below in a few places:

- The first-audio deadline is 4 s, not 2.5 s. ElevenLabs' v3 model can take about 2 s to its first audio.
- The settings key is `local_fallback`, not `fallback`, because a Fish block's `fallback` already names its voice.
- The evals runner keeps the local voice, as it keeps the STT fallback. Only the agent editor's preview goes without.
- The model makes a whole line before it gives any of it back, so `LocalTTS` splits a line into sentences itself.
  Measured with the real model: 0.41 s to the first audio of a one-sentence reply, and 1.24 s for three sentences.
- The resampler is a cached polyphase Kaiser-sinc filter: 26 ms per 3 s of audio, with a 10 kHz tone 92 dB down.
- `usage.tts[]` entries carry `fallback` (why), next to `model` (the engine).
- The `/tmp/ttsbench` clips and scripts mentioned below were on the research machine only. They are not in the repo.

The original research follows.

## The short answer

**Use Supertonic 3 (int8) through sherpa-onnx, the library the image already has**, behind a `FallbackTTS`
wrapper that follows the same pattern as `FallbackSTT` (#34, D149). On VM 122-class CPU it speaks a one-sentence
reply in 0.4-0.6 s. It adds about 190-260 MB of RAM once loaded and about 140 MB to the image. It reads numbers
itself and needs no GPL phonemizer. Ryan needs to decide three things (see the last section): whether its weight
license (OpenRAIL-M) is acceptable, which voice to use, and how long to stay on the local voice after a quota error.

If OpenRAIL-M is not acceptable, the fallback choice is **Piper `en_US-libritts_r-medium`** (CC BY 4.0 data, MIT
code). It is faster and was the most intelligible voice in the test, but it needs espeak-ng (GPL-3.0) to turn text
into phonemes, so the plan has to keep that in a separate process.

## What changed underneath us: sherpa-onnx 2.0 dropped espeak-ng

sherpa-onnx 2.0.0 (PR k2-fsa/sherpa-onnx#4055, merged 2026-10-20) removed espeak-ng and piper-phonemize "so
sherpa-onnx is GPL-free". Our `pyproject.toml` pins `sherpa-onnx>=1.12,<3`, so current image builds get 2.x (I
measured with 2.0.4). As a result:

- **Piper/VITS, Kitten and Kokoro v0.19 voices no longer work from plain text** in sherpa-onnx. The model fails
  with "phoneme_codepoints is empty, no lexicon, and no frontend available". You now have to phonemize outside
  sherpa-onnx (with GPL piper-phonemize or espeak-ng) and pass the phonemes in through `GenerationConfig.phoneme_codepoints`.
- **Kokoro multi-lang v1.0** still runs because it ships a lexicon, but any word outside the lexicon is silently
  dropped. That includes every digit string ("72", "3:30", "7 AM") and some ordinary words ("minutes" in "ten
  minutes"). See the test below.
- **Supertonic 3 and Pocket TTS take raw characters** and need no phonemizer.

## What I measured

Setup: sherpa-onnx 2.0.4 and piper-tts 1.9.3, `num_threads=2` (the container's CPU limit). The box was an "Intel
Core Processor (Skylake, IBRS)" VM, the same CPU class as VM 122 (SmartHomeServer: 4 cores, and the same CPU
local.py's Parakeet numbers were measured on). There were 8 typical replies: weather with numbers, a timer, the
lights, a meeting at 3:30 PM with "Siobhan", Canberra, "the bedroom Satellite1 until 7 AM", a Home Assistant
error, and the dishwasher. To check intelligibility, I resampled every clip to 16 kHz (what the devices play) and
transcribed it with Parakeet TDT 0.6B v3 (our own STT fallback). WER is the share of words it heard wrong. This
is a proxy for "did it say the words", not for how pleasant the voice is.

| Engine (model) | Load | RAM once loaded (peak) | Time per sentence | RTF | Output rate | WER | On disk | License |
|---|---|---|---|---|---|---|---|---|
| **Supertonic 3 int8** (10 voices) | 0.45 s | +190 MB (250-260 MB) | 0.37-0.62 s | 0.11-0.14 | 44.1 kHz | 1.2-10.7 % by voice; best: sid 8 1.2 %, sid 3 2.4 %, sid 9 2.4 %, sid 7 3.6 % | 141 MB | code MIT; **weights OpenRAIL-M** |
| **Piper libritts_r-medium** via piper-tts | 0.41 s | +212 MB (232 MB) | 0.06-0.14 s | ~0.035 | 22.05 kHz | 0.0 % | 75 MB + 20 MB espeak data | voice CC BY 4.0 (LibriTTS-R); piper-tts **GPL-3.0** |
| Piper libritts_r-medium via sherpa-onnx, phonemes from a separate espeak process | 0.4 s | ~200 MB in-process, plus ~50 MB helper | 0.08-0.15 s | ~0.04 | 22.05 kHz | 2.4 % | same | sherpa Apache-2.0; helper GPL-3.0 (separate process) |
| Piper lessac-medium (used on the Surface3 bench) | 0.39 s | +183 MB (246 MB) | 0.07-0.15 s | ~0.035 | 22.05 kHz | 0.0 % | 63 MB | **dataset is research-only (Blizzard 2013 licence): not OK** |
| Kokoro int8 multi-lang v1.0 (lexicon only) | 0.95 s | +297 MB (~380 MB) | 1.3-2.9 s | 0.63-0.83 | 24 kHz | 15-17 %: drops numbers and unknown words | 147 MB | Apache-2.0 |
| Pocket TTS int8 (Kyutai) | 0.5 s | +309 MB (567-585 MB) | 0.7-1.5 s | ~0.32 | 24 kHz | 12 %: repeats phrases ("this afternoon eight this afternoon") | 98 MB | CC BY 4.0 |
| Kitten mini v0.8, Kokoro en v0.19 | not run: they need the same GPL phonemizer as Piper, and Kokoro is too slow on 2 cores anyway | | | | | | | Apache-2.0 |

Notes on the table:

- "Time per sentence" is the whole synthesis of one sentence. None of these engines streams audio within a
  sentence, so this is also the time to first audio for a reply. The chain brain already sends text one
  sentence (or batch of sentences) at a time (`chain._fetch`), so a reply's later sentences are synthesized while
  the first one plays. At an RTF of 0.14, Supertonic stays well ahead of playback.
- For comparison, ElevenLabs Flash usually starts streaming in a few hundred ms. Supertonic adds roughly 0.2-0.4 s
  to the first word, and Piper adds almost nothing.
- Supertonic's audio is slower paced: 3.6-4.4 s for the same sentences Piper says in 2-3.7 s. It has a `speed`
  setting if that bothers Ryan.
- Supertonic's misses were all on the made-up device name ("Satellite1" read as "Satellite E1" / "T1") and the
  name "Siobhan", and which of those it gets wrong depends on the voice. The ordinary sentences and numbers were
  right for every voice.
- Kokoro would be the best-sounding option if it had a proper phonemizer. But on 2 cores, at an RTF of 0.7, it
  gives 1-3 s of silence before each sentence, and it would need the same GPL phonemizer as Piper. It is not
  worth it for a fallback.
- Memory on VM 122, read through Komodo (read only): the `homespeak` container is using **326 MiB of its
  2 GiB limit** right now, with Parakeet not loaded. Worst case, if the internet is down, both fallbacks are
  loaded at once: 326 + ~930 (Parakeet while decoding 15 s) + ~260 (Supertonic) ≈ **1.5 GB, under the 2048M
  limit**, so the limit does not need to change. The host has 7.76 GB with 4.29 GB used.

**Listen before choosing.** All clips, resampled to 16 kHz as the devices would play them, are in
`/tmp/ttsbench/listen/`. Files are named `<engine>-<voice sid>-<sentence 0-7>.wav`. The Supertonic voices are
`sherpa-onnx-supertonic-3-tts-int8-2026-05-11-<sid>-<n>.wav`, and Piper is
`piper-en_US-libritts_r-medium-<n>.wav`. The benchmark scripts are in `/tmp/ttsbench/scripts/`. Everything ran
on this machine, and no audio left it.

## How it fits the audio path

Every TTS in Homespeak yields **16 kHz mono s16le PCM** (the `TTS` protocol in `speech/base.py`). ElevenLabs gets
this by requesting `output_format=pcm_16000`, and Fish by requesting `sample_rate: 16000`. The hub frames it into
20 ms frames for the Satellite1, screens and web chat. A local engine has to convert its own output (44.1 kHz for
Supertonic, 22.05 kHz for Piper) to 16 kHz before yielding it. The screens and Satellite1 then need no change.

The resampler needs an anti-aliasing low-pass. `voice/audio.resample` is plain linear interpolation, which
aliases everything above 8 kHz back into the audible band when downsampling 44.1 → 16 kHz. scipy is only in the
image's build stage, so the plan is a small numpy windowed-sinc polyphase resampler (≈30 lines) in the new
module, tested for length and for rejecting energy above 8 kHz.

## How the fallback should trigger

ElevenLabs TTS failures come in four kinds. All of them happen before any audio arrives, so it is always safe to
say the same text locally:

| What happens | What we see (`ElevenLabsTTS.synthesize`) | Local for how long |
|---|---|---|
| Out of credit | `RuntimeError("tts 401: {"detail":{"status":"quota_exceeded",...}}")` | **long: 15 min** (suggested), then one request tries ElevenLabs again |
| Bad or revoked key, missing key | `tts 401` with `invalid_api_key` / "ELEVENLABS_API_KEY is not set" | long (15 min); logged as a warning once per window |
| No internet, DNS failure, refused connection, TLS failure | `aiohttp.ClientConnectorError` / `ClientOSError` / `ServerDisconnectedError` | 60 s, as the STT breaker does |
| ElevenLabs slow or down | `tts 5xx`, 429, or **no first byte within a deadline** | 60 s |
| A problem with this one request (e.g. 400 on a voice ID or text) | `tts 400/422` | no breaker: this line is said locally, and the next one tries ElevenLabs |

Three details matter:

1. **A first-byte deadline.** Right now the session's only limit is `ClientTimeout(total=30)`. If ElevenLabs
   hangs, the room waits up to 30 s in silence. The wrapper should give ElevenLabs about 2.5 s to produce its
   first chunk, then cancel the request and speak locally. Once ElevenLabs has started streaming, the wrapper
   leaves it alone.
2. **A failure after audio has already played** (rare: the stream drops mid-sentence) is raised as it is today,
   the same way `FishTTS` does it. Saying the sentence again locally would repeat words. This still opens the
   breaker, so the next sentence and the next turn go straight to the local voice.
3. **One breaker shared by every agent and every path.** ElevenLabs is one account. The chain brain, hub
   announcements, fillers, web chat and voice previews all build their TTS through `make_tts`, so wrapping there
   covers them all. The agent editor's voice preview (`webchat.preview`, D66) should *not* fall back: a preview of an ElevenLabs voice
   that plays a local voice would mislead.

**How this helps the double-timer bug (being fixed by another worker; I didn't touch it).** The wrapper never
raises for a failure before any audio, so `chain._fetch` and the hub never see a TTS error for the
quota or offline cases. The fallback brain then has nothing to re-run the turn on. The other fix is still needed
for the mid-stream case above and for the case where the local engine itself fails. This plan only makes those
cases rare.

**Fish personas** (`FishTTS`, whose `fallback` is the brain's ElevenLabs voice) get the chain
Fish → ElevenLabs → local for free, because `make_tts(cfg["fallback"])` returns the wrapped ElevenLabs voice.

**Other features on the local voice:**

- ElevenLabs audio tags (`[laughs]`, D96) must be removed. The wrapper should report `tags` as the primary's, but
  `strip_tags` the text itself when the local engine speaks it.
- `previous_text` / `next_text` are ignored.
- A foreign-language line (`Foreign`, #36) would be spoken by an English voice. Supertonic 3 is multilingual
  (31 languages), so passing the language through is a possible follow-up, but I haven't verified how sherpa-onnx
  exposes the language for Supertonic.

## How the engine used gets logged

This mirrors the STT fallback, and most of the plumbing already exists:

- **Turn log and cost:** the wrapper sets `takes_meter = True` and writes `meter["model"] = "local/supertonic-3"`
  (or `"local/piper-libritts_r"`) when it speaks. `chain._fetch`, the hub and web chat already pass a meter and
  record `tts_usage(..., used=meter["model"])`. `turnlog/cost.py` already prices `local/` at $0
  (D149). The turn's TTS line then names the engine, and the cost drops to zero for those characters.
- **Why:** add `meter["fallback"] = "<reason>"` (e.g. `"quota_exceeded"`, `"ClientConnectorError: ..."`,
  `"first byte after 2.5 s"`, `"elevenlabs skipped after quota_exceeded"`), the same as `Transcript.fallback`.
  `tts_usage` carries it into the turn record. This is a small change in `speech/base.tts_usage` and in the three
  callers.
- **Server log lines**, in the same wording as the STT ones:
  `text to speech: elevenlabs failed (tts 401 quota_exceeded), speaking with local/supertonic-3; elevenlabs is skipped for 900 s`.
  When the local engine is used, it logs `text to speech: local/supertonic-3 said 62 characters (3.4 s of audio) in 0.51 s, because …`.
  There is one info line when the model loads.
- Optionally, a line on the health/status page that says "voice: local (ElevenLabs quota exceeded, retry at
  14:05)", so the cause is visible without reading logs.

## The plan (when Ryan says go)

Files, following #34's layout:

- `src/homespeak/voice/speech/local_tts.py` (new). It holds the model pins (`URL`, archive SHA-256, per-file
  SHA-256s, like `local.py`) and `fetch_model()` / `installed()` / `available()`. It also holds the
  `LocalTTS` engine: loaded on first use and kept, one synthesis at a time behind a lock, run in
  `asyncio.to_thread`, `num_threads=2`. Output goes through the numpy polyphase resampler to 16 kHz and is yielded
  in 100 ms chunks, with tags stripped.
- `src/homespeak/voice/speech/tts_fallback.py` (new). It holds `FallbackTTS(primary, local)` with
  `__getattr__` passthrough (`name`, `takes_context`, `takes_language`, `tags`, `billed_model`), `takes_meter`,
  a shared `_Breaker` with a per-reason duration, the first-byte deadline, and the logging. The STT module's
  `_Breaker` can be reused (moved to `base.py`) rather than copied.
- `src/homespeak/voice/brains/factory.py`: `make_tts` wraps ElevenLabs in `FallbackTTS` when the model is
  installed, unless the tts block says `local_fallback: false`. This follows `with_fallback` for STT. The key
  can't be `fallback` as it is for STT, because a Fish tts block's `fallback` already names its ElevenLabs voice.
- `src/homespeak/voice/speech/base.py`: `tts_usage` carries `fallback`. The three callers (`chain._fetch`,
  `hub` ×2, `webchat`) pass the meter's reason through. This is a small change.
- `src/homespeak/voice/webchat.py` `preview()` (D66 already promises "no fallback voice") and
  `evals/runner.py`: build their TTS with `local_fallback: false`, so neither plays or scores a different voice
  without saying so.
- `src/homespeak/cli.py`: add `homespeak tts fetch-model [--dir]`.
- `deploy/Dockerfile`: add `RUN homespeak tts fetch-model --dir /app/models/tts`.
- `NOTICE`: the model's license and attribution (OpenRAIL-M text and its use restrictions for Supertonic, or
  CC BY 4.0 for LibriTTS-R plus piper-phonemize/espeak-ng GPL for Piper).
- `docs/config.md` (`tts.local_fallback`), and a D-number in `docs/decisions.md`.

Tests (`tests/test_tts_fallback.py`, modelled on `test_stt_fallback.py`, with a fake primary and a fake local
engine, no model needed):

- quota 401 → the local voice speaks, the meter says `local/...` and `fallback: quota_exceeded`, and the breaker
  stays open for the long window
- connection error → local, breaker open 60 s; 400 → local for this line only, breaker closed
- no first byte within the deadline → the primary is cancelled, and the local voice speaks
- failure after the first chunk → raised, with no repeated audio, and the breaker opens
- breaker open → the primary is never called; after the window the primary is tried again
- tags stripped for the local engine; attributes pass through; with the model not installed, `make_tts`
  returns plain ElevenLabs
- resampler: output length, a 1 kHz tone passes, a 10 kHz tone is attenuated by at least 40 dB
- a guarded integration test (skipped without the model) that synthesizes one sentence and checks it is 16 kHz
  PCM of plausible length

Image size: about **+140 MB** for Supertonic 3 int8, with no new Python dependencies. Or about **+95 MB** for
Piper (75 MB voice + 20 MB espeak data), plus the phonemizer helper (piper-tts's espeakbridge, or the Debian
`espeak-ng` package, a few MB). The image is already over 1 GB with Parakeet.

RAM: 190-260 MB when loaded. It loads only on the first fallback (0.45 s, which is added to that first reply) or
when ElevenLabs hasn't answered by the deadline. It stays loaded after that, because onnxruntime doesn't reliably
give memory back. No compose change is needed.

About 1-2 days of work including tests. I'd suggest a Surface3 bench run with ElevenLabs forced off (a bad key in
a test config) before shipping.

## What Ryan needs to decide

1. **Engine and license.**
   - **Supertonic 3** (recommended: no GPL anywhere, numbers handled, 10 voices). Its weights are OpenRAIL-M:
     free to use and redistribute, including commercially, but with use-based restrictions (no deception,
     harassment, etc.) that we must pass on in NOTICE. It is not an OSI license. The repo itself stays MIT,
     because the weights are downloaded at build time, just as Parakeet's CC-BY weights are.
   - **Piper libritts_r** (fastest, clearest in the test, clean CC BY 4.0 voice). It needs a GPL-3.0 phonemizer.
     Keeping it in a separate helper process keeps the MIT code clean, but the published image would then
     contain GPL software (as it already contains LGPL zeroconf).
   - Either way, **don't use lessac-medium**, the Surface3 bench voice: its dataset license is research-only.
     The bench can keep using it offline, but it must not ship.
2. **Which voice.** Listen to the clips in `/tmp/ttsbench/listen/`. The most intelligible Supertonic voices were
   sid 8, 3, 9 and 7. Ideally the fallback sounds close enough to the agent's usual voice (gender, pace) that the
   change isn't jarring.
3. **How long to stay local after a quota error.** I suggest 15 minutes between retries. The quota will not come
   back until the billing cycle or a top-up, and each retry costs a request that fails. For network errors, 60 s.
4. **Whether to say anything when the voice changes.** For example, a line on the screens or the status page
   ("using the local voice: ElevenLabs quota exceeded"), or nothing at all. I'd suggest showing it on the status
   page only, and never speaking it.
