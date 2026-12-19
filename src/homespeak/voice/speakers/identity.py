# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Who "me" is on the web page (D56 to D58): the signed-in account, mapped to a person, for typed and spoken turns
alike. On a nightstand or the laptop there is no sign-in, and the voice decides, as before.

- The account maps to a person only through `phones: people: <key>: logins:` (the SSO username or email the
  session carries), never by a name that happens to match (D61). The local admin login and API tokens are nobody
  (D62; `admin` may be listed later, but isn't today).
- Spoken on the page, the voice is still checked, as on a device, and logged. It doesn't decide who the person is
  there, with one exception: when it clearly matches a different enrolled person, the turn is nobody's for
  anything personal (D57, confirmed as D63). Asking "are you Jordan?" would prove nothing (anyone can say yes), so
  it isn't asked.
- That person counts as present for their own mail and calendars (D44) only in that browser's turns (D58,
  confirmed as D64; the gate is personal.py).

Never for security: locks, garage doors, alarms and safe mode read neither the sign-in person nor the voice.
"""
from __future__ import annotations

from typing import Any

SIGN_IN = "sign-in"            # the signed-in account's person; the voice was unsure, too short, or not checked
BOTH = "sign-in+voice"         # the signed-in person, and the voice clearly matched them too
VOICE = "voice"                # no sign-in person (a device, or an unmapped login): a clear voice match
CONFLICT = "conflict"          # signed in as one person, the voice clearly another: nobody's personal data


def login_person(features: Any, user: str | None) -> str | None:
    """The person a web sign-in is, or None."""
    u = (user or "").strip().lower()
    if not u or u.startswith(("api:", "oidc:api:")):
        return None
    people = ((getattr(features, "phones", None) or {}).get("people") or {})
    for key, p in people.items():
        if u in (p.get("logins") or []):
            return key
    return None


def web_identity(signed_in: str | None, match: Any) -> tuple[str | None, str]:
    """(the person this turn is, how that was decided) from the sign-in person and the voice match (or None)."""
    voice = getattr(match, "person", None) if match is not None else None
    if not signed_in:
        return (voice, VOICE) if voice else (None, "")
    if voice is None:
        return signed_in, SIGN_IN
    if voice == signed_in:
        return signed_in, BOTH
    return None, CONFLICT


def log_entry(signed_in: str | None, match: Any) -> dict[str, Any]:
    """The turn log's `speaker`: the voice's answer (as before) and, on the page, who the turn was taken as."""
    out: dict[str, Any] = dict(match.log()) if match is not None else {}
    if signed_in:
        person, via = web_identity(signed_in, match)
        out.update({"signed_in": signed_in, "as": person, "via": via})
    return out


def page_event(signed_in: str | None, match: Any, say: Any) -> dict[str, Any]:
    """What the Talk page shows under a turn: who it was taken as, and what the voice said. `say(key)` names them."""
    person, via = web_identity(signed_in, match)
    voice: dict[str, Any] | None = None
    if match is not None:
        voice = {"reason": match.reason, "score": round(float(match.score), 2)}
        if match.person or match.best:
            voice["name"] = say(match.person or match.best)
    return {"t": "who", "as": say(person) if person else None, "via": via,
            "signed_in": say(signed_in) if signed_in else None, "voice": voice}


def default_name(agent: Any) -> str:
    """The name an agent calls whoever is talking when nobody is recognised: its human_name, when its persona uses
    {human}; else "" (the agent uses no name)."""
    path = getattr(agent, "persona_path", None)
    text = getattr(agent, "persona_text", None)
    if text is None and path is not None:
        text = path.read_text()
    return agent.human_name if "{human}" in (text or "") else ""


def speaker_line(say: Any, signed_in: str | None, match: Any, spoken: bool, default: str = "",
                 unchecked: str = "") -> str:
    """What every turn's context says about who is talking and how the server knows (never what the model guesses):

    "Speaker: Jordan (signed in on this web page; the voice matches too, 0.71)."
    "Speaker: Jordan (recognised by voice, match 0.68)."
    "Speaker: not identified (a weak voice match, 0.52, not enough to tell). Jordan is only the default name, ..."

    `say(key)` names a person; `unchecked` says why there was no voice check on a spoken turn ("voice recognition
    isn't set up"). Only the model reads it: the gates (personal.py, "my ..." tools) read speaker_of(), and nothing
    security-related reads either."""
    person, via = web_identity(signed_in, match)
    score = f"{float(match.score):.2f}" if match is not None and match.reason not in ("", "too_short") else ""
    page = "signed in on this web page"
    if via == BOTH:
        return f"Speaker: {say(person)} ({page}; the voice matches too, {score})."
    if via == SIGN_IN:
        if not spoken:
            return f"Speaker: {say(person)} ({page}; typed)."
        return f"Speaker: {say(person)} ({page}; the voice alone wasn't enough to tell, which is fine)."
    if via == VOICE:
        return f"Speaker: {say(person)} (recognised by voice, match {score})."
    if via == CONFLICT:
        return (f"Speaker: not identified (signed in as {say(signed_in)}, but the voice clearly sounds like "
                f"{say(match.person)}): nothing personal of either of them.")
    if not spoken:
        why = "typed, and this sign-in isn't one of the household's people"
    elif match is None:
        why = unchecked or "the voice couldn't be checked"
    elif match.reason == "too_short":
        why = "too short to tell by voice"
    elif match.reason == "close_call":
        why = f"two enrolled voices too close to tell apart, {score}"
    else:
        why = f"a weak voice match, {score}, not enough to tell"
    tail = f" {default} is only the default name, not someone the server recognised." if default else ""
    return f"Speaker: not identified ({why}).{tail}"
