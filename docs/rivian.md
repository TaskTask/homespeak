# Send to a car: the Rivian

"Send that to the Rivian" (`send_to_car`) sends a destination to the car's navigation through **Rivian's own API,
directly from Homespeak** (decision D49), with **the car's own login, sealed in the secrets store**. It never goes
through Home Assistant (D42: no real per-user permissions there, and integration tokens kept unencrypted); the
earlier path through the unofficial Home Assistant integration is gone from the code.

**Each car's `dry_run` is on until the owner turns it off for that car.** With it on, nothing reaches the car and no
login is needed: the tool logs what it would send and the agent says it's in test mode. Nothing is sent to a car
without the owner's say, and the first real send is his.

## What is built, and what is not yet tried

| Part | State |
|---|---|
| The Rivian client (`voice/cars/rivian.py`): sign-in with two-factor, the account's vehicles, the send | Built; tested on recorded fixtures only (`tests/fixtures/rivian.json`). **Never run against Rivian.** |
| Sealed per-car logins (`voice/cars/login.py`) | Built and tested |
| The page's sign-in API (`/api/settings/cars`, `core/integrations_api.py`) | Built and tested; **no page for it yet** (it comes with the web-page work, #2/#3) |
| The owner's sign-in (email, password, then Rivian's code) and the first real send | The owner's, not done |

Rivian publishes no API. The operations used are the ones the Rivian app uses, as the open-source
[bretterer/rivian-python-client](https://github.com/bretterer/rivian-python-client) (MIT, the client under the Home
Assistant integration) knows them, read Dec 21 2026; no code was taken from it. They can change without notice: a
sign-in that no longer matches says so on the page ("The maker's sign-in has changed"), and a send that fails is
said as such.

## How it talks to Rivian

All calls are POSTs to Rivian's GraphQL gateway, `https://rivian.com/api/gql/gateway/graphql`, with the Rivian app's
headers.

| Step | Operation | What Homespeak keeps |
|---|---|---|
| Sign-in 1 | `CreateCSRFToken` (skipped if Rivian no longer has it) | a CSRF token and an app session |
| Sign-in 2 | `Login` (email, password) → `otpToken` when the account has two-factor | the `otpToken`, in memory for 10 minutes |
| Sign-in 3 | `loginWithOTP` (or the newer `loginWithOTPV2`) with Rivian's code | the user session token |
| Sign-in 4 | `getUserInfo` | each vehicle's id, name and model (no VIN) |
| Send | `parseAndShareLocationToVehicle` (`str`: `"lat,lon"`, `vehicleId`, `requiresWakeup: true`) | nothing; `publishResponse.result` 0 is accepted |

The email and password are used once and never stored, logged or shown back. The coordinates sent are those of the
place the tool found and said aloud (the latest route's, or a place named, found the way travel finds one), as text
Rivian parses as coordinates rather than a place to search, so the car gets the place that was named. The car
starts navigating there, or adds it as a stop if it is already navigating. Only the signed-in account is needed,
not a phone key paired over Bluetooth, and the login is used for nothing but sending a destination: never unlock,
climate or anything else.

What a failed send says: no login, or Rivian no longer takes it (`UNAUTHENTICATED`) → "isn't connected right now"
(sign in again); several vehicles and none chosen → the same; Rivian refused it (a non-zero result, a bad-input
error) → "didn't accept the destination"; no answer, a timeout, a server error or a rate limit → "couldn't send it
right now". The voice engine's log has the kind and Rivian's error code, never a token or a coordinate.

## The login, sealed

Each car's login is `CAR_LOGIN_<CAR>` in `data/secrets.yaml` (`CAR_LOGIN_RIVIAN` for a car keyed `rivian`), as
AES-256-GCM ciphertext with the car's name bound into it (one car's login can't be pasted in as another's). The key
is `HOMESPEAK_SECRETS_KEY` from the server's environment (32 bytes, URL-safe base64:
`python -c "import os,base64;print(base64.urlsafe_b64encode(os.urandom(32)).decode())"`), or else `data/secrets.key`
(0600), made by core at the first car sign-in. With the key file beside the store, sealing protects against the
store getting out on its own (a copy of `secrets.yaml`, a process's environment), not against someone holding the
whole data directory; the environment key covers that too. Changing or losing the key means signing the car in again.

Only core writes a login (the sign-in on the page). The voice engine reads the store file at each send, so a new
sign-in counts at once, with no restart; car logins are never put in a process's environment, and the page's
secrets list doesn't show them.

## Sign in (the owner)

Until the page has a form for it, the sign-in is the page's API, signed in on the page or with a whole-API token
(D137; a scoped token can't reach it):

1. Add the car to `voice/voice.yaml` (below), with `dry_run` on (the default), and reload.
2. `POST /api/settings/cars/rivian/sign-in` with `{"email": …, "password": …}`. With two-factor it answers
   `{"code_needed": true}` and Rivian sends a code.
3. `POST /api/settings/cars/rivian/code` with `{"code": …}`. The answer lists the account's vehicles; with one, it
   is chosen.
4. With several: `PUT /api/settings/cars/rivian/vehicle` with `{"vehicle": "<id>"}`, or set `vehicle:` on the car.
5. `GET /api/settings/cars` shows each car: signed in or not, since when, its vehicles, and its dry run.
   `DELETE /api/settings/cars/rivian/sign-in` forgets the login.

Five sign-ins per car per 15 minutes; Rivian also locks an account after repeated failures. The open-source
client's README advises a separate account for unofficial use (it warns an account can be locked): in the Rivian app, invite a new driver (for example `you+homespeak@…`) to the
vehicle, accept it, sign in to the Rivian app once with it, and turn on two-factor for it. The main account also
works.

## Turn dry_run off (the owner)

In the config directory's `voice/voice.yaml` (Settings on the web page, or the agent API):

```yaml
cars:
  vehicles:
    rivian: { provider: rivian, say: the Rivian, aliases: [the truck], drivers: [jordan],
              dry_run: true }              # false sends for real, for this car only
```

1. Check by text with `dry_run` on ("how long to …", then "send that to the Rivian"): the voice engine's log shows
   `car: DRY RUN, not sending '<place>' (<address>) to rivian (rivian.send_location, …)`.
2. Sign the car in (above), then set its `dry_run: false` and save (it applies after a reload). The first real send
   should be one the owner asks for, with the car's screen in view.

`cars: dry_run: true` keeps every car in dry run, whatever each says. A `device_id:` left from the Home Assistant
path is ignored. `drivers:` are names for "my car" once speaker recognition says who is talking; with one car "my
car" is always it. Another make (Tesla) is a module in `voice/cars/` with `send`, `sign_in` and `confirm`, and a
line in `cars/providers.py`.
