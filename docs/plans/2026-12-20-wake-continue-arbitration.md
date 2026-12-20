<!-- Copyright (c) 2026 TaskTask LLC -->
<!-- SPDX-License-Identifier: MIT -->

# Plan: a second opinion on the wake word, talking straight through it, and one device answering

Status: **proposal, nothing built.** Written 2026-12-20 for the owner to decide on. Issues: second-opinion wake
#81, continue talking #82, multi-device arbitration #83. Related: #16 (custom wake word), #18 (speaker ID), #49
(Satellite1), #70 ("didn't catch that" cue).

The three features depend on each other. Continue talking needs the device to send the audio from the wake word
onward (pre-roll). The second-opinion check runs on that same audio. A longer arbitration window only costs nothing
once the start of the request is buffered. So the order below is: fix arbitration's measured bug, then pre-roll,
then the verifier and better arbitration on top of it.

## What exists today

Measured on the house server on 2026-12-20 from the turn log (`turns.sqlite`, opened read-only: 157 live
exchanges in the last 7 days) and the code at `2c53dc0`.

**Wake path.** The device detects the wake word itself (Satellite1: microWakeWord `hey_jarvis` and `okay_nabu` on
XMOS channel 1; laptop: openWakeWord at 0.5 for 3 chunks of 80 ms in a row). It sends `wake{word, score, at}`
and plays the wake chime locally (D59). The server drops a wake below `min_wake_score` (0.5) and collects wakes for
`arbitration_ms` (150) after the first one. The highest score wins, and a tie goes to the last room used
(`devices/hub.py` `_arbitrate`). The others get `turn_reject`. The winner gets `turn_start`, and only **then** turns
its mic on (`satellite.cpp` `turn_start` -> `set_mic(true)`; the laptop's `mic()` sends nothing while
`turn is None`).

**Nothing checks the wake again.** HA's 2026.12 Labs "next-generation voice" does
([comparison](../2026-12-20-homespeak-vs-home-assistant.md)). The only guard is the score floor, and the
Satellite1 can't use it: microWakeWord gives the automation no probability, so the component always reports
`kWakeScore = 0.9` (`satellite.h`). Every Satellite1 wake in the log is 0.9.

**False wakes are real and costly.** On Dec 14, before the floor existed, the laptop woke at scores 0.25 to 0.47
during a meeting. It sent four stretches of meeting talk (10 to 20 s each) to speech to text and the model, and kept
the audio. The floor now stops those. A Satellite1 false wake would still get through, because it always says 0.9.

**Continue talking, today.**
- Satellite1: the audio between the end of the wake word and `turn_start` is lost. That is the 150 ms window plus a
  round trip, and on Wi-Fi often more. On Dec 20 "play ocean noise" said straight after the wake word was heard as
  "Flair Russian Noyes." and then as "Motion noise on." In both, the recording already holds speech in its first
  20 ms frame, so the start of the request was cut. Requests said after a short pause were heard right ("Which
  lights are on?", "What's the weather tonight?").
- Laptop: the same gap, plus the chime gate it had until Dec 17. Of nine "hey jarvis, what time is it" tests that
  evening (one-breath and paused; the log doesn't say which), eight were heard right and one as "Bye, visit." On
  Dec 13 one was heard as "Time is it?".
- The wake word is never in the STT audio on the first exchange, because the mic opens after it. If someone says it
  again in a follow-up, Scribe hears it and the model gets it: "Hey, Jarvis." was the whole utterance 3 times in
  the log.
- Screens have no mic. A tap on a screen opens a turn on its paired voice device (`tap`, no wake word), so
  continue talking doesn't apply to them. They only show the phases, from `state`.
- The Mac app has no wake word (hotkey and click only).

**Arbitration has a measured bug: two devices answered one wake.** On Dec 20 at 13:28:23 the Satellite1 and the
laptop (voice-ryan, Office) both heard "hey jarvis, which lights are currently on?". The laptop's wake reached the
server **368 ms** after the Satellite1's (`wake.rx` 4752369.638 vs 4752370.006). That is outside the 150 ms window,
so it started a second arbitration of its own and won it, since the Satellite1 was already in its turn and doesn't
take part. Both answered. Then the laptop's follow-up window heard the Satellite1's spoken reply and answered it
too ("Washington.", "Around 30, and rain is likely..."), for four exchanges. Two more facts make it worse:
- the Satellite1 has no room (`room` is empty in its turn records), so "last room used" can't break a tie;
- scores from different wake engines aren't comparable (microWakeWord's fixed 0.9 against openWakeWord's 0.99), so
  "highest score" picks by engine, not by who is nearest.

**Speaker ID** (#18, D37) is built and deployed, and inert until someone enrolls. It embeds what the STT heard at the
end of each exchange, on the winner's audio only. It needs at least 1 s of speech and is never used for security.

**Server headroom (VM 122).** 4 vCPUs, load average 0.06. The container is capped at 2 CPUs and 640 MB, and uses
0.07% CPU and 276 MB at idle. `sherpa-onnx` (with its own onnxruntime) is already in the image for speaker ID.

## 1. Second-opinion wake word (#81)

**How it works.** The device sends the wake word's audio with the wake (the pre-roll from section 2: about 1.5 s
ending at the detection). The server runs a second, bigger keyword model on it **while the turn already streams to
STT**. It doesn't wait for the verdict before listening. The verdict only has to arrive before the model is called
at end of speech, which is at least 0.5 s later. A pass costs no latency at all. A reject cancels the turn before
anything is said or done.

| Option | What | Cost on VM 122 (estimate, benchmark in step 1) | Notes |
|---|---|---|---|
| **A. sherpa-onnx keyword spotter (recommended)** | The Apache-2.0 zipformer KWS model (about 3 M parameters, int8) over the 1.5 s clip, with the wake phrase as its keyword | About 20-60 ms of one core per wake, +30-60 MB RAM; no new runtime (sherpa-onnx is in the image) | Open vocabulary: the same check works for a custom wake word (#16) without training a second model. A per-word threshold, tuned on recordings. |
| B. openWakeWord on the server | Port `laptop/wakeword.py` to the server, run `hey_jarvis` on the clip | About 10-30 ms per wake; needs the onnxruntime package in the image | The pre-trained models are **CC BY-NC-SA** (non-commercial), so not for TaskTask's product. Only `hey_jarvis`, `alexa` and `hey_mycroft`. |
| C. Transcript check only | Pass if Scribe's text for the pre-roll starts with something like the wake phrase | No CPU | Weak: Scribe mangles the wake word ("Bye, visit."). Good as a second signal next to A, not alone. |

**On a rejected wake:**
- **LED:** back to idle straight away, with no error colour. The server sends `turn_end{reason: "false_wake"}`
  (a new reason, protocol 1.4), and an old device just ends the turn.
- **Sound:** none. The device's own chime has already played (D59), and an error sound for a wake nobody meant would
  be worse than the chime. Ryan's call: hold the chime until the verdict instead. That makes a real wake's chime
  about 100-300 ms later, but then a false wake makes no sound at all.
- **Turn log:** yes, a row with `wake.verify{engine, score, passed: false}` and no STT, model or reply, so false
  wakes can be counted per device and night. **Audio: only the 1.5 s wake clip**, kept like other turn audio
  (`keep_audio_days`), and never what came after it. That is enough to tune the threshold, and it doesn't keep the
  room's conversation. Ryan's call: keep the clip or keep no audio.
- The STT session already opened is closed and its text dropped. Nothing reaches the model.
- Push-to-talk, screen taps and alert turns are never checked.

**Tuning.** It is off by default and logs only at first (`turns.wake_verify: log`). After a week of real wakes, and
the overnight test with the ocean sound playing from #16, set the threshold and switch it to `enforce`.

**Estimate:** A: 10-14 worker hours (benchmark, verifier, protocol reason, log, tests, docs), after the pre-roll.
C on top of A: +2 h. B: 6-8 h, but the licence rules it out.

## 2. Continue talking (#82)

**Goal:** "Hey Jarvis, what time is it?" in one breath, with no pause and no second prompt.

**Device side: a ring buffer and pre-roll.**
- Keep the speech channel (Satellite1: XMOS channel 0, echo-cancelled) running into a 2 s ring buffer in PSRAM
  while idle (64 KB at 16 kHz). The mic already runs for the wake word on channel 1. Channel 0 is only routed
  into the component's buffer and not sent anywhere until a wake. While muted the buffer is cleared and not filled.
- On a wake, send `wake{..., pre_ms}` and then, **straight away and without waiting for `turn_start`**, the ring's
  last 1.5 s (`pre_ms` = 1500) followed by live frames, tagged with the turn number the device proposes. On
  `turn_reject` stop sending and discard. The server buffers frames that arrive before the turn is decided, and
  drops them for the losers.
- The laptop client does the same from its own mic (no channel split; no echo cancellation, so it keeps the
  chime-tail rule). The Mac app has no wake word, so it needs nothing for now. The future XIAO/ReSpeaker board
  firmware does the same as the Satellite1.

**Cutting the wake word out of the STT audio.**
- The server knows where the wake word ends: at `pre_ms` back from the first live frame. That is where microWakeWord
  and openWakeWord fire (a little after the word ends; their sliding windows add 80-240 ms).
- STT gets audio from **the detection point minus 150 ms**. That keeps the start of a request said with no pause,
  and the margin may let the end of "Jarvis" through.
- The transcript is cleaned as well: a leading wake phrase ("hey jarvis", "jarvis", "okay nabu" and Scribe's usual
  mishearings, from a small table per wake word) is stripped before the model sees it. The same applies to
  follow-ups, so the 3 logged "Hey, Jarvis." follow-ups would become empty and quiet.
- If what is left is empty (only the wake word was said, then a pause), the turn keeps listening up to
  `no_speech_seconds` instead of ending. Scribe's VAD commit on the pause after the wake word must not end the
  utterance then.
- Speaker ID gets the **whole** pre-roll, wake word included. That is about 0.6 s more speech, which helps it reach
  its 1 s minimum on short requests ("what time is it?").
- The second-opinion check (section 1) gets the 1.5 s up to the detection.

**Measuring it.** A spoken test set in the house: 10 one-breath and 10 with-a-pause requests per device type
(Satellite1, laptop), scored as "first word heard right". Before the change, 1 in 9 laptop tests mangled the first
word on Dec 17, and on Dec 20 both Satellite1 requests that began right at the wake word were misheard. The
target is no lost first word in 20 tries. The test needs Ryan in the room, so it is evenings or Friday to Monday.

**Estimate:** 18-24 worker hours. That is the Satellite1 component (ring buffer, pre-roll send, reject handling, host
tests) 7-9 h; the laptop client 2-3 h; the server (early frames, cut point, transcript strip, wake-only keeps
listening, protocol 1.4 docs) 7-9 h; and tests, evals and README 2-3 h. Plus about 1 h of Ryan's time in the room.
The cheap alternative, stripping the transcript only, is 2-3 h. It fixes the "Hey, Jarvis." follow-ups but not the
cut first word.

## 3. Multi-device arbitration (#83)

**Step 1, now: fix the double answer (4-6 worker hours).** It needs no device change.
- **Late wakes lose.** A wake that arrives within `late_wake_ms` (1500) after another device's wake opened a turn
  is rejected (`turn_reject{reason: "other_device"}`). The Dec 20 one came 368 ms late.
- **A busy room is busy.** While a device is in a turn (and in its follow-up window), wakes from other devices in
  the same earshot group are rejected. An earshot group is the device's `room` by default, or `earshot:` in
  devices.yaml for a laptop that hears the next room. This also stops one device answering another's reply.
- Give the Satellite1 a room on the Devices page. Ryan does this, one field.

**Step 2, with pre-roll: pick the nearest device (12-16 worker hours).**

Signals, best first:
1. **Speech level over noise (SNR).** Each device measures the wake word's level against its noise floor just before
   it (from the pre-roll it already holds) and sends `wake{snr_db, level_db}`. This is comparable across devices once
   each has a calibration offset (`wake_bias_db` per device, default 0). The Satellite1's mic boost (PR #78) changes
   its level. It is better measured on the device than the server, because it then works before any audio is sent.
2. **Wake score**, per engine. It is only compared between devices of the same engine. microWakeWord's fixed 0.9 is
   ignored for ranking.
3. **Room and presence.** The room used last, and HA occupancy (the Satellite1's radar, room sensors). It only
   breaks ties.

**Window:** keep 150 ms by default. With pre-roll nothing is lost while the server waits, so it can go to 300 ms if
the logs show late wakes inside the group (the laptop's 368 ms). The only cost is the LED switching to "listening" a
little later, because the chime already plays at once on the device. Wakes after the window fall under the late
rule above.

**Ties** (within 3 dB): a device with a ringing timer or alarm wins, then a per-device `priority:`, then the room used
last, then the first wake. **Timers already running:** a wake on a device that is ringing stops the ring there and
opens no turn (today's behaviour, unchanged). The server treats that as the group's wake, so no other device opens a
turn for it. A timer counting down doesn't affect arbitration. "How long is left?" is answered by whichever device
wins, from the house's timer list. **Per-device preferences:** `priority:` (a nightstand over the laptop),
`wake_bias_db`, `earshot:`, and `never_wins_over:` for a stand-in client such as the laptop.

**Speaker ID fit.** Arbitration doesn't use who is talking, and must not: it isn't a security signal, and it's known
only after end of speech. The two help each other in one way only: the winner by SNR is also the cleanest audio for
the voiceprint. With pre-roll, speaker ID gets the wake word's audio too, as above. The turn log already stores both
`wake` and `speaker`, so mistakes in either can be checked against the other.

**Estimate:** step 1 4-6 h; step 2 12-16 h, which needs the pre-roll first for the SNR measurement on the Satellite1.

## Recommendation and order

| # | Work | Worker hours | Needs |
|---|---|---|---|
| 1 | Arbitration step 1: late-wake and busy-room rules; Satellite1's room set | 4-6 | nothing; Ryan sets the room |
| 2 | Continue talking: ring buffer, pre-roll, wake-word cut, transcript strip | 18-24 | Satellite1 OTA; Ryan in the room for the test (evenings or Fri-Mon) |
| 3 | Second-opinion wake, option A, in log-only mode, then enforce | 10-14 (+2 for C) | 2; a week of logs and the overnight test (#16) |
| 4 | Arbitration step 2: SNR, bias, earshot groups, ties | 12-16 | 2 |

The total is about 44-60 worker hours. Item 1 should go first and alone, because it fixes a bug seen in the house
today.

## Decisions for Ryan

1. Approve item 1 (the double-answer fix) to be built now?
2. Rejected wakes: keep the 1.5 s wake clip in the turn log for tuning, or keep no audio at all?
3. Wake chime: keep playing it at once (a false wake still chimes), or hold it until the server's check (100-300 ms
   later on every real wake, silent on a false one)?
4. Verifier engine: sherpa-onnx KWS (Apache-2.0, works for a custom wake word), as recommended, or openWakeWord
   (non-commercial models)?
5. The laptop (voice-ryan, Office) hears the Satellite1's wakes: give it `never_wins_over` the Satellite1, or stop
   running its wake word while the Satellite1 is in earshot? And which room is the Satellite1 in?
