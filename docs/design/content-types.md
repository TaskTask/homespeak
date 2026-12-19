# Design: content types for results

A plan (2026-12-17); not built. Part of the [roadmap](../roadmap.md).

## Goals

- **Typed results**: a route, a place, a recipe, a list, a calendar event, a photo, plain text, each a real
  thing with fields, not a string the model wrote.
- **Screens render them**: one way to show each type on every display, with a text fallback for anything a
  screen doesn't know.
- **Each send-to target says what it accepts** (a car: a place; a printer: a recipe, a list, text), with a few
  fixed conversions (a route's destination is a place).
- **The server, not the model, makes what is sent and shown** (as `send_to_phone` already does, D35).
- Content made from mail or a calendar carries that source's access level and owner (D44, D45), so the rules in
  [permissions](permissions.md) can follow it.

## Non-goals

- A rich document format or HTML on devices.
- The model writing content: it only picks which result ("the route", "that") and where.

## The types

| Type | Fields | Made by | Text fallback |
|---|---|---|---|
| `text` | `title`, `body` | any answer (today's `answer`) | itself |
| `place` | `name`, `address`, `point` (never logged, never to the model) | travel's place search, an event's location | name, address |
| `route` | `to` (a place), `minutes`, `distance`, `leave_by`?, `map` (a picture), `links` (Apple, Google) | `get_travel_time` | "22 min to Maple Middle School, leave by 3:10" |
| `recipe` | `title`, `serves`?, `time`?, `ingredients[]`, `steps[]` | `show_recipe` | title, ingredients, numbered steps |
| `list` | `title`, `items[]`, `checked[]`? | lists | title, items |
| `event` | `title`, `start`, `end`, `location`? (a place), `calendar` | the calendar | "Soccer, Sat 10:00 at Riverside Park" |
| `photo` | `jpeg` (kept in the data directory, short TTL), `caption`?, `taken_at`?, `place`? | cameras, photos | caption |

Every item also has `access` (`{level, owner}` of the calendar or mailbox it was made from: `owner`, `known` or
`anyone`; none for everything else) and `untrusted` (made from outside text: web, calendar, mail, camera labels).

In code: `homespeak/content/` (dataclasses, `to_text()`, `to_json()` for the wire), replacing `tools/phone.py`
`Share`. `Conversation.recent` keeps the latest of each type, as it keeps `answer`, `route`, `recipe` and `list`
today (30 minutes, carried into the device's next conversation).

## Screens

Display devices say what they render in `hello`: `caps.render: [text, recipe, route, photo, list, event]`.
The server sends one message, `show{type, data, text, hold}` (`text` always present: the fallback), and for a
type the screen doesn't list it sends the fallback, or for `route` and `photo` the picture pop-up that route maps
use today. The existing `recipe` message stays for firmware that has it (read as `show{type: recipe}`). The web
page's chat renders the same JSON as cards.

## Send-to targets

```python
class Target(Protocol):
    name: str                      # "phone", "car", "screen", later "tv", "email", "printer"
    accepts: tuple[str, ...]       # content types it takes as they are
    async def send(self, item: Content, to: Person | Device) -> Sent: ...
```

| Target | Accepts | Converts |
|---|---|---|
| phone (HA companion app) | text, route (opens in Maps), place, recipe, list, event, photo | anything else as text |
| car (the maker's API per car, D49; [roadmap](../roadmap.md#send-to)) | place | route → its destination; event → its location; nothing else |
| screen ("put that on the kitchen screen") | what that screen renders | text fallback |
| email (later) | everything | — |
| printer (later) | recipe, list, text | event → text |

Conversions are fixed in code (`route → place`, `event → place`, `* → text`); "send the recipe to the car" is
answered "the car only takes places". Content with an `access` level follows [permissions](permissions.md#the-indirect-paths):
sent only while the speaker may still hear it.

Config is only what already exists: a target is set up by the person it belongs to (`phone:`, `cars:` in
[people.yaml](people.md#data-model)) or a device record; no per-type settings.

## Migration

- `Share(kind=answer|route|recipe|list)` becomes `text`, `route`, `recipe`, `list`; `send_to_phone` reads the
  same recent items; behaviour and evals unchanged.
- Route maps keep the picture pop-up path; the `recipe` screen message keeps working.
- `caps.render` absent means today's set: `text`, `recipe`, and pictures.

## Open questions

1. **One `show` message or one per type?** (a) generic `show{type, data, text}`; (b) a message per type, like
   `recipe`. *Recommend (a)*: new types need no protocol change, and the fallback is built in.
2. **Camera photos to phones**: (a) allowed like any photo; (b) only by an event rule, never "send that".
   *Recommend (a)*, since a person asked for it on purpose.

Decided: one tool, `send_to(what, target, person)`, for every target (D53); `send_to_phone` and `send_to_car`
fold into it. Content from a calendar follows its level on every path (D48).
