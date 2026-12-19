# Working on Homespeak

For people and coding agents. Start with the [README](README.md); decisions so far are in
[docs/decisions.md](docs/decisions.md) (add one there, briefly, when you decide something the plan left open).

## Definition of done for a feature commit

A commit that adds, changes or removes something a user can say or hear is done when:

1. **The README capabilities are updated in the same commit.** That means [What it can do](README.md#what-it-can-do)
   (an example phrase or two, and the marks: **not live** until the server runs the commit, **not tried in the
   room** until someone has used it from the bed) and [Planned](README.md#planned) (it links the
   [issues](https://github.com/TaskTask/homespeak/issues) and keeps a dated copy: add an issue when it opens; when one closes, take it off and describe the feature in What it can
   do). Also update the marks when a deploy or a test in the room changes them.
2. Unit tests cover it, and `pytest` passes.
3. Eval cases in `evals/cases/` cover what the assistant should do with the new words. Mark a case `must_pass` if
   failing it would do the wrong thing in the house. Run it scored, and commit the `evals/replay/` entries so CI
   covers it with `--replay`. A change to the system prompt or a tool description changes every cache key, so
   re-record the whole text set for every agent (and drop the stale entries) in the same commit or the next one:
   [Re-recording](README.md#evals).
4. Docs that describe it ([docs/protocol.md](docs/protocol.md), [docs/config.md](docs/config.md),
   [docs/deploy.md](docs/deploy.md)) still match it.

## Ground rules

- Every source file we write starts with the two-line header `Copyright (c) 2026 TaskTask LLC` /
  `SPDX-License-Identifier: MIT` in its comment syntax (`python tools/check_headers.py --fix` adds it; pytest checks
  it). Code adapted from another project keeps its own notice instead: list it in NOTICE and in the tool's `SKIP`.
- Rules every voice agent needs (tools, the house, brevity, safety) go in `prompts/base.md`, once; it ships with the
  code. A persona (`agents/<name>.md` in the config directory, edited on the web page; the starting ones are in
  `prompts/agents/`) holds only who that agent is and how they talk; it never repeats or loosens a base rule.
  The evals' default agent prompt (`evals/house`) must stay what the evals were recorded with, or re-record them.
- No secrets, IP addresses or personal details in the repo. House data (entities, devices, agents, calendars) is
  config in the config directory, not code; `config.example/` is a made-up house. The evals' house (`evals/house`)
  is the one exception until #2.
- Core is the only process that writes the config directory, and every save goes through `Store.commit` (checked
  by the voice engine's loader, kept in `.history/`). The voice engine changes agents only between turns.
- Keys only come from the environment (the server's environment, or your shell's locally) or the secrets
  store (`data/secrets.yaml`, set write-only from the page). Never put a key in the repo, the config directory, a
  log or a commit. Model calls go through OpenRouter only (D43).
- `voice/entities.yaml` (config) is the only list of what voice can see or change. Locks, garage doors, alarms and door openers are
  security devices: safe mode (`safe_mode:` in entities.yaml, on by default; `ha/safety.py`) lets voice read them and
  only lock or close them, enforced in `ha_control` before any HA call. Never add a tool, action or voice path that
  changes safe mode or reaches HA around that check, and don't list a script that unlocks or opens anything.
- Speaker recognition (`voice/speakers/`, who is talking) only picks whose phone, car or "my ..." something is. It is
  never a reason to allow anything security-sensitive: no lock, garage door, alarm, door opener, safe-mode change or
  any other permission may read it. One exception (D44, [permissions](docs/design/permissions.md)): mail and
  calendars are reached only as their access level allows (a person's mail and "only me" calendars only when that
  person is present: recognised as the speaker, or signed in on the web page in that browser, D45, D64;
  `voice/personal.py`, built for calendars); that is a convenience-grade gate (a recording or a similar voice can fool it), never a security control. Voiceprints live only in the data directory (`data/voice/speakers.json`), never
  in the config directory, the repo or a log; no audio is kept for it; test fixtures are synthetic voices only.
- The home's location reaches the assistant only at town level (coordinates rounded to 0.1°, `ha/home.py`).
  Never put exact coordinates in logs, the repo, eval snapshots, replay files or test fixtures; HA snapshots drop
  them.
- Web search results, calendar events (an invitation is text from anyone) and music titles are untrusted: while one is in the
  conversation, no tool that changes the house runs, and they are left out of the follow-up history
  (`UNTRUSTED_TOOLS` in tools/base.py).
- Use Home Assistant for what is closely tied to it (home control, HA to-do lists, Music Assistant speakers) and go
  straight to a service otherwise (the owner, Dec 13): the calendar is read from Fastmail over CalDAV (`cal/`). Cars
  never go through Home Assistant (D42). Providers per domain: [docs/roadmap.md](docs/roadmap.md). Service
  logins come from environment variables; never log them, put them in errors, or pass them to the model.
- The owner commits and pushes straight to `main`; CI builds the image, and the server is updated by pulling it.
