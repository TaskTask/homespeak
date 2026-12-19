# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The mDNS advert: Homespeak says where it is on the LAN as `_homespeak._tcp`, so a device can find it with only
Wi-Fi set up (docs/screen-protocol-2-only.md, step 1).

The service points at the wss:// port (8766) with TXT `v=1`, `pin=<first 16 hex of the certificate's SHA-256>` and
`name=<this server's name>`. The pin is the same certificate pin devices are given today; a device that finds the
server this way pins that certificate at pairing (trust on first use). A spoofed advert can't get a token from
Homespeak (that needs a person's approval on Homespeak's page), but a rogue server could pair a real device to
itself; the defence is that the device shows the server's short pin beside the code (firmware step 2) and the
Devices page shows Homespeak's own short pin, and the person compares the two.

Settings (environment): `HOMESPEAK_MDNS` (on by default; `off` turns it off), `HOMESPEAK_MDNS_NAME` (the instance
and `name=`; default "Homespeak"), `HOMESPEAK_MDNS_ADDRESS` (comma-separated IPv4 addresses to advertise; default
every non-loopback IPv4 address of the host the process sees). In a container on Docker's bridge network the
multicast never leaves the container: see docs/deploy.md for host networking or a host-side advert.

python-zeroconf (LGPL-2.1-or-later, used unmodified as a library) does the multicast, probing and goodbyes.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import socket
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

SERVICE = "_homespeak._tcp.local."
TXT_VERSION = "1"
DEFAULT_NAME = "Homespeak"


def _on(v: str | None, default: bool = True) -> bool:
    if v is None or not v.strip():
        return default
    return v.strip().lower() not in ("0", "off", "false", "no")


def short_pin(pin: str) -> str:
    """The first 16 hex digits of the certificate pin, lower case (the pin may come with colons)."""
    return pin.replace(":", "").strip().lower()[:16]


def txt(pin: str, name: str) -> dict[str, str]:
    return {"v": TXT_VERSION, "pin": short_pin(pin), "name": name}


@dataclass
class MdnsSettings:
    enabled: bool = True
    name: str = DEFAULT_NAME
    addresses: list[str] = field(default_factory=list)    # empty: the host's own

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "MdnsSettings":
        env = os.environ if env is None else env
        name = " ".join((env.get("HOMESPEAK_MDNS_NAME") or DEFAULT_NAME).split())[:63] or DEFAULT_NAME
        addrs = []
        for a in (env.get("HOMESPEAK_MDNS_ADDRESS") or "").split(","):
            a = a.strip()
            if not a:
                continue
            try:
                addrs.append(str(ipaddress.IPv4Address(a)))
            except ValueError:
                log.warning("mdns: HOMESPEAK_MDNS_ADDRESS: %r is not an IPv4 address; ignored", a)
        return cls(enabled=_on(env.get("HOMESPEAK_MDNS")), name=name, addresses=addrs)


# Interfaces a device on the LAN can't reach: container bridges, VPNs and overlays.
VIRTUAL_PREFIXES = ("docker", "br-", "veth", "virbr", "cni", "flannel", "tailscale", "zt", "wg", "tun", "tap")
CGNAT = ipaddress.IPv4Network("100.64.0.0/10")       # Tailscale and other overlays


def local_addresses(adapters: Any = None) -> list[str]:
    """The host's LAN IPv4 addresses: not loopback, link-local, container bridges, VPNs or overlays (by interface
    name, and the 100.64/10 range). If that leaves none, every non-loopback address."""
    if adapters is None:
        import ifaddr
        adapters = ifaddr.get_adapters()
    lan, other = [], []
    for adapter in adapters:
        name = str(getattr(adapter, "nice_name", "") or getattr(adapter, "name", "")).lower()
        for ip in adapter.ips:
            if not isinstance(ip.ip, str):
                continue
            a = ipaddress.IPv4Address(ip.ip)
            if a.is_loopback or a.is_link_local:
                continue
            (other if name.startswith(VIRTUAL_PREFIXES) or a in CGNAT else lan).append(str(a))
    return list(dict.fromkeys(lan or other))


def looks_like_docker_bridge(addresses: list[str]) -> bool:
    """True when every address is in Docker's default bridge ranges (172.16.0.0/12): the advert then only reaches
    the container's own network."""
    nets = [ipaddress.IPv4Network("172.16.0.0/12")]
    return bool(addresses) and all(any(ipaddress.IPv4Address(a) in n for n in nets) for a in addresses)


class Advert:
    """One registered `_homespeak._tcp` service. start() and stop() never raise: a host with no multicast still
    serves devices that have the URL typed in."""

    def __init__(self, settings: MdnsSettings, port: int, pin: str):
        self.settings = settings
        self.port = port
        self.pin = pin
        self.addresses: list[str] = []
        self._zc: Any = None
        self._info: Any = None

    def service_info(self):
        from zeroconf import ServiceInfo
        host = socket.gethostname().split(".")[0].lower() or "homespeak"
        return ServiceInfo(
            SERVICE, f"{self.settings.name}.{SERVICE}",
            addresses=[socket.inet_aton(a) for a in self.addresses],
            port=self.port, properties=txt(self.pin, self.settings.name), server=f"{host}.local.")

    async def start(self) -> bool:
        if not self.settings.enabled:
            log.info("mdns: advert off (HOMESPEAK_MDNS)")
            return False
        if not self.pin:
            log.info("mdns: no advert without TLS (the advert carries the certificate pin)")
            return False
        try:
            from zeroconf.asyncio import AsyncZeroconf
        except ImportError:
            log.warning("mdns: python-zeroconf isn't installed; no advert")
            return False
        try:
            self.addresses = self.settings.addresses or local_addresses()
            if not self.addresses:
                log.warning("mdns: no IPv4 address to advertise; no advert")
                return False
            self._info = self.service_info()
            self._zc = AsyncZeroconf()
            await self._zc.async_register_service(self._info, allow_name_change=True)
        except Exception as e:  # noqa: BLE001 - never stop the voice engine over the advert
            log.warning("mdns: couldn't advertise %s: %s", SERVICE, e)
            await self.stop()
            return False
        log.info("mdns: advertising %r as %s on %s port %d (pin %s)", self.settings.name, SERVICE,
                 ", ".join(self.addresses), self.port, short_pin(self.pin))
        if looks_like_docker_bridge(self.addresses):
            log.warning("mdns: %s look like Docker bridge addresses: the advert won't reach the LAN. Use host "
                        "networking, or advertise from the host (docs/deploy.md)", ", ".join(self.addresses))
        return True

    async def stop(self) -> None:
        zc, info = self._zc, self._info
        self._zc = self._info = None
        if zc is None:
            return
        try:
            if info is not None:
                await zc.async_unregister_service(info)
            await zc.async_close()
        except Exception as e:  # noqa: BLE001
            log.debug("mdns: stop: %s", e)


def avahi_service_xml(name: str, port: int, pin: str) -> str:
    """The same advert as an avahi service file (/etc/avahi/services/homespeak.service), for a host that runs the
    container on a bridge network and advertises from avahi instead."""
    from xml.sax.saxutils import escape
    records = "".join(f"\n    <txt-record>{escape(f'{k}={v}')}</txt-record>" for k, v in txt(pin, name).items())
    return (f"""<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name>{escape(name)}</name>
  <service>
    <type>_homespeak._tcp</type>
    <port>{int(port)}</port>{records}
  </service>
</service-group>
""")
