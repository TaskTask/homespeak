# Design: permissions (coarse)

A plan (2026-12-17). Built so far (2026-12-18): calendar access levels and the person-present gate for calendars
(`voice/personal.py`, [config.md](../config.md#calendars), D64), including the briefing; mail's rule is there for
when mail comes. Roles, groups, people.yaml and writes are not built. Part of the [roadmap](../roadmap.md). Decisions: D41 (coarse, not per action),
D44 (a person's own mail and calendar need that person, present and recognised), D45 (an access level per
calendar).

## Goals

- **Coarse on purpose** (D41): a role per person, a few capability groups that a device can switch off, and safe
  mode exactly as it is. No per-action or per-entity permission lists.
- **A person's own mail and calendars need that person** (D44): only that person, recognised as the speaker, can
  have them read or written, directly or through anything made from them.
- **Each calendar says who may hear it** (D45): only its owner, any recognised person, anyone, or not available.
- **Nothing changes until it is set up**: no roles, no groups off, and today's calendars kept as they are.

## Non-goals

- Enterprise-style access control: per-action rules, per-entity lists, custom roles, audit exports.
- **Security from a voice.** Locks, garage doors, alarms, door openers and safe mode never read the role or the
  speaker. Safe mode (`ha/safety.py`, `safe_mode:` in entities.yaml) stays the only control there.
- Per-person sign-in on the web page (sign-in stays admin and OIDC).

## What speaker recognition is now

Until now the rule was "speaker recognition is never a security control". With D44 and D45 it is **the gate for
personal mail and calendars**, and it is a **convenience-grade gate**: a recording of the person, a similar voice
(a sibling, a parent) or a good voice clone can fool it. It keeps one household member from hearing another's
mail by asking; it does not stop someone determined. What limits the damage:

- **No bulk reading or export.** Answers cover one thing or a short window ("what's next", "today", "any mail
  from the school?"). There is no "read me all my mail", no "send my whole calendar", no forwarding mail.
- **Writes need a spoken yes**, and start as additions only (add an event; no delete, no reply, no sending mail).
- **A per-device off switch** (groups `calendar` and `mail` off, for shared rooms) and **a per-person off
  switch** (`personal_by_voice: false`: that person's mail and owner-only calendars are never reached by voice).
- **Every gated access is in the turn log** (who, score, device), so a wrong match can be seen.
- It never reaches locks, doors, alarms or safe mode, whatever it says.

When the gate is built, AGENTS.md's rule says exactly this: never security; a convenience-grade gate for mail and
calendars only.

## Roles

Each person has a `role:` in [people.yaml](people.md#data-model): `adult` (the default), `kid` or `guest`. The
speaker decides the role: a **clear match** gets that person's role. Anything else (no match, a low score, a close
call, too short) is **unrecognised** and gets the device's `default_role` (D50). That defaults to `adult`, so nothing
changes for a house where nobody has enrolled; set `guest` on devices in shared rooms.

## Capability groups

Every tool belongs to one group. Eight groups:

| Group | What | adult | kid | guest |
|---|---|---|---|---|
| `home` | Lights, switches, climate, covers, scenes, good night (`entities.yaml`, non-security) | on | on | on |
| `security` | Locks and garage doors: status, lock, close (safe mode limits it as today) | on | on | off |
| `media` | Music and speakers | on | on | on |
| `web` | Web search, recipes | on | on | on |
| `lists` | Household lists (shopping), and a person's own list for that person | on | on | off |
| `send` | Send to a phone, car, screen or other target | on | own phone only | off |
| `calendar` | Calendars, each at its own access level (below) | by level | by level | by level |
| `mail` | The speaker's own mail only | own only | own only | off |

Timers, alarms, sleep sounds, time and "stop" are in no group: they always work.

A device can switch groups off for everyone on it (`off:` in devices.yaml). **What a turn may use is the device's
groups ∩ the speaker's role's groups**, and for calendars, the calendar's level. A refusal is a short spoken line
("That isn't available on this device"), returned by the tool, as safe mode's is.

## Calendar access levels (D45)

Every calendar Homespeak can reach has one `access:` level:

| Level | Who may hear it (and write to it, with a yes) |
|---|---|
| `owner` | Only its owner, present and recognised as the speaker (D44) |
| `known` | Any recognised person (a clear match for anyone in people.yaml) |
| `anyone` | Anyone, unrecognised voices and typed web chat included |
| `off` | Not available to Homespeak at all (not read, not listed) |

A calendar has an owner when it is listed under a person in people.yaml; a calendar under `household:` has none and
can't be `owner`. **A newly connected calendar starts at `owner`** (D45). Mail has no levels: always owner-only.

## Owner-only rules (D44)

These apply to `owner` calendars and to mail, for **reading and writing**:

1. **Only that person, recognised as the speaker.** The utterance that led to the tool call must be a clear match
   for the owner (today's thresholds: score ≥ 0.55 and 0.1 above the next person; no stricter match, D51). Another
   recognised person does not get it ("what's on Alex's calendar?" from Sam is refused). A low-confidence match is
   unrecognised. The device's owner, "the only person" and a name said never stand in.
2. **Unrecognised voices get none of it**, on any device, whatever the device's default role. `known` calendars
   follow rule 1 with "any person in people.yaml" in place of the owner.
3. **On the web page the signed-in person is present** (D58), for typed and spoken turns, in that browser only: the
   account maps to a person by `logins:` (D56). A spoken turn's voice is still checked; a clear match with a
   different enrolled person makes the turn nobody's (D57). A sign-in that maps to nobody (one not listed in
   `logins:`, D61; the local `admin`, D62) is unrecognised when typed, and matched by voice like a device when
   spoken. Confirmed by the owner (D63, D64).
4. **Writes** ("add the dentist Tuesday at 3 to my calendar"): the request itself must match. The confirming
   "yes" is too short to match, so it counts only on the same device, within the follow-up window, with no other
   speaker recognised in between.
5. **Checked when the tool runs**, not when the tool list is offered: the speaker match finishes while the model
   thinks (about 10 ms per second of speech), and the tool waits for it.

### The indirect paths

Each follows the level of the calendar the event came from (D48), and mail is always owner-only.

| Path | Rule |
|---|---|
| **Morning brief** ("good morning": weather and the first event) | The first event is taken only from calendars the speaker may hear. Unrecognised: only `anyone` calendars. |
| **Calendar reminders as incoming events** ([events](events.md)) | `anyone`: by the events rules. `known`: shown and spoken only on devices with an owner, and on shared devices as "Reminder" with no details. `owner`: **the owner's phone only** (D52); never shown on any screen (a shared device, or one the owner owns in a shared room) and never spoken. No phone set: not delivered. Whether a private-room device may opt in is open question 2. |
| **Travel from an event** ("when do I need to leave for the soccer game?") | The event is looked up only in calendars the speaker may hear. The answer (place, time) takes that calendar's level (next rows). |
| **Send-to** | Content made from a calendar carries its level and owner ([content types](content-types.md)). "Send that" works only while the speaker may still hear it: `owner` content to the owner's own targets, or to someone else's after a spoken yes. **Built (2026-12-17), stricter:** a share made in an exchange that read a gated calendar is sent only to the person it was read for, when they ask; no spoken-yes path to someone else yet. |
| **Context when someone else speaks next** | Tool results and replies carry the level and owner of what they were made from. When the next utterance's speaker may not hear it (another person for `owner`, an unrecognised voice for `known`), those messages are **withheld** from the model's history (as untrusted web text is dropped today, `UNTRUSTED_TOOLS`) and the items in `Conversation.recent` are hidden. They come back if a speaker who may hear them speaks again within the conversation, and are dropped when it ends. **Built (2026-12-17), simpler:** the answer of an exchange that read a gated calendar is always withheld from the history (whoever speaks next), with a note telling the model to call the tool again, which checks who is talking; the owner's follow-up just reads it again. |
| **The screen** | A reply from an `owner` or `known` calendar or from mail shown on a paired screen is not held past the end of the conversation (it closes like a timed-out reply), and a new speaker's turn replaces it. |
| **Turn log** | Kept as today (admin sign-in only), with a mark on gated turns. |

## Data model

Roles are fixed in code (the table above); config only picks them.

```yaml
# people.yaml (people.md)
people:
  alex:
    role: adult
    calendars:
      - { account: alex-fastmail, name: Alex, access: owner }
      - { account: alex-fastmail, name: Work, access: owner }
      - { account: alex-fastmail, name: Birthdays, access: known }
    mail: { account: alex-fastmail }               # always owner-only
  sam: { role: kid, personal_by_voice: false }    # Sam's mail and owner-only calendars are never reached by voice
household:
  calendars:
    - { account: house-fastmail, name: Family, access: anyone }
    - { account: house-fastmail, name: School, access: known }
    - { account: house-fastmail, name: Holidays, access: off }

# devices.yaml
devices:
  kitchen:   { capabilities: [voice, display], room: kitchen, default_role: guest, off: [mail] }
  voice-mac: { capabilities: [voice, display], room: office, owner: alex }
```

## How it plugs into the code

| Piece | Change |
|---|---|
| `tools/base.py` | `Tool.group`; `ToolContext.speaker` (the clear match or none) and `ToolContext.allowed` (device groups ∩ role groups), filled per exchange |
| Tool call path (`brains/`, `devices/hub.py`, `webchat.py`) | Before a tool runs: is its group allowed? For calendars and mail, may this speaker hear this source? A refusal is the tool's result |
| `speakers/recognizer.py` | Unchanged matching; gated tools await its result |
| `cal/`, `mail/` | Each calendar knows its owner and level; the reader is asked for "what this speaker may hear" and never returns the rest |
| Content, history | `tools/phone.py` `Share` (then [content types](content-types.md)) and tool-result messages carry `{level, owner}`; the history filter withholds what the speaker may not hear |
| `ha/safety.py` | Untouched. Safe mode reads neither roles nor speakers |
| Core | People page: role, `personal_by_voice`, each calendar's level; device editor: `default_role` and groups off |

## Migration

Nothing changes on upgrade: everyone is `adult`, every device `default_role: adult` with no groups off, safe mode
is unchanged, and today's calendars (the global `calendar:` in voice.yaml) move to `household:` at **`anyone`**,
which is how they behave today ([people migration](people.md#migration)). A calendar connected after that starts
at `owner`. The page shows each calendar's level so the move to `known` or `owner` is a deliberate choice.

## Open questions

1. **Kids and web search**: (a) as adults; (b) off for kids. *Recommend (a)* for now; a filter is a later design.
2. **Owner-only reminders on a private-room device** (a nightstand the owner owns): D52 keeps them off every
   screen and unspoken, phone only. Should a device be able to opt in (a `private: true` on the device record)?
   *Recommend no* until someone asks: Homespeak can't tell who else is in the room.

Decided (2026-12-17): indirect paths follow the source calendar's level (D48); an unrecognised voice gets the
device's `default_role` (D50); gated data keeps today's match, 0.55 and a margin of 0.1, with the warning that a
recording or a similar voice can fool it (D51); an owner-only reminder is never shown on a screen, not even on a
device the owner owns in a shared room, and goes to the owner's phone only (D52).
