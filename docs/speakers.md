# Who is talking (speaker recognition)

Nightstand-voice #14, decision D37. The voice engine recognises who is talking from the audio of each thing said,
on the server's CPU, so "send that to my phone" and "send it to my car" go to that person without asking. Config:
[config.md](config.md#the-config-directory) (`speakers:`); the code: `src/homespeak/voice/speakers/`.

- **Does nothing until someone enrolls.** The model isn't even loaded until then.
- **Never for security.** A voice can be recorded, played back or imitated, and close relatives can sound alike.
  It only picks whose phone, car or "my ..." something is. Locks, garage doors, alarms, door openers and safe mode
  never read it (AGENTS.md; `tests/test_speakers.py` checks those files).
- **What is kept:** per person, a voiceprint per place they enrolled (512 numbers, where, when), in
  `data/voice/speakers.json` on the server (mode 600). No audio is kept for it: the
  enrollment phrases are dropped once the voiceprint is made. The turn log keeps the name and the score of each
  match, never the voice. Not in the config directory, the repo or a log.

## Enrolling (in person)

Takes about a minute per person, at the nightstand that will hear you most (its microphone is what it learns; the
web page works too, but a laptop's microphone sounds different). Not during a call or with the TV on.

1. Wake the nightstand and say **"learn my voice, I'm Jordan"** (or just "learn my voice"; it asks your name). The
   name must be one in `phones: people:` (or a car's `drivers:`): for example `jordan`.
2. It says "OK Jordan, I'll learn your voice. Repeat each sentence after me", then a sentence. Say it back at a normal
   volume within about five seconds of it finishing. Three sentences in all.
3. It says **"Got it, Jordan. I'll know your voice now."** If it says it didn't catch enough, or the phrases didn't
   sound like one voice, say "learn my voice" again. "Never mind" stops it and nothing is kept.
4. Check: say **"who am I?"**. It should say "You sound like Jordan." Then ask something and say "send that to my
   phone": it should go to your phone without asking whose (it would have anyway while you are the only person in
   `phones:`; the turns page's **Who** column shows `jordan 0.xx` for each thing you said).
5. Optional, for anyone else in the house: add them to `phones: people:` in voice.yaml first (restart the voice
   engine), then they do steps 1 to 4 with their own name.

From the page instead (the web page, e.g. https://homespeak.example.lan), **Settings > Voices > Enroll** next to the person,
then tap the mic and read each of the three sentences; it stops by itself when you stop talking (or tap again). It
records with the same microphone settings as the Talk tab, so do it on the phone or computer you talk to the page
from. Each place keeps its own print (a nightstand's "learn my voice" is `on voice-jordan`, the page's is `on this
page`, one per signed-in account), and the closest one is used, so enrolling at the page doesn't replace the
nightstand's.

## The web page: signed in is you

On the Talk tab the signed-in account is who "me" is, typed or spoken (D56): the page says **Signed in as Jordan** at
the top, the agent addresses you by name, and "my phone" is yours, without a voice match. The account is linked to a
person only by `logins:` under `phones: people:` in voice.yaml ([config.md](config.md)): the SSO username or
email (D61). A sign-in that matches a person's key or name but isn't listed is nobody. The local `admin` login is
nobody (D62), and the page says "Signed in as admin, not linked to a person".

Spoken turns still run the voice check, the same as a nightstand's, and each thing you said shows a line under it:
`Jordan · signed in, and the voice matches (0.62)`, `Jordan · signed in; voice: not sure (closest Jordan, 0.52)` or
`voice: too short to tell`. An unclear voice doesn't change who you are on the page. A **clear** match with a
different enrolled person does (D57, confirmed D63): signed in as Jordan with Sam talking, the turn is nobody's for
anything personal, and "my phone" asks whose. The turn log's **Who** says the same: `jordan sign-in+voice; voice jordan 0.62`, `jordan
sign-in; voice ? jordan 0.52 low_score`, `nobody: signed in jordan, conflict; voice sam 0.81`.

For a person's own mail and calendars (D44), a signed-in browser counts as that person being present, in that
browser only (D58, confirmed D64): their `owner` calendars are read there ([config.md](config.md#calendars)), and mail
will follow the same rule when it comes. Nightstands and the laptop have no sign-in: there the voice alone decides,
as before. Neither the sign-in nor the voice is ever used for locks, garage doors, alarms or safe mode.

## What the agent is told

Every turn's context ends with a **Speaker:** line, so the agent knows who is talking and how, and never says it
can't tell (D65): `Speaker: Jordan (signed in on this web page; typed).`, `Speaker: Jordan (signed in on this web page;
the voice matches too, 0.62).`, `Speaker: Jordan (recognised by voice, match 0.68).`, or `Speaker: not identified (a
weak voice match, 0.52, not enough to tell). Jordan is only the default name, not someone the server recognised.`
(also: too short, two voices too close, no voices enrolled, a typed sign-in that is nobody, or a conflict). A
recognised person's name replaces the agent's `{human}` for that turn. The base prompt tells the agent to use it,
to say how it knows when asked, and to be honest when nobody is identified. Only the model reads the line: the
"my ..." tools and the calendar gate read the server's own answer (`speaker_of`), never what the model says.

## Checking and tuning

- The turns page (port 8766) shows **Who** for each exchange: `jordan 0.74` (a match and its score), or
  `? jordan 0.41 low_score` (the closest, and why it wasn't used: `low_score`, `close_call` with another person,
  `too_short`). Same person typically scores 0.6 to 0.9 with this model; different people below 0.45.
- The voiceprint is made from the speech with 200 ms kept around it (since Dec 18 2026; before, 20 ms clipped the
  edges of words and cost the owner's web turns 0.03 to 0.08, enough to fall under 0.55).
- If your own turns often show `low_score`, enroll again at that nightstand (each place keeps its own print, and the
  closest is used), or lower `threshold` a little (0.5). If someone else is taken for you, raise it.
- `homespeak speakers eval` runs the model on the synthetic voices in `evals/speakers/` (CI does on every push).

## Deleting

Settings > Voices > **Delete** next to the person, or in the container `homespeak speakers delete jordan`
(`homespeak speakers list` shows who is enrolled). It takes effect at once. To turn recognition off and keep the
voiceprints: `speakers: { enabled: false }` in voice.yaml, then restart the voice engine.

## The model

3D-Speaker's CAM++ trained on VoxCeleb (English), exported to ONNX by sherpa-onnx and run by sherpa-onnx's Python
package. Chosen Dec 16 2026 for accuracy at its size and its licence: 0.65 % EER on VoxCeleb1-O with 7.2 M
parameters (3D-Speaker's README), 29.6 MB, Apache-2.0 (the model, 3D-Speaker and sherpa-onnx). Measured here: about
10 ms of one CPU core per second of speech and about 95 MB resident, well inside the stack's 640 MiB (183 MiB used
on the house's server, Dec 16). WeSpeaker's VoxCeleb models and NeMo's TitaNet are CC BY 4.0 and larger for the same accuracy;
SpeechBrain's ECAPA-TDNN needs PyTorch. The image downloads the file at build time and checks its SHA-256
(`voice/speakers/model.py`).

The eval's voices are synthetic (espeak-ng's formant synthesis, `tools/make_speaker_fixtures.py`), never a real
person's. On them: 16 of 16 phrases of enrolled voices named, a stranger never named, a takeover by voice refused,
a second name for an enrolled voice refused. A near-twin of an enrolled voice ("eve", 0.86 like "ann") is taken
for her twin: reported, not judged. Real siblings can do the same, which is one more reason it is never a key.
