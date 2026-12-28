# Deploying Homespeak

Homespeak runs as one container (`homespeak run`: the voice engine, the web page and the screen engine) on a host
on the same LAN as Home Assistant and the devices. This page uses `<host>`, `<home assistant>` and the like for the
house's own addresses; none of them belong in this repo.

## What's in the repo

- `deploy/Dockerfile`: two stages (the sleep sounds are built in the first). The runtime runs `homespeak run` as
  uid 10001, with `/config` and `/data` as volumes, `HOMESPEAK_*` set, and a healthcheck on the voice engine's
  `/healthz`.
- `.github/workflows/image.yml`: on every push to main, `pytest`, both agents' text evals from the replay cache with
  `--strict`, `homespeak check` on `config.example`, then a multi-arch image `ghcr.io/tasktask/homespeak:latest` and
  `:sha-<short>`.
- `deploy/compose.yaml`: a docker compose file. Read-only root, `tmpfs` `/tmp`, no capabilities,
  no-new-privileges. Host ports, the image tag and the directory for `config/` and `data/` come from the
  environment (`VOICE_PLAIN_HOST_PORT`, `VOICE_TLS_HOST_PORT`, `WEB_HOST_PORT`, `HOMESPEAK_TAG`, `HOMESPEAK_DIR`).

## The environment

Put these in an `.env` file beside `compose.yaml` (or whatever your container manager uses for a stack's
environment). Secrets only ever come from the environment or the web page's secrets store, never the config
directory or the image.

```
OPENROUTER_API_KEY=<secret>          # every model call
ELEVENLABS_API_KEY=<secret>          # speech to text and the default voice
HA_URL=http://<home assistant>:8123
HA_TOKEN=<secret>                    # a long-lived token for a Home Assistant user made for voice
DEVICE_TOKENS=<name=sha256,...>      # voice-server token NAME prints each device's entry
ADMIN_PASSWORD=<secret>              # the web page's login (user admin)
API_TOKENS=<name=sha256,...>         # optional: hashes of agents' API tokens (docs/config.md, decision D25)
FISH_AUDIO_API_KEY=<secret>          # optional: Fish Audio voices
TOMTOM_API_KEY=<secret>              # optional: travel times and route maps (decision D34)
MUSIC_ASSISTANT_URL=http://<host>:8095   # optional: music on Homespeak's own devices (decision D131)
MUSIC_ASSISTANT_TOKEN=<secret>       # a long-lived token from Music Assistant's settings (with MUSIC_ASSISTANT_URL)
FASTMAIL_CALDAV_USERNAME=<secret>    # optional: the calendar, over CalDAV
FASTMAIL_CALDAV_PASSWORD=<secret>
VOICE_PUBLIC_URL=http://<host>:8765  # how devices reach the plain port, for sound downloads
VOICE_TLS_HOSTS=<host name or address>   # names for the certificate made on first start (devices check them)
TZ=<your time zone>
HOMESPEAK_DIR=/srv/homespeak         # where config/ and data/ live on the host
HOMESPEAK_TAG=latest                 # or sha-<short> to pin an image
```

Core reaches out to GitHub once an hour, without a login, to read the firmware releases
(`api.github.com/repos/<repo>/releases` and the release files on `github.com`; [plans/firmware-updates.md](plans/firmware-updates.md)).
It keeps what it found in `data/firmware/` (`feed.json`, and `devices.json`: the firmware each device last ran). If
the host can't reach GitHub, the Devices page simply says nothing new about firmware. When someone approves an update
on the Devices page, core downloads that one image into `data/firmware/images/` (the last 5 are kept) and the
update's progress goes to `data/firmware/jobs.json`. The device fetches the image from the voice engine's own port
(8766, `/v1/firmware/<offer>.bin`, TLS only), so no new port or firewall rule is needed. Updates are off for every
device until turned on in its Firmware box.

The voice settings themselves (agents, devices, entities, calendars) are not environment: they are the config
directory, edited on the web page ([config.md](config.md)).

## First install

On the host:

1. `mkdir -p $HOMESPEAK_DIR/config $HOMESPEAK_DIR/data` and `chown -R 10001:10001` both.
2. The config: `homespeak init --out <dir>` (a copy of `config.example/`, a made-up house) or `homespeak import`
   from an older nightstand-voice setup; copy `<dir>` to `$HOMESPEAK_DIR/config`. Change rooms, devices and
   entities to the house's own, on the web page or in the files.
3. `docker compose up -d`. On first start the voice engine makes its TLS certificate in `data/voice/tls/` and logs
   its pin (`voice-server tls` inside the container prints it too). Keep that directory in the backup: a new
   certificate means a new pin on every device.
4. `docker compose exec homespeak homespeak check` loads the config as the voice engine would. Then
   `curl http://<host>:8765/healthz` should show `"ha": true`, the entity count and `tls.pin`.
5. Sign in at `https://<host>:8780/` (the browser warns once about the self-signed certificate; check its pin) and
   add the devices ([adding-a-device.md](adding-a-device.md)).

## Update

Pull the new image and recreate the container (`docker compose pull && docker compose up -d`). Roll back by setting
`HOMESPEAK_TAG=sha-<short>` to the previous image. Agents and devices are config: they change on the web page, with
no deploy at all.

## Moving screens from the old add-on

Screens are off until a screen file says `enabled: true` (D33). To move a screen from the old Home Assistant add-on:

1. Give the screen engine its own MQTT login (never a reused one): `MQTT_HOST`, `MQTT_PORT` (1883 if omitted),
   `MQTT_USERNAME` and `MQTT_PASSWORD` in the environment, `SCREENS_MQTT=on` (the broker alone starts nothing,
   D124), and `HA_SCREENS_TOKEN` for its Home Assistant token.
2. `homespeak import-screens --panels <add-on panels.yaml> --devices <panel_devices.yaml> --out <config>`
   writes `screens/<name>.yaml` with `enabled: false`. Passwords in `panel_devices.yaml` are not copied. An
   NSPanel model with no custom page is skipped. `homespeak check` then loads the voice config and every screen file.
3. Open the Screens page and compare the preview with the panel. The preview is the MIT firmware build; it does not
   talk to the panel.
4. In one step, remove the screen from the add-on's `panels.yaml` and set `enabled: true` here (the page, or
   `PUT api/screens/<name>/settings`). The two must not both publish.
5. Rollback: set `enabled: false` (or restore that screen's history entry) and put the panel back in the add-on's
   `panels.yaml`. The screen process stops publishing when the config reloads.

## Devices in Home Assistant (MQTT discovery)

Homespeak's devices show up in Home Assistant as one HA device each (D124, #75): Connected, Wi-Fi signal,
Firmware, Last restart and, for a screen, Page. The screen process publishes them; the devices never talk to the
broker.

1. A broker login of its own, `home-mqtt-homespeak`, with an ACL for these topics (Mosquitto syntax):

   ```
   user homespeak
   topic readwrite homespeak/#
   topic readwrite homeassistant/device/#
   topic write homeassistant/sensor/#
   topic read homeassistant/status
   ```

   `homeassistant/sensor/#` is only for clearing the retained discovery that protocol 1.0 firmware published for
   itself (`homeassistant/sensor/<panel>_<what>/config`); it can be narrowed to those panels' topics.
2. `MQTT_HOST`, `MQTT_USERNAME`, `MQTT_PASSWORD` (Settings, Advanced, or the environment) and `HA_MQTT=on` in the
   environment. Leave `SCREENS_MQTT` off unless a screen is on protocol 1.0. The screen process reads them when it
   starts.
3. Check: the log says `screen MQTT ... Home Assistant discovery`, and HA's MQTT integration lists a device per
   Homespeak device. Each entity is unavailable while Homespeak is down (`homespeak/status` is its last will);
   Connected says off while the device is unlinked.
4. A screen on protocol 2 that was a panel on protocol 1.0 takes over that panel's old entities, with their history
   and entity IDs, once its file names the panel (D127): `PUT api/screens/<name>/settings`
   `{"settings": {"ha_legacy_panel": "<panel>"}}`, the panel's MQTT name as HA has it (`nightstand_dev` for
   `sensor.nightstand_dev_firmware`). The publisher sends `{"migrate_discovery": true}` to the old
   `homeassistant/sensor/<panel>_<what>/config` topics it takes over, waits, publishes the device, and after 30 s
   clears those topics; HA logs the migration. Firmware moves at once; Illuminance and Backlight move when the screen
   first sends that reading (a second migration then); Last restart and Firmware update stay as they were. If its firmware still connects to the broker itself (an MQTT login in its
   setup portal), it publishes that discovery again: clear its MQTT settings first.

A protocol 2 screen's light sensor, backlight and live Wi-Fi signal come in its `sensor` message (#163, D142), from
the homespeak-hardware build that sends it: Illuminance (`sensor.<screen>_illuminance`, only a screen with a light
sensor) and Backlight (`sensor.<screen>_backlight`) appear on its device with the first reading. The publisher
holds small or quick changes (at most one change every 30 s per reading; lux 10 %, backlight a point, RSSI 3 dB,
anything after 5 min), so HA's recorder isn't filled by a flickering room. Same login, same topics: no ACL change.

### Alerts from Home Assistant by MQTT (#189, D130, D141)

With `HA_MQTT=on` the same client also subscribes to `homespeak/alert` and `homespeak/alert/clear` (inside the
`homespeak/#` that Homespeak's own login, `home-mqtt-homespeak`, may read). Home Assistant publishes an alert there
with `mqtt.publish` (its own login may write `#`): no API token and no rest_command. The payload is one JSON object
with the fields of a `POST /api/events` alert. With no `show` it is a banner (D130's form):

```yaml
action: mqtt.publish
data:
  topic: homespeak/alert
  qos: 1
  retain: false
  payload: >-
    {{ {"title": species ~ " · " ~ sci, "icon": "mdi:bird", "category": "birds",
        "source_label": "BirdNET", "dedupe": "birdnet-" ~ code,
        "to": {"screens": ["pi-60fbc6"]}} | to_json }}
```

Banner fields: `title` (required), `text`, `icon` (`mdi:...`), `category` (one word), `source_label`, `dedupe`,
`show_s` (5 to 60, default 15), `severity` (`info` default, or `normal`; never urgent), `to: {screens: [device IDs or
areas]}`.

**Text alerts (D141, #92).** `"show": "card"` makes it a text alert, as from the API: urgent takes over the screen
until Got it or expiry (and breaks quiet hours), normal for 60 s and then a chip, info a chip only. Its fields are the
banner's without `show_s`, with `severity` (`info`, `normal` default, or `urgent`), `expires_at` (ISO 8601 with its
offset, or epoch seconds) or `expires_s` (default 4 hours, at most 7 days), and `ack` (`required` by default for
urgent, else `optional`). Got it on any screen, or "got it" said to the voice device paired with a screen that shows
it, takes it down everywhere. A weather warning, from a script whose variables `headline`, `description`, `expires`
(ISO 8601 with its offset) and `key` the automation fills in:

```yaml
action: mqtt.publish
data:
  topic: homespeak/alert
  qos: 1
  retain: false
  payload: >-
    {{ {"show": "card", "severity": "urgent", "title": headline, "text": description[:500],
        "icon": "mdi:weather-windy", "category": "weather", "source_label": "National Weather Service",
        "expires_at": expires, "dedupe": "nws-" ~ key, "to": {"screens": "all"}} | to_json }}
```

and when it is over, take it down by its `dedupe` key:

```yaml
action: mqtt.publish
data:
  topic: homespeak/alert/clear
  qos: 1
  retain: false
  payload: '{{ {"dedupe": "nws-" ~ key} | to_json }}'
```

The clear takes `{"dedupe": "..."}` or the key alone, as `DELETE /api/events?dedupe=` does; a key with nothing up is
logged and ignored. A text alert to `"all"` goes to every screen, as on the API, and one offline gets it when it links
while it is up (a banner to all is D135's pick, below). In a screen's alert quiet hours (`alert_quiet`, D136) a normal
alert is only a chip there (D141).

Both kinds go through the voice engine's `parse_event` exactly as from the API, so dedupe, expiry, the strip's time
and the history are the same; the source line says "BirdNET, via Home Assistant (MQTT)". A message without `to` goes
to the screens in `MQTT_ALERT_TO` (comma separated, or `all`) or is dropped: it never goes to every screen unless
asked. Dropped with a log line (`MQTT alert on homespeak/alert dropped: ...`), never answered: a retained message (so
an alert can't come back on a reconnect), one over 4096 bytes, not a JSON object, an unknown field (a banner's
`expires_s`, say: add `"show": "card"`), a field `parse_event` refuses, or more than 30 alerts and clears in a
minute. Use `to_json` for the payload so a quote in a species name can't break the JSON.

**Every screen (D135), for a banner.** `"to": {"screens": "all"}` (or `"to": "all"`) sends a banner to every screen
that can show it now, without naming them:

- a screen with a file in `screens/` that is enabled;
- not in its alert quiet hours (`alert_quiet` in its file, the device page's **Quiet for alerts from** / **Until**, D136;
  they hold for a banner that names the screen too, so the bedroom screen shows none from 20:00 to 07:00);
- not a nightstand at night (a screen whose device or paired voice device has `quiet: always`, in voice.yaml's
  `night:`): it stays dark, as for the doorbell (D105);
- linked now: an offline screen is skipped, and doesn't get it when it links later;
- drawing banners: homespeak-hardware release build 38 (`firmware-38-1`, 17d59a4) or later, or a hello that says
  protocol 1.12 or `caps.banner`. Older firmware, or a local build, is skipped (it would show an info chip instead).

A dark room: the server can't see it, so a screen whose light sensor says the room is dark still gets the banner,
and its firmware neither draws it nor turns the backlight up for it (homespeak-hardware's README, "A banner"). A
banner never lights a dark room, and a screen that restarts in the dark stays dark. One log line counts it:
`MQTT alert <id> to all screens: delivered to 2 (office, pi-60fbc6); skipped 3 (quiet hours: nightstand_dev;
offline: kitchen; no banner: hall)`. The rate limit, size cap, retained-message rule and `dedupe` are the same as for named
screens.

```yaml
action: mqtt.publish
data:
  topic: homespeak/alert
  qos: 1
  retain: false
  payload: >-
    {{ {"title": species ~ " · " ~ sci, "icon": "mdi:bird", "category": "birds",
        "source_label": "BirdNET", "dedupe": "birdnet-" ~ code,
        "to": {"screens": "all"}} | to_json }}
```

## Behind a reverse proxy

The web page and the agent API can also be served by a LAN reverse proxy with a valid certificate (for example
`https://homespeak.example.lan`), proxying to `https://<host>:8780` (the backend's certificate is self-signed, so
the proxy must skip verifying it or pin it) and passing the `Host` header through. The voice ports 8765/8766 are
not proxied; devices keep `wss://<host>:8766` and the pin.

The app needs no proxy settings: the UI uses relative URLs, core checks neither `Host` nor `Origin` (changes need
the session's CSRF token instead, D27), and the session cookie is `Secure` when the request is HTTPS or
`X-Forwarded-Proto` is `https`, `HttpOnly`, `SameSite=Lax`. Wrong passwords are limited per client, taken from the
last `X-Forwarded-For` entry (the address the proxy saw), and in all; the sign-in log lines show that address. The
Talk page's replies stream as NDJSON (`X-Accel-Buffering: no`; the proxy must not buffer them). Agents use
`https://<proxy name>/api/...` with `Authorization: Bearer`; without a token or login the API answers 401.

## mDNS: the `_homespeak._tcp` advert

(Pairing, [screen-protocol-2-only.md](screen-protocol-2-only.md) step 1, decision D40.) The voice engine
advertises `_homespeak._tcp` (port 8766, TXT `v=1`, `pin=`, `name=`) with python-zeroconf, on by default.
Environment: `HOMESPEAK_MDNS` (`off` turns it off), `HOMESPEAK_MDNS_NAME` (default `Homespeak`),
`HOMESPEAK_MDNS_ADDRESS` (the IPv4 address(es) to put in the advert; default: the host's LAN addresses, leaving out
Docker bridges, VPNs and 100.64/10 overlays). The address advertised must be one the certificate names, since a
screen checks the name.

**With the compose file, the host advertises.** `deploy/compose.yaml` runs the container on Docker's bridge
network with published ports, and multicast doesn't cross that bridge (the voice engine logs `look like Docker
bridge addresses` when its own advert is on). So the host's own avahi-daemon advertises instead, and the stack
sets `HOMESPEAK_MDNS=off` (the engine logs `mdns: advert off`). On the host:

- `avahi-daemon` installed, with `allow-interfaces=<LAN interface>` in `/etc/avahi/avahi-daemon.conf` (no Docker
  bridge or VPN addresses in the advert);
- [`tools/homespeak-avahi.sh`](../tools/homespeak-avahi.sh) installed as `/usr/local/sbin/homespeak-avahi`; it reads
  the certificate on `127.0.0.1:8766` and writes `/etc/avahi/services/homespeak.service` (port 8766, `v=1`,
  `pin=<first 16 hex of the pin>`, `name=Homespeak`);
- a systemd timer that reruns it hourly (and a few minutes after boot), so the pin follows a certificate change by
  itself. After a certificate change, `sudo homespeak-avahi` makes it immediate.

The other way is host networking for the `homespeak` service (`network_mode: host`, the `ports:` dropped, the
advert back on with `HOMESPEAK_MDNS_ADDRESS=<host address>`); it gives up the container's network isolation. Devices
on another VLAN need the router to reflect mDNS. The general guide:
[adding-a-device.md](adding-a-device.md#network-requirements).
