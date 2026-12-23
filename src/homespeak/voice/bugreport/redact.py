# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Making text safe for a public issue (#160): secrets and tokens out first, then what is obviously private
(email addresses, phone numbers, street addresses, IP addresses, coordinates, URLs with a query or a login).

It is a best effort on top of the real rule, which is that a public issue never carries a transcript, a tool's
arguments or results, or calendar text unless the house says so (`bug_reports: transcripts: redacted`). What does
go out (a spoken description, server log lines, error messages) passes through here.
"""
from __future__ import annotations

import os
import re

# Secrets first: what a log line or an error could hold.
_SECRETS = [
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bsk-(?:or-|ant-|proj-)?[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),         # a JWT
    re.compile(r"(?i)\b(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S),
]
# key=value / "key": "value" where the key names a secret
_KEYED = re.compile(r"(?i)(\"?[A-Za-z0-9_.-]*(?:token|secret|password|passwd|api[_-]?key|apikey|auth|cookie|"
                    r"session|credential|signature|sig|key)[A-Za-z0-9_.-]*\"?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&}]+)")
# long opaque strings: hex or base64-ish runs that are most likely keys, hashes of keys or tokens
_OPAQUE = re.compile(r"\b(?=[A-Za-z0-9+/_-]*\d)(?=[A-Za-z0-9+/_-]*[A-Za-z])[A-Za-z0-9+/_-]{32,}={0,2}")

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_URL_LOGIN = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@")
_URL_QUERY = re.compile(r"(?i)\b((?:https?|wss?)://[^\s?#]+)\?[^\s#]+")
_IPV4 = re.compile(r"\b(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}\b")
_IPV6 = re.compile(r"(?i)\b(?:[0-9a-f]{1,4}:){4,7}[0-9a-f]{1,4}\b")
_MAC = re.compile(r"(?i)\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b")
_PHONE = re.compile(r"(?<![\w.])(?:(?:\+\d{1,3}[\s.-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.-])\d{3}[\s.-]\d{4}|\+\d{10,14})(?![\w.])")
_COORD = re.compile(r"-?\b\d{1,3}\.\d{3,}\s*,\s*-?\d{1,3}\.\d{3,}\b")
_STREET = re.compile(
    r"(?i)\b\d{1,6}\s+(?:[NSEW]\.?\s+|north\s+|south\s+|east\s+|west\s+)?(?:[A-Za-z0-9'.-]+\s+){0,4}?"
    r"(?:street|st|avenue|ave|road|rd|drive|dr|lane|ln|way|court|ct|boulevard|blvd|place|pl|circle|cir|"
    r"terrace|ter|highway|hwy|parkway|pkwy|loop|trail|trl)\b\.?(?:\s+(?:apt|unit|suite|ste|#)\s*\w+)?")

_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CARD = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")

SECRET = "[secret]"


def env_secrets(env: dict[str, str] | None = None) -> list[str]:
    """The values of this process's secret environment variables, so a line that quotes one is cleaned even when
    it doesn't look like a key."""
    env = os.environ if env is None else env
    out = []
    for k, v in env.items():
        if v and len(v) >= 8 and re.search(r"(?i)token|secret|password|passwd|key|login|credential", k):
            out.append(v)
    return sorted(set(out), key=len, reverse=True)


def strip_secrets(text: str, known: list[str] | None = None) -> str:
    s = str(text or "")
    for v in known or ():
        if v in s:
            s = s.replace(v, SECRET)
    s = _URL_LOGIN.sub(lambda m: m.group(1) + "[login]@", s)
    for p in _SECRETS:
        s = p.sub(SECRET, s)
    s = _KEYED.sub(lambda m: m.group(1) + SECRET, s)
    return _OPAQUE.sub(SECRET, s)


def redact(text: str, known: list[str] | None = None) -> str:
    """Secrets, then private details, out of text bound for a public issue."""
    s = strip_secrets(text, known)
    s = _URL_QUERY.sub(lambda m: m.group(1) + "?[query]", s)
    s = _EMAIL.sub("[email]", s)
    s = _SSN.sub("[number]", s)
    s = _CARD.sub("[number]", s)
    s = _MAC.sub("[mac]", s)
    s = _IPV6.sub("[ip]", s)
    s = _IPV4.sub("[ip]", s)
    s = _COORD.sub("[place]", s)
    s = _STREET.sub("[address]", s)
    return _PHONE.sub("[phone]", s)
