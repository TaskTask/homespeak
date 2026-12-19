# Design: people

A plan (2026-12-17). Part of the [roadmap](../roadmap.md). **Built so far (D67):** `people.yaml` with `say`,
`aliases`, `role` (stored, not enforced), `phone` and `logins`, the People section of Settings (the only way to add a
person) and its API; it replaces `phones: people:` once the page saves. The calendar gate (D64) and the withheld
history and private shares (D44) use the same keys. Not yet: cars, calendars, lists and mail under the person,
`resolve()` in one place, devices' `owner:`.

## Goals

- **One record per person**: how to say their name, other names, their role, their phone, the cars they drive,
  their calendars, lists and mail. Speaker recognition, send-to and every provider use the same key for the same
  person.
- **One answer to "who is me"**, in one place, used by every tool that says "my": my phone, my car, my calendar, my
  list, my mail.
- **Personal connections stay with their person**: a person's mail, and their calendars at level `owner`, are
  read or written only when that person is recognised as the speaker; every calendar has an access level
  ([permissions](permissions.md#calendar-access-levels-d45), D44, D45).
- Nothing changes for a house that doesn't use it: with no `people.yaml`, today's `phones:` and `cars:` keep
  working.

## Non-goals

- **Accounts on the web page.** Sign-in stays the admin login and optional OIDC (D27, D32). A person record is not
  a login.
- **Presence** (who is home). Not here; maybe from HA later.
- **A contact book.** Only the people of the house, not everyone they might send to.
- **Security.** A recognised voice never opens, unlocks or disarms anything (AGENTS.md, D37). It is the gate for mail
  and for calendars by their level, and that gate is convenience-grade ([permissions](permissions.md)).

## Data model

A new file, `config/people.yaml`, written by core like every config file (checked, kept in `.history/`). No
secrets: logins are named by the secret that holds them.

```yaml
people:
  alex:
    say: Alex                       # how to say the name (default: the key, capitalised)
    aliases: [dad]
    role: adult                     # adult | kid | guest (permissions.md); default adult
    phone: { notify: mobile_app_alex_phone, platform: ios }       # the phone send-to target (HA companion app)
    cars: [rivian]                  # keys of cars.vehicles this person drives ("my car")
    calendars:                      # this person's; each with an access level (permissions.md, D45)
      - { account: alex-fastmail, name: Alex, access: owner }                  # only Alex, recognised
      - { account: alex-fastmail, name: Work, access: owner, say: your work calendar }
      - { account: alex-fastmail, name: Birthdays, access: known }             # any recognised person
    lists: { todo: alex-todo }      # optional: their own list(s); household lists are below
    mail: { account: alex-fastmail }                              # later (roadmap: mail); always owner-only
  sam:
    say: Sam
    role: kid
    phone: { notify: mobile_app_sam_phone, platform: android }

household:                          # no owner: a level of known, anyone or off (not owner)
  calendars:
    - { account: house-fastmail, name: Family, access: anyone }
    - { account: house-fastmail, name: School, access: known }
  lists: { shopping: shopping }

accounts:                           # how to reach a service; the login is in the secrets store, never here
  alex-fastmail: { kind: caldav, url: https://caldav.example.com/, login: ALEX_CALDAV }   # secrets ALEX_CALDAV_USERNAME/_PASSWORD
  house-fastmail: { kind: caldav, url: https://caldav.example.com/, login: FASTMAIL_CALDAV }
lists:                              # list keys to their provider (roadmap: lists)
  shopping: { provider: home_assistant, entity: todo.shopping_list }
  alex-todo: { provider: home_assistant, entity: todo.alex }
```

Devices say whose they are in `devices.yaml`, on the device's own record (D23), replacing `phones: devices:` and
`cars: devices:`:

```yaml
devices:
  voice-mac: { capabilities: [voice, display], room: office, owner: alex }
```

Voiceprints stay in `data/voice/speakers.json` (never config, D37), keyed by the person's key. A print under a key
that isn't in `people.yaml` still shows in the turn log and the Voices panel, which offers "add to people".

## Who is "me"

One function, `people.resolve(ctx, said=None) -> Person | None`, used by every "my" tool:

1. A name said ("send it to Sam", "Sam's car").
2. Who is talking: a clear speaker match (today's thresholds: score ≥ 0.55 and 0.1 above anyone else; kept for
   gated data too, D51).
3. Whose the device is (`owner:` in devices.yaml).
4. The only person listed.
5. Otherwise the tool asks ("whose phone?").

This is today's order in `tools/phone.py` `whose()` and `tools/car.py`, moved into one place.

**Mail and calendars use a stricter answer.** For mail and for calendars at `owner` or `known` (and anything made
from them), only step 2 counts: the device's owner or "the only person" is not enough, and a name said only says
whose data is wanted, not that the speaker may have it. `people.speaker(ctx) -> Person | None` returns the clearly
matched speaker or nothing; [permissions](permissions.md#owner-only-rules-d44) has the rules.

## How it plugs into the code

| Piece | Today | With people |
|---|---|---|
| Loader | `voice/config.py` reads `phones:`, `cars:`, `speakers:`, `calendar:` | A shared `homespeak/people.py` (core and voice) loads `people.yaml`; `homespeak check` validates keys used across files (cars, lists, accounts, devices' `owner`) |
| Send to a phone | `tools/phone.py` `whose()` | `people.resolve`; the phone target reads `person.phone` |
| Send to a car | `tools/car.py`, cars' `drivers:` | `people.resolve`; `person.cars` |
| Speaker recognition | `speakers/recognizer.py` `speaker_of()` returns a name; `say` from `phones: people:` | Returns a person key; `say` from the person record. The name in the turn's "Now:" line and `{human}` override as today (D38) |
| Calendar | `cal/` one CalDAV login, calendars in voice.yaml | One `Source` per account; each calendar has an owner (or none) and a level; the reader returns only what this speaker may hear |
| Lists | `tools/shopping_list.py`, one HA entity | `lists/` by key; "my list" through `people.resolve` (lists use the `lists` group, not the speaker gate) |
| Web page | Settings > Voices | A **People** page, the only way to add a person (D55): the records, each person's enrolled voices, their phone and cars; the Voices panel moves under it. API: `GET/PUT /api/people` with the same checks as agents |

## Migration

- No `people.yaml`: everything behaves as today, read from `phones:` and `cars:`.
- `homespeak migrate people` (and the page, on first open of People) writes `people.yaml` from `phones: people:`
  (say, aliases, notify, platform), cars' `drivers:` (into each person's `cars:`) and `phones: devices:` /
  `cars: devices:` (into devices' `owner:`; a device whose phone owner and car differ keeps the car in
  `cars: devices:` and says so). The global `calendar:` becomes `household: calendars:` with its login as one
  account and level `anyone` (how they behave today), so nothing is gated until someone changes a level or adds a
  person's calendar (which starts at `owner`).
- After a migration the old keys are dropped on the next save (as `side:` was, D39); loaded with a warning for one
  release.
- Voiceprints need no change: they are already keyed by the same names.

## Open questions

1. **Cars on the person or on the car?** (a) the person lists `cars:`; (b) the car keeps `drivers:`. *Recommend
   (a)*: one place for everything about a person; cars keep only car facts.

Decided: people are added on the web page only, never by voice (D55); calendar levels per calendar, a new one at
"only me" (D45), and the indirect paths follow the source calendar's level (D48).
