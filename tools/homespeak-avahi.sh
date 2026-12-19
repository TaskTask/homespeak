#!/bin/sh
# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
# Advertise Homespeak on the LAN from the host's avahi-daemon, for a Homespeak container on a Docker bridge
# network (where its own advert can't leave the container: docs/adding-a-device.md#network-requirements).
#
# Writes /etc/avahi/services/homespeak.service: `_homespeak._tcp` on the wss:// port, with TXT v=1,
# pin=<first 16 hex of the SHA-256 of the certificate the server presents right now> and name=<the server's name>.
# The pin is read from the live server, so rerun this whenever the certificate changes (a new certificate means a
# new pin, and devices that find the server by the advert check it). Running it again with nothing changed does
# nothing; a systemd timer can run it regularly (docs/deploy.md#mdns-the-_homespeak_tcp-advert).
#
# Run as root on the host, with avahi-daemon installed:
#
#   tools/homespeak-avahi.sh [HOST:PORT] [NAME] [FILE]
#
#   HOST:PORT  where the server's wss:// port answers           (default 127.0.0.1:8766)
#   NAME       the server's name, as HOMESPEAK_MDNS_NAME sets it  (default Homespeak)
#   FILE       the service file to write                         (default /etc/avahi/services/homespeak.service)
#
# Needs only openssl and sh. It prints the pin it wrote; exits 1 if the server's certificate can't be read (the
# file is then left as it was).
set -eu

addr=${1:-127.0.0.1:8766}
name=${2:-Homespeak}
file=${3:-/etc/avahi/services/homespeak.service}
port=${addr##*:}

case $port in
    ''|*[!0-9]*) echo "homespeak-avahi: HOST:PORT needs a port number: $addr" >&2; exit 2 ;;
esac
case $name in
    ''|*[\<\>\&\"\']*) echo "homespeak-avahi: the name can't be empty or hold < > & or quotes" >&2; exit 2 ;;
esac

# The certificate the server presents, as its SHA-256 fingerprint (AB:CD:...), then the first 16 hex, lower case.
fingerprint=$(openssl s_client -connect "$addr" </dev/null 2>/dev/null \
    | openssl x509 -noout -fingerprint -sha256 2>/dev/null) || true
pin=$(printf '%s\n' "$fingerprint" | sed -n 's/^.*=//p' | tr -d ':' | tr 'A-F' 'a-f' | cut -c1-16)
if [ ${#pin} -ne 16 ]; then
    echo "homespeak-avahi: couldn't read the certificate from $addr; $file left as it was" >&2
    exit 1
fi

tmp=$(mktemp "${file}.XXXXXX")
trap 'rm -f "$tmp"' EXIT
cat >"$tmp" <<EOF
<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<!-- Written by homespeak-avahi.sh from the certificate on $addr. Rerun it when the certificate changes. -->
<service-group>
  <name>$name</name>
  <service>
    <type>_homespeak._tcp</type>
    <port>$port</port>
    <txt-record>v=1</txt-record>
    <txt-record>pin=$pin</txt-record>
    <txt-record>name=$name</txt-record>
  </service>
</service-group>
EOF
chmod 644 "$tmp"

if [ -f "$file" ] && cmp -s "$tmp" "$file"; then
    echo "homespeak-avahi: $file already up to date (pin $pin)"
    exit 0
fi
mv "$tmp" "$file"
trap - EXIT
# avahi-daemon notices a changed service file by itself; a reload makes it immediate.
if command -v avahi-daemon >/dev/null 2>&1; then
    avahi-daemon --reload 2>/dev/null || true
fi
echo "homespeak-avahi: wrote $file (port $port, pin $pin, name $name)"
