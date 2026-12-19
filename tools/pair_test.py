# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Act as a device that pairs with Homespeak, end to end, with no firmware (docs/protocol.md#pairing).

    python tools/pair_test.py --discover                       # find Homespeak over mDNS, then pair
    python tools/pair_test.py --url wss://<server>:8766 --pin <64 hex or the advert's 16>
    python tools/pair_test.py ... --kind display --name "Test panel" --connect

It does what a screen will do:
  1. finds the server (an mDNS browse for _homespeak._tcp, or --url),
  2. fetches the certificate the server presents and checks it against the pin (the full 64 hex digits, or the
     advert's first 16), then talks only to that certificate,
  3. opens /v1/pair with no token, says hello, prints the 6-digit code and waits while someone approves it on the
     Devices page,
  4. prints what came back; with --connect, connects to /v1/device or /v1/screen with the new token and says hello.

The token is printed only with --show-token, or written to --token-file (mode 600). Nothing here needs a credential:
approval happens on the web page. Needs aiohttp (and zeroconf for --discover).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import socket
import ssl
import sys
import uuid
from urllib.parse import urlsplit

import aiohttp

PROTO = {"major": 1, "minor": 1}


def server_certificate(host: str, port: int) -> bytes:
    """The DER certificate the server presents (no trust decision yet: that is the pin check)."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=10) as raw, ctx.wrap_socket(raw, server_hostname=host) as s:
        return s.getpeercert(binary_form=True)


def check_pin(der: bytes, pin: str) -> bytes:
    """The certificate's SHA-256 if it matches the pin (64 hex, or the advert's first 16); else exit."""
    want = pin.replace(":", "").strip().lower()
    got = hashlib.sha256(der).hexdigest()
    if len(want) not in (16, 64) or not got.startswith(want):
        raise SystemExit(f"certificate pin mismatch: the server presents {got}, expected {want or '(none)'}")
    return bytes.fromhex(got)


async def discover(timeout: float) -> tuple[str, int, str, str]:
    """(host, port, short pin, name) of the first _homespeak._tcp advert seen."""
    from zeroconf import ServiceStateChange
    from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf
    service = "_homespeak._tcp.local."
    found: asyncio.Queue[str] = asyncio.Queue()

    def on_change(zeroconf, service_type, name, state_change):
        if state_change is ServiceStateChange.Added:
            found.put_nowait(name)

    azc = AsyncZeroconf()
    browser = AsyncServiceBrowser(azc.zeroconf, service, handlers=[on_change])
    try:
        name = await asyncio.wait_for(found.get(), timeout)
        info = AsyncServiceInfo(service, name)
        if not await info.async_request(azc.zeroconf, 3000):
            raise SystemExit(f"found {name} but it didn't answer with its address")
        props = {k.decode(): (v or b"").decode() for k, v in (info.properties or {}).items()}
        if props.get("v") != "1":
            raise SystemExit(f"{name}: advert version {props.get('v')!r}, this script speaks 1")
        addrs = info.parsed_addresses()
        if not addrs:
            raise SystemExit(f"{name}: no address in the advert")
        return addrs[0], info.port, props.get("pin", ""), props.get("name", "")
    except asyncio.TimeoutError:
        raise SystemExit(f"no {service} advert within {timeout:.0f} s (is this machine on the same network/VLAN?)")
    finally:
        await browser.async_cancel()
        await azc.async_close()


async def pair(args) -> int:
    if args.discover:
        host, port, pin, name = await discover(args.timeout)
        print(f"found {name or 'Homespeak'} at {host}:{port}, advert pin {pin}")
        pin = args.pin or pin
    else:
        u = urlsplit(args.url)
        if u.scheme != "wss" or not u.hostname:
            raise SystemExit("--url must be wss://host[:port]")
        host, port, pin = u.hostname, u.port or 8766, args.pin
    der = await asyncio.to_thread(server_certificate, host, port)
    digest = check_pin(der, pin)
    print(f"certificate pinned: {digest.hex()}")
    tls = aiohttp.Fingerprint(digest)            # from here on, only this exact certificate
    hello = {"t": "hello", "proto": PROTO, "hw": args.hw, "kind": args.kind, "fw": args.fw, "name": args.name}
    async with aiohttp.ClientSession() as http:
        async with http.ws_connect(f"wss://{host}:{port}/v1/pair", ssl=tls, heartbeat=None) as ws:
            await ws.send_str(json.dumps(hello))
            async for m in ws:
                if m.type != aiohttp.WSMsgType.TEXT:
                    break
                msg = json.loads(m.data)
                t = msg.get("t")
                if t == "ping":
                    await ws.send_str(json.dumps({"t": "pong"}))
                elif t == "pair.code":
                    print(f"\n    code {msg['code']}  (approve '{args.name}' on the Devices page; expires in "
                          f"{msg.get('expires_in', 0) // 60} min)\n", flush=True)
                elif t == "pair.ok":
                    return await paired(args, http, host, port, tls, digest, msg)
                elif t in ("pair.rejected", "pair.expired", "pair.refused"):
                    print(f"{t}: {msg.get('reason', '')}".rstrip(": "))
                    return 1
            print(f"link closed: {ws.close_code} {ws.extra or ''}".strip())
            return 1
    return 1


async def paired(args, http, host, port, tls, digest, msg) -> int:
    token = msg["token"]
    if msg.get("pin") and msg["pin"].lower() != digest.hex():
        print(f"warning: pair.ok names pin {msg['pin']}, but the link's certificate is {digest.hex()}")
    print(f"paired as device {msg['device']}: voice {msg.get('voice') or '-'}, screen {msg.get('screen') or '-'}")
    if args.token_file:
        fd = os.open(args.token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(token + "\n")
        print(f"token written to {args.token_file}")
    if args.show_token:
        print(f"token: {token}")
    if not args.connect:
        return 0
    path, name = ("/v1/device", msg["voice"]) if msg.get("voice") else ("/v1/screen", msg["screen"])
    hello = ({"t": "hello", "proto": PROTO, "fw": args.fw, "mute": False, "caps": {}} if path == "/v1/device"
             else {"t": "hello", "proto": PROTO, "fw": args.fw})
    async with http.ws_connect(f"wss://{host}:{port}{path}?name={name}", ssl=tls, heartbeat=None,
                               headers={"Authorization": f"Bearer {token}"}) as ws:
        await ws.send_str(json.dumps(hello))
        try:
            m = await ws.receive(timeout=10)
        except asyncio.TimeoutError:
            print(f"connected to {path}?name={name}; no answer in 10 s")
            return 1
        if m.type == aiohttp.WSMsgType.TEXT:
            print(f"connected to {path}?name={name} with the new token; the server said: {json.loads(m.data).get('t')}")
            return 0
        print(f"{path}?name={name}: link closed: {ws.close_code}")
        return 1


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    where = ap.add_mutually_exclusive_group(required=True)
    where.add_argument("--discover", action="store_true", help="find the server over mDNS (_homespeak._tcp)")
    where.add_argument("--url", help="wss://host[:port] (port 8766 by default)")
    ap.add_argument("--pin", default="", help="certificate pin: 64 hex (or AB:CD:...), or the advert's 16")
    ap.add_argument("--hw", default=f"test-{uuid.uuid4().hex[:8]}", help="hardware id (default: a random test id)")
    ap.add_argument("--kind", choices=["voice", "display", "both"], default="display")
    ap.add_argument("--name", default="pair-test", help="the name suggested to the Devices page")
    ap.add_argument("--fw", default="pair_test.py")
    ap.add_argument("--timeout", type=float, default=10.0, help="--discover: seconds to wait for an advert")
    ap.add_argument("--token-file", help="write the token here (mode 600)")
    ap.add_argument("--show-token", action="store_true", help="print the token")
    ap.add_argument("--connect", action="store_true", help="then connect with the token and say hello")
    args = ap.parse_args(argv)
    if args.url and not args.pin:
        ap.error("--url needs --pin")
    sys.exit(asyncio.run(pair(args)))


if __name__ == "__main__":
    main()
