# Send to a car: the Rivian

> **Retired path (decision D42, 2026-12-17).** Cars never integrate through Home Assistant: it has no real
> per-user permissions and keeps integration tokens unencrypted. What follows describes the code as built, which
> stays in dry run; **don't install the integration or turn `dry_run` off.** The path we control is planned in
> [roadmap.md](roadmap.md#send-to), and nothing is sent to a car without the owner's say.

"Send that to the Rivian" (`send_to_car`, decision D36) sends a destination to the car's navigation through Home
Assistant's `rivian.send_location` action, from the unofficial integration
[bretterer/home-assistant-rivian](https://github.com/bretterer/home-assistant-rivian) (checked at 2.1.0, Dec 10
2026). Homespeak only calls the action; the Rivian sign-in lives in Home Assistant.

Until the steps below are done, and `cars: dry_run:` is turned off, nothing reaches a car: with `dry_run` on (the
default) the tool logs the call it would make and the agent says it's in test mode.

## What the action takes

From the integration's `services.py` (`SEND_LOCATION_SCHEMA`) and README (Navigation):

| Field | What Homespeak sends |
|---|---|
| `device_id` (required) | the car's Home Assistant device id, from `cars: vehicles: <car>: device_id` |
| `location` (`latitude`, `longitude`) | the coordinates of the place `get_travel_time` found and named aloud (or the place the user named, found the same way) |
| `destination` (text Rivian looks up) | never: Rivian could find a different place; it also can't go with `location` |
| `place_id`, `name`, `address` | never: `name` only goes with a Rivian search result's `place_id` |

With neither `location` nor `destination` the action sends Home Assistant's home, so Homespeak always sends a
location. The car starts navigating there, or adds it as a stop if it is already navigating. The action needs only
the signed-in Rivian account, not a phone key paired over Bluetooth. Errors: `service_not_found` (the integration
isn't installed or loaded: the agent says sending to the car isn't connected yet), `location_rejected` (Rivian
refused it), `location_failed` (Rivian couldn't be reached).

## Install and sign in (the owner, in Home Assistant)

1. **Install from the Marketplace** (HACS, built into Home Assistant since 2026.11): **Settings > Marketplace >
   Add from link**, enter `https://github.com/bretterer/home-assistant-rivian`, and add it (adding a repository asks
   to connect GitHub first). If it asks what type it is, choose **Integration** and add it again. Open **Rivian
   (Unofficial)** and **Install**. Restart Home Assistant.
2. **Rivian account.** The integration's README recommends a separate Rivian account for Home Assistant: in the
   Rivian app, invite a new driver (for example `you+ha@your-domain`) to the vehicle, accept it, and sign in to the
   Rivian app once with that account so it is linked to the vehicle (its sensors don't show until then). Turn on
   two-factor authentication for it. Using the main account also works; the README warns an account can be locked
   by unofficial use.
3. **Add the integration:** **Settings > Devices & services > Add integration**, search **Rivian (Unofficial)**.
   Enter the account's email and password, then the one-time code Rivian texts (2FA). The vehicle must be delivered.
4. **What appears:** a device per vehicle (named after it) with a device tracker (its location, named after the
   vehicle), sensors for the battery, charging, doors and closures, odometer, software updates, **Destination** and
   **Destination ETA**, and more (a wallbox is a device of its own). Remote controls (locks, climate, covers) need a phone key paired over
   Bluetooth in the car; **sending a destination doesn't**, so skip **Set up a phone key** unless wanted for
   something else.
5. **The device id:** open the vehicle's device page (**Settings > Devices & services > Rivian (Unofficial) >** the
   vehicle). The last part of the page's address is the device id (32 hex characters,
   `/config/devices/device/<device id>`).
6. **Try it from Home Assistant first** (optional, sends to the car): **Developer tools > Actions**,
   `rivian.send_location`, pick the vehicle, set a location on the map, **Perform action**. The car's navigation
   should show it.

## Turn dry_run off

In the config directory's `voice/voice.yaml` (Settings on the web page, or the agent API):

```yaml
cars:
  dry_run: true                    # false sends for real
  vehicles:
    rivian: { provider: rivian, device_id: <the device id>, say: the Rivian, aliases: [the truck], drivers: [jordan] }
```

1. Add the vehicle with `dry_run: true` and check by text ("how long to …", then "send that to the Rivian"): the
   voice engine's log shows `car: DRY RUN, not calling rivian.send_location: '<place>' (<address>) to rivian`.
2. When the owner wants it live, set `dry_run: false` and save (it applies from the next turn, no restart). The first
   real send should be one the owner asks for, with the car's screen in view.
3. The Home Assistant user behind Homespeak's token must be an administrator, or able to control at least one of the
   vehicle's entities: the action checks that for calls made by a user.

`drivers:` are names for "my car" once speaker recognition (nightstand-voice #14) says who is talking; with one car
"my car" is always it. Another make (Tesla) is a module in `voice/cars/` and a line in `cars/providers.py`.
