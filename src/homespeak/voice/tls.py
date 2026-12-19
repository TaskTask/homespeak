# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""TLS for the device and screen links and the web page (#19). See docs/protocol.md, "TLS and the certificate pin".

The server terminates TLS itself with a self-signed certificate it makes once and keeps on the data volume, so the
private key never leaves the server. Clients don't trust a CA: they pin this one certificate, by the SHA-256 of its
DER bytes (`pin`), or by holding its PEM as their only trust anchor (an ESP32's mbedTLS). The certificate lasts 20
years and is never renewed on its own; making a new one means pinning it again on every client.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import logging
import os
import re
import ssl
from pathlib import Path

log = logging.getLogger(__name__)

CERT_YEARS = 20


def normalize_pin(pin: str) -> str:
    """A pin as 64 lowercase hex digits; accepts `sha256:`, colons, spaces and either case."""
    p = pin.strip().lower()
    if p.startswith("sha256:"):
        p = p[7:]
    p = re.sub(r"[\s:]", "", p)
    if not re.fullmatch(r"[0-9a-f]{64}", p):
        raise ValueError("a certificate pin is the SHA-256 of the certificate: 64 hex digits")
    return p


def pin_of_der(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest()


def pin_of_pem(pem: str | bytes) -> str:
    text = pem.decode() if isinstance(pem, bytes) else pem
    return pin_of_der(ssl.PEM_cert_to_DER_cert(text))


def pretty_pin(pin: str) -> str:
    """AB:CD:... form, as browsers and `openssl x509 -fingerprint -sha256` show it."""
    p = normalize_pin(pin).upper()
    return ":".join(p[i:i + 2] for i in range(0, 64, 2))


def ensure_certificate(cert_path: Path, key_path: Path, hosts: list[str]) -> str:
    """Make the certificate and key if they don't exist yet; return the pin. An existing certificate is kept even
    when `hosts` changed (a new one would break every client's pin): the clients pin it, they don't check names."""
    if cert_path.exists() and key_path.exists():
        return pin_of_pem(cert_path.read_bytes())
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    # P-384 with SHA-384: supported by mbedTLS on the ESP32s, Apple's TLS and OpenSSL; post-quantum signatures
    # (ML-DSA) aren't in any of the clients' TLS stacks yet. The handshake happens once per link, so its cost on an
    # ESP32 (software ECC) doesn't matter.
    key = ec.generate_private_key(ec.SECP384R1())
    names: list[x509.GeneralName] = []
    for h in dict.fromkeys(h.strip() for h in hosts if h.strip()):
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(h)))
        except ValueError:
            names.append(x509.DNSName(h))
    cn = next((h.strip() for h in hosts if h.strip()), "nightstand-voice")
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn),
                         x509.NameAttribute(NameOID.ORGANIZATION_NAME, "nightstand-voice")])
    now = dt.datetime.now(dt.timezone.utc)
    b = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
         .serial_number(x509.random_serial_number())
         .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=365 * CERT_YEARS))
         # CA:TRUE so stacks that want a CA as the trust anchor (mbedTLS, OpenSSL's cafile) accept it as its own root
         .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
         .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, content_commitment=False,
                                      key_encipherment=False, data_encipherment=False, key_agreement=False,
                                      crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
         .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
         .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False))
    if names:
        b = b.add_extension(x509.SubjectAlternativeName(names), critical=False)
    cert = b.sign(key, hashes.SHA384())
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key_bytes = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption())
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key_bytes)
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pin = pin_of_der(cert.public_bytes(serialization.Encoding.DER))
    log.warning("tls: made a new certificate for %s; every client must pin it: sha256 %s",
                ", ".join(h for h in hosts if h.strip()) or cn, pin)
    return pin


def server_context(cert_path: Path, key_path: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    # TLS 1.3 where the client has it; 1.2 only for an ESP32 whose mbedTLS is built without 1.3, and then only
    # forward-secret AEAD suites.
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_ciphers("ECDHE+AESGCM:ECDHE+CHACHA20")
    ctx.load_cert_chain(cert_path, key_path)
    return ctx


def client_ssl(pin: str | None):
    """What aiohttp's `ssl=` takes for a pinned server: the certificate must hash to `pin` (no CA, no name check:
    the pin is stricter than both). None (no pin) leaves aiohttp's default CA checks for wss:// URLs."""
    if not pin:
        return True
    import aiohttp
    return aiohttp.Fingerprint(bytes.fromhex(normalize_pin(pin)))


def pinned_opener(pin: str):
    """A urllib opener for https:// that checks the server's certificate against `pin` right after the handshake,
    before any request (and its Authorization header) is sent. For the admin API from scripts."""
    import functools
    import http.client
    import urllib.request

    want = normalize_pin(pin)

    class PinnedConnection(http.client.HTTPSConnection):
        def __init__(self, *a, **k):
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False          # the pin is checked instead (stricter than a name or a CA)
            ctx.verify_mode = ssl.CERT_NONE
            k["context"] = ctx
            super().__init__(*a, **k)

        def connect(self) -> None:
            super().connect()
            got = pin_of_der(self.sock.getpeercert(binary_form=True) or b"")
            if got != want:
                self.close()
                raise ssl.SSLError(f"the server's certificate doesn't match the pin (got sha256 {got})")

    class PinnedHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(functools.partial(PinnedConnection), req)

    return urllib.request.build_opener(PinnedHandler())
