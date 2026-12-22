# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Finding Homespeak and pairing the laptop client with a code (#38), the way the firmware does
(docs/protocol.md#pairing, docs/adding-a-device.md):

1. find the server: browse mDNS for `_homespeak._tcp` (TXT `v=1`, `name`, `pin`), or take a typed-in address when
   the advert is off or doesn't reach this network (`--server homespeak.lan`, port 8766 by default);
2. read the server's certificate and pin it (trust on first use). With an advert, the certificate must match the
   advert's short pin; a typed-in `--tls-pin` (short or full) must match too;
3. open `/v1/pair` over wss:// with that pin, say `hello` with this machine's hardware id, and show the 6-digit code
   beside the server's short pin. Someone approves it on Homespeak's Devices page, after checking the code and that
   the page shows the same pin;
4. keep the token, the server and the pin in the config file (mode 600) and connect as the hardware id.

The hardware id comes from the machine (its MAC address, or the OS's machine id), never from the command line or the
config: it is the device's permanent name on Homespeak (D46)."""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

log = logging.getLogger("laptop")

SERVICE = "_homespeak._tcp.local."
DEFAULT_PORT = 8766
HW_PREFIX = "laptop"
SHORT_PIN_RE = re.compile(r"^[0-9a-f]{16}$")
CLOSE_REASONS = {4010: "rejected on the Devices page", 4011: "not approved in time (or this machine asked again)",
                 4001: "the server speaks another protocol version; update voice-laptop",
                 4002: "the server wanted hello first", 4003: "the server refused a field of the hello",
                 4029: "too many devices are waiting to pair; try again later"}


class PairError(Exception):
    """Pairing didn't finish; the message says why, for the person at the laptop."""


# ---------------------------------------------------------------------------------------------- the hardware id
def _machine_id() -> str:
    """The OS's own stable machine id, when the MAC address can't be read."""
    for p in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            s = Path(p).read_text().strip()
            if s:
                return s
        except OSError:
            pass
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as k:
                return str(winreg.QueryValueEx(k, "MachineGuid")[0])
        except OSError:
            pass
    try:
        import subprocess
        out = subprocess.run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], capture_output=True, text=True,
                             timeout=5).stdout
        m = re.search(r'"IOPlatformUUID" = "([0-9A-Fa-f-]+)"', out)
        if m:
            return m.group(1)
    except Exception:  # noqa: BLE001 - not a Mac, or no ioreg
        pass
    return ""


def hardware_id(node: int | None = None, machine_id: str | None = None) -> str:
    """`laptop-` and six hex digits from this machine: the last three bytes of its MAC address, as the firmware's
    `nightstand-aabbcc`, or (when Python can only make up a random MAC) of the SHA-256 of the OS's machine id."""
    node = uuid.getnode() if node is None else node
    if not node >> 40 & 0x01:                       # a real MAC (uuid.getnode sets the multicast bit on a random one)
        return f"{HW_PREFIX}-{node & 0xFFFFFF:06x}"
    mid = _machine_id() if machine_id is None else machine_id
    if not mid:
        raise PairError("can't read this machine's MAC address or machine id, so it has no hardware id to pair as")
    return f"{HW_PREFIX}-{hashlib.sha256(mid.strip().lower().encode()).hexdigest()[-6:]}"


# ---------------------------------------------------------------------------------------------- finding the server
@dataclass
class Found:
    """A Homespeak server: from its mDNS advert, or typed in (`pin` is then empty or what was typed)."""
    name: str
    host: str
    port: int
    pin: str = ""                 # the advert's short pin (16 hex), or a typed-in short or full pin

    @property
    def server(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"wss://{host}:{self.port}"


def short_pin(pin: str) -> str:
    return pin.replace(":", "").strip().lower()[:16]


def pretty_short(pin: str) -> str:
    """`abcd ef01 2345 6789`: easier to compare with the Devices page."""
    s = short_pin(pin)
    return " ".join(s[i:i + 4] for i in range(0, len(s), 4))


def printable(s: Any, limit: int = 200) -> str:
    """Server-supplied text, safe for a terminal: no control characters (no escape sequences)."""
    return "".join(c for c in str(s or "") if c.isprintable())[:limit]


def pretty_code(code: str) -> str:
    return f"{code[:3]} {code[3:]}" if len(code) == 6 else code


def from_service(name: str, txt: dict[bytes | str, bytes | str | None], addresses: list[str], port: int) -> Found | None:
    """A resolved `_homespeak._tcp` service as a Found, or None if it isn't a version-1 Homespeak advert."""
    def s(v: Any) -> str:
        return v.decode(errors="replace") if isinstance(v, bytes) else str(v or "")
    t = {s(k).lower(): s(v) for k, v in (txt or {}).items()}
    if t.get("v") != "1" or not SHORT_PIN_RE.match(t.get("pin", "").lower()) or not 0 < int(port or 0) < 65536:
        return None
    v4 = [a for a in addresses if _is_v4(a)]
    if not v4:
        return None
    label = " ".join("".join(c for c in (t.get("name") or name.split(".")[0]) if c.isprintable()).split())[:63]
    return Found(name=label or "Homespeak", host=v4[0], port=int(port), pin=t["pin"].lower())


def _is_v4(a: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(a), ipaddress.IPv4Address)
    except ValueError:
        return False


async def browse(seconds: float = 3.0) -> list[Found]:
    """The Homespeak servers advertising on this network, by name. Empty when none answer within `seconds`
    (the advert is off, or multicast doesn't cross from the server's network to this one)."""
    from zeroconf import ServiceStateChange
    from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

    names: set[str] = set()

    def changed(zeroconf: Any, service_type: str, name: str, state_change: Any) -> None:
        if state_change in (ServiceStateChange.Added, ServiceStateChange.Updated):
            names.add(name)

    azc = AsyncZeroconf()
    browser = AsyncServiceBrowser(azc.zeroconf, [SERVICE], handlers=[changed])
    found: dict[tuple[str, int], Found] = {}
    try:
        await asyncio.sleep(seconds)
        for name in sorted(names):
            info = AsyncServiceInfo(SERVICE, name)
            if not await info.async_request(azc.zeroconf, 2000):
                continue
            f = from_service(name, info.properties, info.parsed_addresses(), info.port or 0)
            if f is not None:
                found.setdefault((f.host, f.port), f)
    finally:
        await browser.async_cancel()
        await azc.async_close()
    return sorted(found.values(), key=lambda f: (f.name.lower(), f.host))


def manual(address: str, pin: str | None = None) -> Found:
    """A typed-in server: `host`, `host:port` or `wss://host[:port]` (port 8766 when left out). Pairing is over
    wss:// only, so ws:// is refused. `pin`, if given, is the server's short (16 hex) or full (64 hex) pin."""
    a = (address or "").strip().rstrip("/")
    if not a:
        raise PairError("no server address")
    if "://" not in a:
        a = "wss://" + a
    u = urlsplit(a)
    if u.scheme != "wss":
        raise PairError(f"pairing is over wss:// only, not {u.scheme}:// (the token comes back on the link)")
    if not u.hostname or u.path not in ("", "/") or u.query:
        raise PairError(f"{address!r} isn't a server address: use host, host:port or wss://host:port")
    try:
        port = u.port or DEFAULT_PORT
    except ValueError:
        raise PairError(f"{address!r}: bad port") from None
    return Found(name=u.hostname, host=u.hostname, port=port, pin=given_pin(pin))


def given_pin(pin: str | None) -> str:
    """A pin the person typed: short (16 hex) or full (64 hex), colons allowed; "" for none."""
    if not pin:
        return ""
    p = pin.replace(":", "").replace(" ", "").strip().lower()
    if p.startswith("sha256"):
        p = p[6:]
    if not re.fullmatch(r"[0-9a-f]{16}|[0-9a-f]{64}", p):
        raise PairError("--tls-pin must be the server's short pin (16 hex digits) or its full pin (64)")
    return p


def pin_matches(full: str, expected: str) -> bool:
    """Whether a certificate with SHA-256 `full` is the one `expected` names (a short or a full pin; empty: any)."""
    full = full.lower()
    exp = expected.replace(":", "").strip().lower()
    return not exp or (full == exp if len(exp) == 64 else full.startswith(exp))


async def read_pin(host: str, port: int, timeout: float = 5.0) -> str:
    """The SHA-256 (hex) of the certificate the server shows. No CA or name check: this is the trust-on-first-use
    step, and the caller compares the result with the advert's (or a typed-in) pin before trusting it."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(host, port, ssl=ctx, server_hostname=None), timeout)
    except (OSError, asyncio.TimeoutError, ssl.SSLError) as e:
        raise PairError(f"can't reach wss://{host}:{port} ({e or type(e).__name__})") from None
    try:
        der = w.get_extra_info("ssl_object").getpeercert(binary_form=True)
    finally:
        w.close()
        try:
            await w.wait_closed()
        except (OSError, ssl.SSLError):
            pass
    if not der:
        raise PairError(f"wss://{host}:{port} showed no certificate")
    return hashlib.sha256(der).hexdigest()


# ---------------------------------------------------------------------------------------------- the pair link
@dataclass
class Paired:
    token: str
    device: str                   # the logical device on Homespeak
    name: str                     # the name to connect as (/v1/device?name=): the hardware id
    pin: str                      # the full certificate pin
    server: str                   # wss://host:port


def hello(hw: str, name: str, fw: str) -> dict[str, Any]:
    from .. import protocol
    return {"t": "hello", "proto": protocol.PROTO, "hw": hw, "kind": "voice", "fw": fw, "name": name[:40],
            "model": "laptop"}


def check_ok(m: dict[str, Any], hw: str, pin: str) -> None:
    """Refuse a pair.ok that isn't for this hardware, or names another certificate than the link's (a device may
    refuse one whose voice isn't its hw: docs/protocol.md)."""
    if not isinstance(m.get("token"), str) or not m["token"]:
        raise PairError("the server's pair.ok has no token")
    if m.get("voice") != hw:
        raise PairError(f"the server paired a voice slot named {m.get('voice')!r}, not this machine's {hw!r}; "
                        "pair it as a voice device on the Devices page")
    if m.get("pin") and str(m["pin"]).replace(":", "").lower() != pin:
        raise PairError("the server's pair.ok names another certificate than the one on this link")


async def pair(server: Found, hw: str, name: str, fw: str, pin: str,
               on_code: Callable[[str, str, int], None]) -> Paired:
    """Pair over `/v1/pair` on the pinned certificate `pin`. `on_code(code, short_pin, expires_in)` is called once
    the server gives a code. Returns the token, or raises PairError (rejected, expired, refused, gone)."""
    import aiohttp

    from .. import protocol
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=aiohttp.Fingerprint(bytes.fromhex(pin)))) \
            as http:
        try:
            ws = await http.ws_connect(f"{server.server}/v1/pair", heartbeat=None, max_msg_size=1 << 16)
        except aiohttp.ServerFingerprintMismatch:
            raise PairError("the server's certificate changed between reading it and pairing; try again") from None
        except aiohttp.WSServerHandshakeError as e:
            why = {403: "the server only pairs over wss://", 404: "pairing is off on this server",
                   429: "too many pairing attempts from this address; wait a few minutes"}.get(e.status)
            raise PairError(why or f"the server refused the pair link (HTTP {e.status})") from None
        except (aiohttp.ClientError, OSError) as e:
            raise PairError(f"can't reach {server.server} ({e})") from None
        async with ws:
            await ws.send_str(json.dumps(hello(hw, name, fw)))
            got_code = False
            while True:
                m = await ws.receive()
                if m.type != aiohttp.WSMsgType.TEXT:
                    code = ws.close_code or 0
                    raise PairError(f"the server closed the pair link: {CLOSE_REASONS.get(code, code or m.type)}")
                try:
                    msg = protocol.parse(m.data)
                except protocol.ProtocolError:
                    continue
                t = msg.get("t")
                if t == "ping":
                    await ws.send_str(protocol.msg("pong"))
                elif t == "pair.code":
                    code = str(msg.get("code") or "")
                    if not re.fullmatch(r"[0-9]{6}", code):
                        raise PairError("the server's pairing code isn't 6 digits")
                    if msg.get("pin") and short_pin(str(msg["pin"])) != short_pin(pin):
                        raise PairError("the server names another certificate than the one on this link")
                    got_code = True
                    on_code(code, short_pin(pin), int(msg.get("expires_in") or 600))
                elif t == "pair.ok":
                    if not got_code:      # nobody could have approved a request with no code yet
                        raise PairError("the server sent a token before any code; not pairing")
                    check_ok(msg, hw, pin)
                    return Paired(token=msg["token"], device=printable(msg.get("device"), 64) or hw, name=hw, pin=pin,
                                  server=server.server)
                elif t == "pair.rejected":
                    raise PairError("rejected on the Devices page")
                elif t == "pair.expired":
                    raise PairError("not approved within 10 minutes (or this machine asked again); try again")
                elif t == "pair.refused":
                    raise PairError(f"the server refused: {printable(msg.get('reason')) or '?'}")


# ---------------------------------------------------------------------------------------------- keeping the token
def _toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return json.dumps(str(v))          # a JSON string is a valid TOML basic string


def save(path: Path, paired: Paired) -> None:
    """Write the server, pin, name and token into the config file (made mode 600, written atomically), keeping its
    other keys. The token is a secret: the file is the laptop's keychain (#38)."""
    import tomllib
    path = Path(path)
    data: dict[str, Any] = {}
    if path.exists():
        try:
            data = tomllib.loads(path.read_text())
        except (OSError, tomllib.TOMLDecodeError) as e:
            raise PairError(f"{path}: {e}; fix or remove it, then pair again") from None
    data.update(server=paired.server, tls_pin=paired.pin, name=paired.name, token=paired.token)
    data.pop("allow_plain", None)
    body = "# voice-laptop: written by --pair (#38). The token is a secret; keep this file mode 600.\n" + \
        "".join(f"{k} = {_toml_value(v)}\n" for k, v in data.items())
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(body)
    os.replace(tmp, path)


def loose_mode(path: Path) -> bool:
    """A config file holding a token that others on the machine can read."""
    try:
        return os.name != "nt" and bool(Path(path).stat().st_mode & 0o077)
    except OSError:
        return False


# ---------------------------------------------------------------------------------------------- the whole flow
def choose(found: list[Found], ask: Callable[[str], str] = input) -> Found:
    if len(found) == 1:
        return found[0]
    for i, f in enumerate(found, 1):
        print(f"  {i}. {f.name}  {f.host}:{f.port}  pin {pretty_short(f.pin)}")
    while True:
        a = ask(f"Which server (1-{len(found)})? ").strip()
        if a.isdigit() and 1 <= int(a) <= len(found):
            return found[int(a) - 1]


async def find_and_pair(address: str | None, tls_pin: str | None, fw: str, label: str | None = None,
                        browse_s: float = 3.0, ask: Callable[[str], str] = input) -> Paired:
    """`--pair`: the typed-in address if there is one, else the advert; then the pin, the code and the token. A
    `tls_pin` from the person must match the certificate either way, whatever an advert says."""
    given = given_pin(tls_pin)
    if address:
        server = manual(address, tls_pin)
    else:
        print("Looking for Homespeak on this network ...")
        found = await browse(browse_s)
        if not found:
            raise PairError("no Homespeak server answered on mDNS (its advert may be off, as HOMESPEAK_MDNS=off "
                            "does). Type its address instead: voice-laptop --pair --server <host>[:8766]")
        server = choose(found, ask)
    pin = await read_pin(server.host, server.port)
    for want, what in ((server.pin, "given" if address else "advertised"), (given, "given")):
        if not pin_matches(pin, want):
            raise PairError(f"{server.server} shows a certificate with pin {pretty_short(pin)}, not the {what} "
                            f"{pretty_short(want)}; not pairing")
    vouched = len(given) == 64 and given == pin       # the full pin came from the person, out of band
    hw = hardware_id()
    host = socket.gethostname().split(".")[0][:24] or "laptop"
    name = label or f"Laptop ({host})"
    print(f"Server: {printable(server.name, 63)} at {server.server}")

    def on_code(code: str, short: str, expires_in: int) -> None:
        print(f"\n  Code: {pretty_code(code)}    Homespeak's pin: {pretty_short(short)}\n\n"
              f"On Homespeak's Devices page, approve \"{name}\" ({hw}) with this code as a voice device.\n"
              f"Check the page shows the same pin first; if it doesn't, reject it. Waiting up to "
              f"{max(1, expires_in // 60)} minutes ...")

    got = await pair(server, hw, name, fw, pin, on_code)
    if not vouched and not confirm(pin, ask):
        raise PairError("not confirmed, so nothing was kept. If you didn't approve it, something else answered as "
                        "Homespeak: pair with --server <host> --tls-pin <the full pin from the Devices page>")
    return got


def confirm(pin: str, ask: Callable[[str], str] = input) -> bool:
    """The person's word that they approved this on Homespeak's Devices page and the page showed the same pin.
    Without it a server that answered the advert (or the address) could hand out a token nobody approved, and the
    laptop would send it the room's audio."""
    a = ask(f"\nApproved. Did you approve it yourself on Homespeak's Devices page, and did the page show the pin "
            f"{pretty_short(pin)}? [y/N] ")
    return a.strip().lower() in ("y", "yes")
