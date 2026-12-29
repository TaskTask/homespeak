# Adding a device

How a voice satellite or a screen joins Homespeak: it finds the server on the network by itself, shows a 6-digit
code, and someone signed in to Homespeak approves it on the Devices page. Nothing secret is typed into the device.
This page is for whoever runs Homespeak; the wire protocol is in [protocol.md](protocol.md#pairing), and the
device's own steps are in its firmware's documentation.

## How it works

1. **Discovery.** Homespeak advertises itself over mDNS (Bonjour/Zeroconf) as `_homespeak._tcp`: the secure
   device port (8766 by default) and three TXT values, `v=1`, `name=` (the server's name) and `pin=` (the first
   16 hex digits of the SHA-256 of the server's TLS certificate). Once the device is on Wi-Fi, it looks for that
   advert.
2. **Pinning.** The device connects to the address in the advert, checks that the certificate the server presents
   matches the advert's `pin`, and from then on talks only to that certificate. This is trust on first use: step 4
   is where a person confirms it is the right server.
3. **A code.** The device opens the pairing link (`wss://…/v1/pair`, always encrypted), says what it is (voice,
   display or both, a suggested name, its hardware id) and gets back a 6-digit code and the server's short pin,
   which it shows on its screen (a device with no screen has its own way, such as reading them out).
4. **Approval.** Someone signed in to Homespeak's web page sees the request on the Devices page, checks that the
   code and the pin match what the device shows, and approves it. The device receives its own token, keeps it, and
   from then on connects like any other device.

Nobody else can approve: API tokens can't reach pairing, whatever their scope. A request not approved within
10 minutes expires, and the device has to ask again.

## Network requirements

mDNS only works within one multicast domain (one network segment, or VLAN). The advert has to reach the network
the device is on.

- **Same network.** If the server and the devices share one network, nothing else is needed.
- **Devices on another VLAN or subnet.** The router or access points need an **mDNS reflector** (often called
  "mDNS", "Bonjour gateway" or "multicast DNS reflection") between the server's network and the devices' network.
  The devices also need to reach the server's port 8766 directly (ordinary unicast; most setups that let a screen
  reach the server today already allow it).
- **Homespeak in a Docker container on a bridge network** (the default compose file). Multicast does not leave a
  bridge network, so the container's own advert never reaches the LAN. Two ways round it:
  1. **Advertise from the host** (recommended; keeps the container's network isolated). Install `avahi-daemon` on
     the host, set `HOMESPEAK_MDNS=off` for the container so only the host advertises, and run
     [`tools/homespeak-avahi.sh`](../tools/homespeak-avahi.sh) as root on the host. It reads the certificate the
     server presents (on `127.0.0.1:8766` by default), writes `/etc/avahi/services/homespeak.service` with the
     right pin, and reloads avahi:

     ```sh
     sudo tools/homespeak-avahi.sh                      # 127.0.0.1:8766, name "Homespeak"
     sudo tools/homespeak-avahi.sh 127.0.0.1:8766 "Upstairs Homespeak"
     ```

     The pin in that file must match the server's certificate. **Rerun the script whenever the certificate
     changes** (for example if the data directory's `tls/` folder is lost and a new certificate is made), or run it
     from a systemd timer; it does nothing when the file is already right. In `/etc/avahi/avahi-daemon.conf`,
     setting `allow-interfaces=` to the LAN interface keeps Docker bridge and VPN addresses out of the advert.
     `homespeak mdns-avahi` inside the container prints the same file from the certificate on disk.
  2. **Host networking** (`network_mode: host` for the service, its `ports:` removed). The container's own advert
     then goes out on the LAN; set `HOMESPEAK_MDNS_ADDRESS` to the address the certificate names if the host has
     several.
- **Name and on/off.** `HOMESPEAK_MDNS_NAME` sets the name in the advert (default `Homespeak`; with the avahi file,
  pass the same name to the script). `HOMESPEAK_MDNS=off` turns the server's own advert off.

**Checking the advert.** From a computer on the devices' network: `avahi-browse -rt _homespeak._tcp` (Linux) or
`dns-sd -B _homespeak._tcp` (macOS) should list the server, port 8766 and `pin=`. `python tools/pair_test.py
--discover` (needs `aiohttp` and `zeroconf`) goes further and pairs as a pretend device (see "Trying it without a
device" below).

**When discovery can't work.** A device whose firmware offers it can still be given the server's address by hand
(usually under an "Advanced" setting): `wss://<server>:8766` and the full certificate pin. Pairing then goes on
exactly as below.

## Pairing a device, step by step

1. Put the device on Wi-Fi and start pairing on it (see its firmware's documentation). After a few seconds it
   shows a 6-digit code and a 16-character server pin.
2. Sign in to Homespeak's web page and open **Devices**. A banner at the top says "A new nightstand wants to
   join" (or "screen" or "voice device", from what the device asks for) with its code. If several devices are
   waiting, each has its own line.
3. Press **Add nightstand…**. The dialog shows the code and this server's pin. **Compare both** with what the
   device shows; both must match. A different code means it is a different device's request. A different pin means
   the device found some other server, so **don't add it**: press **Not now**, and check which server is
   advertising on that network.
4. Give it a **Name** (such as "Guest room nightstand") and a **Room**. What it may connect as (voice, screen or
   both) comes from the request; a new screen starts as not run by Homespeak until you switch it over.
   You never type a device ID: the device's ID comes from its hardware (for example `nightstand-d1b804`, or
   `satellite1-d1b804` for a Satellite1); it
   shows under **Replacing a broken one?**, folded.
   **Replacing a broken one?** → **Use it as**: an existing device, to put this hardware in its place (or to give
   it the voice or screen it hasn't got yet). It keeps that device's pages and settings; leave Room empty to keep
   its room. If this hardware already is a device (pairing it again), that device is picked for you and the
   section is open.
5. Press **Add nightstand**. The device receives its token and connects within a few seconds; it then shows up as
   connected on the Devices page.

If other paired hardware already is that device's voice or screen, the dialog says so and offers **Replace it and
add**: that revokes the other hardware's token (it disconnects) before the new one is paired. A device set up
with a typed-in token (`DEVICE_TOKENS`, below) can't be replaced this way; remove its entry first.

Pressing **Not now** ends the request; the device is told and can try again.

### A Satellite1

A Satellite1 has no screen: it **says** its code through its speaker ("Homespeak pairing code: 1 2 3 4 5 6"), and
the banner reads "A new Satellite1 wants to join". Hold its Action button for a second to hear the code again. It
has Homespeak's certificate pin built into its firmware, so it can only pair with that server; the pin on the
page is still worth a look. Its firmware and steps are in [esphome/README.md](../esphome/README.md).

## Revoking a device

Open the device on the Devices page. Its editor lists **Paired tokens** (hardware id, what it is used for, when it
was paired and last used), each with **Revoke**. Revoking disconnects the device at once and it can't reconnect
until it is paired again. Removing the device from Homespeak revokes its tokens too, and so does pairing the same
hardware again (the old token is replaced). Turning a device's voice or display off doesn't: turn it on again and the
device connects with the token it has (while it is off, it can't connect). Moving its voice or screen to another
device keeps the token too; pairing other hardware onto the device's voice or screen revokes the old one's (D143).

## Devices with typed-in tokens (`DEVICE_TOKENS`)

Devices set up before pairing existed, with a token typed into the firmware and its hash in the `DEVICE_TOKENS`
environment variable, keep working unchanged: both kinds of token are accepted side by side. They don't appear
under Paired tokens; to retire one, remove its entry from `DEVICE_TOKENS`. A device can move to pairing at any time
by pairing it under a new device name, then removing the old entry.

One development-only note: a server run with `server.allow_open` (no device tokens at all) accepts any device only
until the first device is paired; from then on every device needs a token.

## Trying it without a device

[`tools/pair_test.py`](../tools/pair_test.py) acts as a device that pairs, end to end:

```sh
python tools/pair_test.py --discover                         # find the server over mDNS, then ask to pair
python tools/pair_test.py --url wss://<server>:8766 --pin <pin> --kind display --name "Test panel" --connect
```

It prints the code to look for on the Devices page and, after approval (and with `--connect`), connects with the
new token. Revoke and remove the test device afterwards.
