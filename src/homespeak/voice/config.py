# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""voice.yaml loader. No secrets or hostnames live in the file: ${VAR} comes from the environment."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .agents import DEFAULT as DEFAULT_AGENT, Agent, AgentError, Agents, parse_agents, prompt_hash
from .sounds.wake import WakeSound, WakeSoundError, clock_minutes, parse as parse_wake_sound

_VAR = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")


class ConfigError(ValueError):
    pass


def expand_env(value: Any, env: dict[str, str] | None = None) -> Any:
    """Replace ${VAR} and ${VAR:-default} in every string of a parsed YAML tree."""
    env = os.environ if env is None else env
    if isinstance(value, str):
        def sub(m: re.Match) -> str:
            name, default = m.group(1), m.group(2)
            if name in env and env[name] != "":
                return env[name]
            if default is not None:
                return default
            return ""
        return _VAR.sub(sub, value)
    if isinstance(value, dict):
        return {k: expand_env(v, env) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env(v, env) for v in value]
    return value


@dataclass
class DeviceConfig:
    name: str
    room: str
    screen: str | None = None
    agent: str | None = None          # its voice agent, when not the default (#27)
    capabilities: tuple[str, ...] = ("voice",)
    wake_sound: WakeSound = field(default_factory=WakeSound)   # the chime it plays on a wake (sounds/wake.py)
    # When devices hear the same wake word: the highest priority answers, whatever the scores (wake engines'
    # scores don't compare); the score only decides between equal priorities (#83). -9..9, 0 by default.
    wake_priority: int = 0
    # Added to the speech-over-noise a device measures for a wake (dB, -20..20): allows for one mic being louder
    # than another, so the nearest device answers (#83).
    wake_bias_db: float = 0.0
    # Who can hear whom: devices with the same earshot group count as one room for arbitration (a laptop that
    # hears the next room). Empty: the room.
    earshot: str = ""
    # What the owner switched off on it (D124, D41's per-device list): capability names (`media`, `notices`) for
    # now, group names later. Only ever turns things off; names this version doesn't know are kept and ignored.
    off: tuple[str, ...] = ()
    # Its devices.yaml `name` ("Office speaker"), what a reply calls a device that isn't a nightstand; "" for none.
    label: str = ""


@dataclass
class TurnsConfig:
    follow_up_seconds: float = 5.0
    follow_up_max_seconds: float = 10.0    # after a reply the mic closes by then unless words have been heard
    max_turn_seconds: float = 20.0
    keep_audio_days: float = 14
    # The turn log's text (what was heard, replies, tool calls, timer history) goes after this many days; audio goes
    # with its row if it is still there. A turn promoted to an eval case keeps both. 0 keeps the text for good.
    keep_text_days: float = 90
    no_speech_seconds: float = 4.0
    arbitration_ms: int = 150
    # A wake that comes this long after another device's wake opened a turn is the same words heard late: it loses
    # (#83: a laptop's wake came 368 ms after a Satellite1's and both answered). 0 turns it off.
    late_wake_ms: int = 1500
    # The window's winner waits this much longer when an idle device in its room with a higher wake_priority hasn't
    # woken yet, so a slower wake engine on the preferred device still gets the turn.
    priority_wait_ms: int = 400
    # Two wakes whose speech-over-noise is this close are a tie: a ringing device, then the room used last, decide.
    snr_tie_db: float = 3.0
    # A wake scoring below this starts no turn, whatever threshold the device itself uses: the floor holds even
    # if a client is started with a lower --wake-threshold. Push-to-talk (score 1), a screen's tap to talk and
    # timer alerts don't go through a wake, so they are never held back by it.
    min_wake_score: float = 0.5
    # The server's second check of a wake word on the wake's pre-roll (#81, wakecheck.py): off, log (the verdict
    # goes in the turn log only) or enforce (a wake it rejects ends with turn_end{reason: false_wake}).
    wake_verify: str = "log"


@dataclass
class NightConfig:
    """`night:` in voice.yaml: when night is, in the house's time zone. The wake sound plays at each device's
    night_volume then. (The reply volumes are read but not used yet.)"""
    start: str = "21:00"
    end: str = "07:00"
    reply_volume: int = 4
    day_reply_volume: int = 7
    start_min: int = 21 * 60          # start and end as minutes after midnight, set by load_config
    end_min: int = 7 * 60


GOOD_NIGHT_STEPS = ("turn_off", "close", "lock")    # only ever the safe direction: nothing here unlocks or opens


def parse_good_night(d: Any) -> dict[str, Any]:
    """The good night routine (#5): device names (as said to voice) to turn off, close and lock, and a sleep sound
    ("usual": the last one used; a sound id; or none). Only turn_off, close and lock exist, so the routine can never
    unlock or open anything; each step also goes through ha_control, so safe mode applies as if it were asked."""
    if not d:
        return {}
    if not isinstance(d, dict):
        raise ConfigError("good_night: must be a mapping")
    unknown = set(d) - {*GOOD_NIGHT_STEPS, "sound"}
    if unknown:
        raise ConfigError(f"good_night: unknown keys {sorted(unknown)} (steps can only turn off, close or lock)")
    out: dict[str, Any] = {k: [str(x) for x in (d.get(k) or [])] for k in GOOD_NIGHT_STEPS}
    snd = d.get("sound", "usual")
    out["sound"] = None if snd in (None, False, "none", "") else str(snd)
    return out


TRAVEL_MAP_TIMEOUT_S = 75


def parse_travel(d: Any) -> dict[str, Any]:
    """`travel:` (#30): the routing provider, the environment variable its key is in (optional: each provider has
    its usual names), named places ({name: address} or {name: {address, say}}) and how long a route map stays up."""
    from .travel.providers import PROVIDERS
    d = d or {}
    if not isinstance(d, dict):
        raise ConfigError("travel: must be a mapping")
    unknown = set(d) - {"provider", "key_env", "places", "map_timeout_s"}
    if unknown:
        raise ConfigError(f"travel: unknown keys {sorted(unknown)} (the key itself comes from the environment)")
    provider = str(d.get("provider") or "tomtom")
    if provider not in PROVIDERS:
        raise ConfigError(f"travel: provider must be one of {sorted(PROVIDERS)}")
    places: dict[str, dict[str, str]] = {}
    raw = d.get("places") or {}
    if not isinstance(raw, dict):
        raise ConfigError("travel: places: must be a mapping of name to address")
    for name, v in raw.items():
        if isinstance(v, str) and v.strip():
            places[str(name).strip().lower()] = {"address": v.strip(), "say": str(name).strip()}
        elif isinstance(v, dict) and str(v.get("address") or "").strip():
            places[str(name).strip().lower()] = {"address": str(v["address"]).strip(),
                                                 "say": str(v.get("say") or name).strip()}
        else:
            raise ConfigError(f"travel: places: {name}: needs an address")
    try:
        timeout = int(d.get("map_timeout_s") or TRAVEL_MAP_TIMEOUT_S)
    except (TypeError, ValueError):
        raise ConfigError("travel: map_timeout_s must be a number of seconds") from None
    if not 10 <= timeout <= 600:
        raise ConfigError("travel: map_timeout_s must be from 10 to 600")
    out: dict[str, Any] = {"provider": provider, "places": places, "map_timeout_s": timeout}
    if d.get("key_env"):
        out["key_env"] = str(d["key_env"])
    return out


PHONE_PLATFORMS = ("ios", "android")
ROLES = ("adult", "kid", "guest")         # a person's role (D41, design/permissions.md); stored, not enforced yet
_NOTIFY = re.compile(r"^[a-z0-9_]+$")


def parse_phones(d: Any) -> dict[str, Any]:
    """`phones:` (send_to_phone): whose phone each Home Assistant notify service is, and optionally whose each voice
    device is (until speaker recognition, nightstand-voice #14, says who is talking). People are config, never code:
    {people: {key: {notify, platform, say, aliases, logins}}, devices: {device: person key}}.

    `logins` are the web page sign-ins that are this person (D56): the SSO username or email the session
    carries. Only a listed sign-in is a person (D61): a person without `logins:` is never anyone's sign-in, even
    one equal to their key. The local `admin` login and API tokens are nobody unless listed (D62)."""
    d = d or {}
    if not isinstance(d, dict):
        raise ConfigError("phones: must be a mapping")
    unknown = set(d) - {"people", "devices"}
    if unknown:
        raise ConfigError(f"phones: unknown keys {sorted(unknown)} (people and devices)")
    raw = d.get("people") or {}
    if not isinstance(raw, dict):
        raise ConfigError("phones: people: must be a mapping of name to {notify, platform}")
    people: dict[str, dict[str, Any]] = {}
    for name, v in raw.items():
        key = str(name).strip().lower()
        if isinstance(v, str):
            v = {"notify": v}
        if not isinstance(v, dict):
            raise ConfigError(f"phones: people: {name}: needs notify (a notify service, e.g. mobile_app_my_phone)")
        bad = set(v) - {"notify", "platform", "say", "aliases", "logins", "role"}
        if bad:
            raise ConfigError(f"phones: people: {name}: unknown keys {sorted(bad)}")
        svc = str(v.get("notify") or "").strip()
        svc = svc[len("notify."):] if svc.startswith("notify.") else svc
        if svc and not _NOTIFY.match(svc):        # no notify: a person without a phone to send to (people.yaml)
            raise ConfigError(f"phones: people: {name}: notify must be a notify service name like mobile_app_my_phone")
        role = str(v.get("role") or "adult").strip().lower()
        if role not in ROLES:
            raise ConfigError(f"phones: people: {name}: role must be one of {list(ROLES)}")
        platform = str(v.get("platform") or "ios").strip().lower()
        if platform not in PHONE_PLATFORMS:
            raise ConfigError(f"phones: people: {name}: platform must be one of {list(PHONE_PLATFORMS)}")
        aliases = v.get("aliases") or []
        if isinstance(aliases, str):
            aliases = [aliases]
        logins = v.get("logins")
        if isinstance(logins, str):
            logins = [logins]
        if logins is not None and not isinstance(logins, list):
            raise ConfigError(f"phones: people: {name}: logins must be a list of sign-in names or emails")
        logins = [str(x).strip().lower() for x in logins or [] if str(x).strip()]
        if any(x.startswith(("api:", "oidc:api:")) for x in logins):
            raise ConfigError(f"phones: people: {name}: logins can't name an API token")
        people[key] = {"notify": svc, "platform": platform, "say": str(v.get("say") or name).strip(), "role": role,
                       "aliases": [str(a).strip().lower() for a in aliases if str(a).strip()],
                       **({"logins": logins} if logins else {})}
    seen: dict[str, str] = {}
    for key, p in people.items():
        for x in p.get("logins") or []:
            if x in seen and seen[x] != key:
                raise ConfigError(f"phones: people: the sign-in {x!r} is listed for both {seen[x]} and {key}")
            seen[x] = key
    devices = {}
    for dev, who in (d.get("devices") or {}).items():
        who = str(who or "").strip().lower()
        if who not in people:
            raise ConfigError(f"phones: devices: {dev}: {who!r} is not in phones: people")
        devices[str(dev)] = who
    return {"people": people, "devices": devices} if people else {}


def parse_speakers(d: Any):
    """`speakers:` (speaker recognition, nightstand-voice #14): all optional. Recognition does nothing until someone
    enrolls; it never gates anything security-sensitive (voice/speakers/recognizer.py)."""
    from .speakers.recognizer import Settings
    d = d or {}
    if not isinstance(d, dict):
        raise ConfigError("speakers: must be a mapping")
    unknown = set(d) - {"enabled", "threshold", "margin", "min_seconds", "voice_enrollment"}
    if unknown:
        raise ConfigError(f"speakers: unknown keys {sorted(unknown)} (enabled, threshold, margin, min_seconds, "
                          "voice_enrollment)")
    s = Settings()
    for k in ("enabled", "voice_enrollment"):
        if k in d:
            if not isinstance(d[k], bool):
                raise ConfigError(f"speakers: {k} must be true or false")
            setattr(s, k, d[k])
    for k, lo, hi in (("threshold", 0.3, 0.95), ("margin", 0.0, 0.5), ("min_seconds", 0.5, 5.0)):
        if k in d:
            try:
                v = float(d[k])
            except (TypeError, ValueError):
                raise ConfigError(f"speakers: {k} must be a number") from None
            if not lo <= v <= hi:
                raise ConfigError(f"speakers: {k} must be from {lo} to {hi}")
            setattr(s, k, v)
    return s



def parse_cars(d: Any) -> dict[str, Any]:
    """`cars:` (send_to_car): each car's provider, whose it is, and its dry-run switch. A car's `dry_run` is on
    unless set to false for that car (D49), and `cars: dry_run: true` keeps every car on it; with it on, send_to_car
    only logs what it would send (nothing reaches a car). `vehicle:` is the maker's id or name for the vehicle, only
    needed when the car's login has more than one. `device_id` (the retired Home Assistant path, D42) is ignored, so
    an older file still loads. {vehicles: {key: cars.base.Car}, devices: {voice device: vehicle key}}. Cars are
    config, never code; their logins are in the secrets store (cars/login.py)."""
    from .cars.base import Car
    from .cars.login import is_login_name, secret_name
    from .cars.providers import PROVIDERS
    d = d or {}
    if not isinstance(d, dict):
        raise ConfigError("cars: must be a mapping")
    unknown = set(d) - {"dry_run", "vehicles", "devices"}
    if unknown:
        raise ConfigError(f"cars: unknown keys {sorted(unknown)} (dry_run, vehicles and devices)")
    all_dry = d.get("dry_run", False)
    if not isinstance(all_dry, bool):
        raise ConfigError("cars: dry_run must be true or false")
    raw = d.get("vehicles") or {}
    if not isinstance(raw, dict):
        raise ConfigError("cars: vehicles: must be a mapping of name to {provider, say, ...}")
    vehicles: dict[str, Car] = {}
    logins: dict[str, str] = {}
    for name, v in raw.items():
        key = str(name).strip().lower()
        login = secret_name(key)                # each car's own login in the secrets store: one per car, never shared
        if not is_login_name(login):
            raise ConfigError(f"cars: vehicles: {name}: a car's name is letters, digits, - and _ (up to 64)")
        if login in logins:
            raise ConfigError(f"cars: vehicles: {name}: too like {logins[login]!r} (each car needs its own login)")
        logins[login] = str(name)
        if not isinstance(v, dict):
            raise ConfigError(f"cars: vehicles: {name}: needs provider")
        bad = set(v) - {"provider", "say", "aliases", "drivers", "dry_run", "vehicle", "device_id"}
        if bad:
            raise ConfigError(f"cars: vehicles: {name}: unknown keys {sorted(bad)}")
        provider = str(v.get("provider") or "").strip().lower()
        if provider not in PROVIDERS:
            raise ConfigError(f"cars: vehicles: {name}: provider must be one of {sorted(PROVIDERS)}")
        dry = v.get("dry_run", True)
        if not isinstance(dry, bool):
            raise ConfigError(f"cars: vehicles: {name}: dry_run must be true or false")
        vehicle = str(v.get("vehicle") or "").strip()
        if len(vehicle) > 64:
            raise ConfigError(f"cars: vehicles: {name}: vehicle is the maker's id or name for it (up to 64)")
        aliases = v.get("aliases") or []
        aliases = [aliases] if isinstance(aliases, str) else aliases
        drivers = v.get("drivers") or []
        drivers = [drivers] if isinstance(drivers, str) else drivers
        vehicles[key] = Car(key, provider, str(v.get("say") or name).strip(),
                            tuple(str(a).strip().lower() for a in aliases if str(a).strip()),
                            tuple(str(p).strip().lower() for p in drivers if str(p).strip()),
                            dry_run=dry or all_dry, vehicle=vehicle)
    devices = {}
    for dev, car in (d.get("devices") or {}).items():
        car = str(car or "").strip().lower()
        if car not in vehicles:
            raise ConfigError(f"cars: devices: {dev}: {car!r} is not in cars: vehicles")
        devices[str(dev)] = car
    return {"vehicles": vehicles, "devices": devices} if vehicles else {}


def _music_provider(d: Any) -> str:
    p = str((d or {}).get("provider") or "search_media")
    if p not in ("search_media", "music_assistant"):
        raise ConfigError("music: provider must be search_media or music_assistant")
    return p


def parse_calendars(items: Any) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """`calendar: calendars:`: each a display name, or {name, say, owner, access}. Returns {name: spoken name} of the
    calendars voice may read, and {name: {access, owner}} for those with an owner or a level other than `anyone`.

    `access` (D45, personal.py): owner (only its owner, present: recognised by voice, or signed in on the web page),
    known (any present person), anyone, or off (never read). Without it a calendar with an `owner:` is `owner` and
    one without is `anyone`, how every calendar behaved before levels."""
    from .personal import LEVELS
    cals: dict[str, str] = {}
    access: dict[str, dict[str, Any]] = {}
    for c in items or []:
        if isinstance(c, str):
            cals[c] = c
            continue
        if not (isinstance(c, dict) and c.get("name")):
            raise ConfigError("calendar: calendars: each is a display name or {name, say, owner, access}")
        name = str(c["name"])
        bad = set(c) - {"name", "say", "owner", "access"}
        if bad:
            raise ConfigError(f"calendar: calendars: {name}: unknown keys {sorted(bad)}")
        owner = str(c.get("owner") or "").strip().lower() or None
        level = str(c.get("access") or ("owner" if owner else "anyone")).strip().lower()
        if level not in LEVELS:
            raise ConfigError(f"calendar: calendars: {name}: access must be one of {list(LEVELS)}")
        if level == "owner" and not owner:
            raise ConfigError(f"calendar: calendars: {name}: access owner needs owner: (a person's key)")
        if level == "off":
            continue
        cals[name] = str(c.get("say") or name)
        if level != "anyone" or owner:
            access[name] = {"access": level, "owner": owner}
    return cals, access


@dataclass
class Features:
    """Where the information tools get their data: Home Assistant entity ids, and the calendar server (#10). Never
    secrets: the calendar's login is read from the environment variables named here."""
    weather_entity: str = ""                  # weather.* for get_weather; empty: web search only
    weather_fallback: str = ""                # weather.* used when weather_entity is unavailable
    calendars: dict[str, str] = field(default_factory=dict)   # CalDAV calendar display name -> spoken name
    # display name -> {access, owner}: who may hear it (personal.py, D45); a calendar not here is `anyone`
    calendar_access: dict[str, dict[str, Any]] = field(default_factory=dict)
    caldav: dict[str, str] = field(default_factory=dict)       # {url, username_env, password_env}
    calendar_cache_s: float = 300             # how long fetched events are reused
    ha_calendars: bool = False                # `calendar: home_assistant: true`: calendar.* entities, over HA's link
    shopping_list: str = ""                   # todo.* entity for the shopping list
    morning_brief: bool = False               # speak weather and the first event when the morning alarm stops
    good_night: dict[str, Any] = field(default_factory=dict)   # {turn_off, close, lock: [names], sound}
    music_provider: str = "search_media"      # or music_assistant: how play_music finds what to play
    travel: dict[str, Any] = field(default_factory=dict)       # {provider, key_env?, places, map_timeout_s}
    phones: dict[str, Any] = field(default_factory=dict)       # {people: {key: {notify, platform, say, aliases}}, devices}
    cars: dict[str, Any] = field(default_factory=dict)         # {vehicles: {key: Car}, devices}
    speakers: Any = None                                       # speakers.recognizer.Settings (None: the defaults)
    mcp: dict[str, Any] = field(default_factory=dict)          # {server key: mcp.Server} (#84; tokens in the store)

    @classmethod
    def parse(cls, data: dict[str, Any]) -> "Features":
        w = data.get("weather") or {}
        cal = data.get("calendar") or {}
        if "entities" in cal:
            raise ConfigError("calendar: entities is gone; calendars are read over CalDAV, listed by display name "
                              "under calendar: calendars:")
        cals, access = parse_calendars(cal.get("calendars"))
        dav = {k: str(v) for k, v in (cal.get("caldav") or {}).items() if v}
        unknown = set(dav) - {"url", "username_env", "password_env"}
        if unknown:
            raise ConfigError(f"calendar: caldav: unknown keys {sorted(unknown)} (the login comes from the "
                              "environment variables username_env and password_env name)")
        if dav.get("url") and not dav["url"].startswith("https://"):
            raise ConfigError("calendar: caldav: url must be https")
        for eid in [w.get("entity") or "", w.get("fallback") or "", (data.get("shopping_list") or {}).get("entity") or ""]:
            if eid and "." not in eid:
                raise ConfigError(f"{eid!r} is not an entity id")
        mb = data.get("morning_brief") or {}
        return cls(weather_entity=str(w.get("entity") or ""), weather_fallback=str(w.get("fallback") or ""),
                   calendars=cals, calendar_access=access, caldav=dav, calendar_cache_s=float(cal.get("cache_minutes", 5)) * 60,
                   ha_calendars=bool(cal.get("home_assistant", False)),
                   shopping_list=str((data.get("shopping_list") or {}).get("entity") or ""),
                   morning_brief=bool(mb.get("enabled", False)),
                   good_night=parse_good_night(data.get("good_night")),
                   music_provider=_music_provider(data.get("music")),
                   travel=parse_travel(data.get("travel")),
                   phones=parse_phones(data.get("phones")),
                   cars=parse_cars(data.get("cars")),
                   speakers=parse_speakers(data.get("speakers")),
                   mcp=_parse_mcp(data.get("mcp")))

    def merged(self, data: dict[str, Any]) -> "Features":
        """These features with the keys `data` gives replaced (the evals' fake house names its own entities)."""
        f = Features.parse(data)
        return Features(weather_entity=f.weather_entity if "weather" in data else self.weather_entity,
                        weather_fallback=f.weather_fallback if "weather" in data else self.weather_fallback,
                        calendars=f.calendars if "calendar" in data else self.calendars,
                        calendar_access=f.calendar_access if "calendar" in data else self.calendar_access,
                        caldav=f.caldav if "calendar" in data and f.caldav else self.caldav,
                        calendar_cache_s=f.calendar_cache_s if "calendar" in data else self.calendar_cache_s,
                        ha_calendars=f.ha_calendars if "calendar" in data else self.ha_calendars,
                        shopping_list=f.shopping_list if "shopping_list" in data else self.shopping_list,
                        morning_brief=f.morning_brief if "morning_brief" in data else self.morning_brief,
                        good_night=f.good_night if "good_night" in data else self.good_night,
                        music_provider=f.music_provider if "music" in data else self.music_provider,
                        travel=f.travel if "travel" in data else self.travel,
                        phones=f.phones if "phones" in data else self.phones,
                        cars=f.cars if "cars" in data else self.cars,
                        speakers=f.speakers if "speakers" in data else self.speakers,
                        mcp=f.mcp if "mcp" in data else self.mcp)

    def entity_ids(self) -> set[str]:
        return {e for e in (self.weather_entity, self.weather_fallback, self.shopping_list) if e}


def _parse_mcp(d: Any) -> dict[str, Any]:
    from .mcp import McpConfigError, parse_mcp
    try:
        return parse_mcp(d)
    except McpConfigError as e:
        raise ConfigError(str(e)) from None


def _bool(v: Any, default: bool) -> bool:
    if v is None or v == "":
        return default
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"expected true or false, got {v!r}")


@dataclass
class TlsConfig:
    """`server: tls:` (#19). With a port, the server also listens there with TLS (wss:// and https://), using the
    certificate in cert/key, made on first start if missing. `plain: false` turns ws:// off: the plain port then
    serves only /healthz, /sounds and /tls/cert.pem."""
    port: int | None = None
    hosts: list[str] = field(default_factory=list)   # names and IPs the certificate covers (when it is made)
    cert: Path | None = None
    key: Path | None = None
    plain: bool = True

    @property
    def enabled(self) -> bool:
        return self.port is not None


def _bug_reports_default() -> Any:
    from .bugreport.report import BugReportsConfig      # bugreport/report.py, `bug_reports:` in voice.yaml
    return BugReportsConfig()


@dataclass
class Config:
    path: Path
    ha_url: str
    ha_token_env: str
    entities_path: Path
    sounds_path: Path
    brain: str
    fallback_brain: str | None
    brains: dict[str, dict[str, Any]]
    prompt_path: Path
    devices: dict[str, DeviceConfig]
    screens: dict[str, str]           # screen name -> satellite name
    turns: TurnsConfig
    night: NightConfig
    timezone: str
    data_dir: Path
    listen_host: str
    listen_port: int
    public_url: str
    features: Features = field(default_factory=Features)
    tls: TlsConfig = field(default_factory=TlsConfig)
    agents: Agents = field(default_factory=lambda: Agents(DEFAULT_AGENT, {DEFAULT_AGENT: Agent()}))
    raw: dict[str, Any] = field(default_factory=dict)
    screen_areas: dict[str, str] = field(default_factory=dict)  # display screen id -> its area (display-only ones too)
    # devices.yaml's devices (logical devices, with voice and display on or off) and who has each voice or screen
    # name; a paired token is kept while its device is (voice/pairing.py prune). None: not from devices.yaml
    device_keys: set[str] | None = None
    voice_owners: dict[str, str] = field(default_factory=dict)
    screen_owners: dict[str, str] = field(default_factory=dict)
    bug_reports: Any = field(default_factory=lambda: _bug_reports_default())   # `bug_reports:` (#160)

    def agent(self, name: str | None = None) -> Agent:
        return self.agents.agents[name or self.agents.default]

    def prompt_for(self, agent: str | None = None, human_name: str | None = None) -> str:
        """An agent's system prompt: its persona around the shared base (prompts/base.md)."""
        return self.agent(agent).prompt(self.prompt_path.read_text(), human_name=human_name)

    @property
    def prompt_text(self) -> str:
        """The default agent's system prompt (what the evals use)."""
        return self.prompt_for()

    @property
    def prompt_hash(self) -> str:
        return prompt_hash(self.prompt_text)

    def prompt_hash_for(self, agent: str | None = None) -> str:
        return prompt_hash(self.prompt_for(agent))

    def brain_config(self, name: str | None = None) -> dict[str, Any]:
        name = name or self.brain
        if name not in self.brains:
            raise ConfigError(f"unknown brain {name!r}; have {sorted(self.brains)}")
        return {"name": name, **self.brains[name]}

    def device(self, name: str) -> DeviceConfig | None:
        return self.devices.get(name)


VOICE_FILE = Path("voice") / "voice.yaml"
PEOPLE_FILE = Path("people.yaml")         # the household's people, written by the web page's People (D55)
DEVICES_FILE = Path("devices.yaml")
AGENTS_DIR = Path("agents")


CAPABILITIES = ("voice", "display")


def parse_off(value: Any, name: str) -> tuple[str, ...]:
    """A device's `off:` (D124): a list of names, or nothing. A name this version doesn't know is kept, so a newer
    config (a D41 group, a later capability) still loads."""
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
        raise ConfigError(f"devices.yaml: {name}: off must be a list of names, like [media]")
    return tuple(dict.fromkeys(x.strip() for x in value))


def device_capabilities(name: str, dev: dict[str, Any] | None) -> list[str]:
    """What a device in devices.yaml can do: voice (it listens and speaks: a satellite, a client), display (a screen),
    both on one board, or neither ([] when both are disabled on a logical device). One record per logical device; its
    name, board, sensors, notes and the like are more keys on the same record, which the voice engine ignores."""
    dev = dev or {}
    caps = dev.get("capabilities")
    if caps is None:
        caps = [dev.get("kind") or "voice"]          # the first format: kind: voice
    if isinstance(caps, str):
        caps = [caps]
    if not isinstance(caps, list):
        raise ConfigError(f"devices.yaml: {name}: capabilities must be some of {list(CAPABILITIES)}, not {caps}")
    bad = [c for c in caps if c not in CAPABILITIES]
    if bad:
        raise ConfigError(f"devices.yaml: {name}: capabilities must be some of {list(CAPABILITIES)}, not {caps}")
    return list(dict.fromkeys(caps))


PERSON_KEYS = ("say", "aliases", "role", "phone", "logins")


def _people_checked(f: "Features") -> "Features":
    """A calendar's `owner:` must be one of the people, once there are people (people.yaml or `phones: people:`):
    removing a person who owns a calendar is refused, so the calendar doesn't fall back to nobody's."""
    people = (f.phones or {}).get("people") or {}
    if people:
        for name, a in f.calendar_access.items():
            if a.get("owner") and a["owner"] not in people:
                raise ConfigError(f"calendar: {name}: owner {a['owner']!r} is not one of the people "
                                  f"({', '.join(sorted(people))})")
    return f


def people_file(doc: Any) -> dict[str, Any]:
    """people.yaml (`{people: {key: {say, aliases, role, phone: {notify, platform}, logins}}}`) as `phones: people:`
    entries, which parse_phones checks. One record per person (design/people.md); a person needn't have a phone."""
    doc = doc or {}
    if not isinstance(doc, dict) or set(doc) - {"people"}:
        raise ConfigError(f"{PEOPLE_FILE}: must be a mapping with only people:")
    raw = doc.get("people") or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{PEOPLE_FILE}: people: must be a mapping of a person's key to their record")
    out: dict[str, Any] = {}
    for key, rec in raw.items():
        rec = rec or {}
        if not isinstance(rec, dict):
            raise ConfigError(f"{PEOPLE_FILE}: {key}: must be a mapping")
        bad = set(rec) - set(PERSON_KEYS)
        if bad:
            raise ConfigError(f"{PEOPLE_FILE}: {key}: unknown keys {sorted(bad)} (one of {list(PERSON_KEYS)})")
        k = str(key).strip().lower()
        if not _PERSON_KEY.match(k):
            raise ConfigError(f"{PEOPLE_FILE}: {key!r}: a person's key is lowercase letters, digits, - and _")
        if k in out:
            raise ConfigError(f"{PEOPLE_FILE}: two people are {k!r}")
        ph = rec.get("phone") or {}
        if not isinstance(ph, dict) or set(ph) - {"notify", "platform"}:
            raise ConfigError(f"{PEOPLE_FILE}: {key}: phone: is {{notify, platform}}")
        out[k] = {**{x: rec[x] for x in ("say", "aliases", "role", "logins") if rec.get(x) not in (None, "")},
                  **{x: ph[x] for x in ("notify", "platform") if ph.get(x)}}
    return out


_PERSON_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def home_raw(config_dir: str | Path) -> dict[str, Any]:
    """voice/voice.yaml of a Homespeak config directory, with the agents (agents/<name>.yaml and its persona
    agents/<name>.md) and the voice devices (devices.yaml) put in as the voice server's `agents:`, `agent:` and
    `devices:`. The shared base prompt and the sounds ship with the code unless voice.yaml names its own."""
    from ..paths import APP_DIR
    cd = Path(config_dir).resolve()
    raw = yaml.safe_load((cd / VOICE_FILE).read_text()) or {}
    for k in ("agents", "agent", "devices"):
        if k in raw:
            raise ConfigError(f"{VOICE_FILE}: {k}: is not read here; agents are in agents/, devices in devices.yaml")
    from ..paths import data_dir
    raw.setdefault("server", {}).setdefault("data_dir", str(data_dir().resolve() / "voice"))
    raw.setdefault("prompt", str(APP_DIR / "prompts" / "base.md"))
    raw.setdefault("sounds", str(APP_DIR / "sounds.yaml"))
    if (cd / PEOPLE_FILE).exists():       # the page's people replace voice.yaml's `phones: people:` (devices stay)
        phones = raw.get("phones") or {}
        if not isinstance(phones, dict):
            raise ConfigError("phones: must be a mapping")
        raw["phones"] = {**phones, "people": people_file(yaml.safe_load((cd / PEOPLE_FILE).read_text()))}
    agents: dict[str, Any] = {}
    for f in sorted((cd / AGENTS_DIR).glob("*.yaml")):
        a = yaml.safe_load(f.read_text()) or {}
        if not isinstance(a, dict):
            raise ConfigError(f"{AGENTS_DIR / f.name}: must be a mapping")
        agents[f.stem] = {**a, "persona": str(f.with_suffix(".md"))}
    raw["agents"] = agents
    d = yaml.safe_load((cd / DEVICES_FILE).read_text()) if (cd / DEVICES_FILE).exists() else {}
    d = d or {}
    raw["agent"] = d.get("default_agent") or DEFAULT_AGENT
    devices: dict[str, Any] = {}
    display_screens: list[str] = []
    display_areas: dict[str, str] = {}
    # a voice name, and a screen name -> the devices.yaml device that has it now (a screen a voice record pairs by
    # `screen:` is that record's, as the page folds the pair into one device)
    voice_owners: dict[str, str] = {}
    screen_owners: dict[str, str] = {}
    for name, dev in (d.get("devices") or {}).items():
        dev = dev or {}
        caps = device_capabilities(name, dev)
        if "display" in caps:
            sid = str(dev.get("screen") or name).strip()
            if sid:
                display_screens.append(sid)
                screen_owners.setdefault(sid, str(name))
                area = dev.get("area") if dev.get("area") is not None else dev.get("room")
                if area not in (None, ""):
                    display_areas[sid] = str(area)
        if "voice" not in caps:
            continue
        vid = str(dev.get("voice_id") or name).strip()
        if not vid:
            raise ConfigError(f"devices.yaml: {name}: voice_id cannot be empty")
        if vid in devices:
            raise ConfigError(f"devices.yaml: two devices share voice id {vid!r}")
        voice_owners[vid] = str(name)
        if dev.get("screen") not in (None, ""):
            screen_owners[str(dev["screen"]).strip()] = str(name)
        entry: dict[str, Any] = {"capabilities": caps}
        if "area" in dev and dev["area"] is not None:
            entry["room"] = str(dev["area"])
        elif "room" in dev and dev["room"] is not None:
            entry["room"] = str(dev["room"])
        # a leftover `side:` (from before area was the only place a device has) is ignored, never an error
        for k in ("screen", "agent"):
            if k in dev and dev[k] not in (None, ""):
                entry[k] = dev[k]
        if isinstance(dev.get("name"), str) and dev["name"].strip():
            entry["label"] = dev["name"]
        for k in ("wake_sound", "wake_priority", "wake_bias_db", "earshot", "off"):
            if k in dev:
                entry[k] = dev[k]
        if "display" in caps and "screen" not in entry and (cd / "screens" / f"{name}.yaml").exists():
            entry["screen"] = str(name)
        devices[vid] = entry
    raw["devices"] = devices
    # every device in devices.yaml, whatever it has turned on: a paired token stays while its device does (#221)
    raw["_device_keys"] = [str(k) for k in (d.get("devices") or {})]
    raw["_voice_owners"] = voice_owners
    raw["_screen_owners"] = screen_owners
    if display_screens:
        raw["_display_screens"] = display_screens
    if display_areas:
        raw["_display_areas"] = display_areas
    return raw


def parse_wake_priority(value: Any, where: str = "device") -> int:
    """A device's `wake_priority:`: a whole number from -9 to 9 (missing or empty: 0)."""
    if value in (None, ""):
        return 0
    if isinstance(value, bool):
        raise ConfigError(f"{where}: wake_priority must be a whole number from -9 to 9 (got {value!r})")
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: wake_priority must be a whole number from -9 to 9 (got {value!r})") from None
    if n != value and str(n) != str(value).strip():
        raise ConfigError(f"{where}: wake_priority must be a whole number from -9 to 9 (got {value!r})")
    if not -9 <= n <= 9:
        raise ConfigError(f"{where}: wake_priority must be from -9 to 9 (got {n})")
    return n


def _wake_bias(value: Any, name: str) -> float:
    if value in (None, ""):
        return 0.0
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"device {name}: wake_bias_db must be a number of dB from -20 to 20 (got {value!r})") from None
    if isinstance(value, bool) or not -20 <= v <= 20:
        raise ConfigError(f"device {name}: wake_bias_db must be from -20 to 20 (got {value!r})")
    return v


def load_home(config_dir: str | Path, env: dict[str, str] | None = None) -> Config:
    """The voice server's config from a Homespeak config directory (see home_raw)."""
    cd = Path(config_dir).resolve()
    return load_config(cd / VOICE_FILE, env, raw=home_raw(cd))


def _label(v: Any) -> str:
    """A device's devices.yaml `name` as a reply says it: printable, one line, at most 40 characters, "" if none."""
    if not isinstance(v, str):
        return ""
    return " ".join("".join(c for c in v if c.isprintable()).split())[:40]


def load_config(path: str | Path, env: dict[str, str] | None = None, raw: dict[str, Any] | None = None) -> Config:
    path = Path(path).resolve()
    if raw is None:
        raw = yaml.safe_load(path.read_text()) or {}
    data = expand_env(raw, env)
    # a device's label is outside text (the web page, a pairing device): never ${VAR}-expanded, so it can't pull a
    # secret into the prompt
    raw_devices = raw.get("devices") if isinstance(raw.get("devices"), dict) else {}
    base = path.parent

    def rel(p: str) -> Path:
        q = Path(p)
        return q if q.is_absolute() else (base / q)

    ha = data.get("home_assistant") or {}
    brains = data.get("brains") or {}
    brain = data.get("brain")
    if not brain or brain not in brains:
        raise ConfigError(f"brain {brain!r} is not one of {sorted(brains)}")
    for name, b in brains.items():
        if b.get("kind") not in ("chain", "realtime", "text"):
            raise ConfigError(f"brain {name}: kind must be chain, realtime or text")
    fallback = data.get("fallback_brain")
    if fallback and fallback not in brains:
        raise ConfigError(f"fallback_brain {fallback!r} is not a brain")

    devices: dict[str, DeviceConfig] = {}
    screens: dict[str, str] = {}
    for name, d in (data.get("devices") or {}).items():
        if not d or "room" not in d:
            raise ConfigError(f"device {name}: needs a room")
        caps = device_capabilities(name, d) if ("capabilities" in d or "kind" in d) else ["voice"]
        # Paired screen from `screen:`, or the device itself when it has both voice and display capabilities.
        screen = d.get("screen") or (name if "display" in caps else None)
        try:
            ws = parse_wake_sound(d.get("wake_sound"), f"device {name}: wake_sound")
        except WakeSoundError as e:
            raise ConfigError(str(e)) from None
        dev = DeviceConfig(name=name, room=d["room"], screen=screen,
                           agent=d.get("agent") or None, capabilities=tuple(caps), wake_sound=ws,
                           wake_priority=parse_wake_priority(d.get("wake_priority"), f"device {name}"),
                           wake_bias_db=_wake_bias(d.get("wake_bias_db"), name),
                           earshot=str(d.get("earshot") or "").strip(), off=parse_off(d.get("off"), name),
                           label=_label((raw_devices.get(name) or {}).get("label")))
        devices[name] = dev
        if dev.screen:
            screens[dev.screen] = name
    for scr in data.get("_display_screens") or []:
        screens.setdefault(str(scr), "")

    t = data.get("turns") or {}
    turns = TurnsConfig(**{k: t[k] for k in TurnsConfig.__dataclass_fields__ if k in t})
    try:
        turns.min_wake_score = float(turns.min_wake_score)
    except (TypeError, ValueError):
        raise ConfigError(f"turns.min_wake_score must be a number from 0 to 1 (got {turns.min_wake_score!r})")
    if not 0 <= turns.min_wake_score <= 1:
        raise ConfigError(f"turns.min_wake_score must be from 0 to 1 (got {turns.min_wake_score})")
    for k in ("keep_audio_days", "keep_text_days"):
        try:
            v = float(getattr(turns, k))
        except (TypeError, ValueError):
            raise ConfigError(f"turns.{k} must be a number of days (got {getattr(turns, k)!r})")
        if v < 0:
            raise ConfigError(f"turns.{k} must be 0 or more (got {v:g})")
        setattr(turns, k, v)
    turns.wake_verify = str(turns.wake_verify).strip().lower() if turns.wake_verify is not False else "off"
    if turns.wake_verify not in ("off", "log", "enforce"):
        raise ConfigError(f"turns.wake_verify must be off, log or enforce (got {turns.wake_verify!r})")
    from .turnlog.cost import Prices
    try:
        Prices.from_config(data.get("costs"))          # the Reports pages' price list (#141), checked here
    except ValueError as e:
        raise ConfigError(str(e)) from None
    n = data.get("night") or {}
    if not isinstance(n, dict):
        raise ConfigError("night: must be a mapping with start and end (HH:MM)")
    night = NightConfig(**{k: n[k] for k in NightConfig.__dataclass_fields__ if k in n})
    try:
        night.start_min = clock_minutes(night.start, "night.start")
        night.end_min = clock_minutes(night.end, "night.end")
    except WakeSoundError as e:
        raise ConfigError(str(e)) from None
    server = data.get("server") or {}
    data_dir = rel(server.get("data_dir") or "data")
    public_url = (server.get("public_url") or "").rstrip("/")
    t = server.get("tls") or {}
    tls = TlsConfig(plain=_bool(t.get("plain"), True))
    if str(t.get("port", "")).strip().lower() not in ("", "off", "none", "0"):
        from urllib.parse import urlsplit
        hosts = t.get("hosts") or []
        if isinstance(hosts, str):
            hosts = [h.strip() for h in hosts.split(",") if h.strip()]
        pub = urlsplit(public_url).hostname if public_url else None
        tls = TlsConfig(port=int(t["port"]), plain=tls.plain,
                        hosts=list(dict.fromkeys([*hosts, *([pub] if pub else []), "localhost", "127.0.0.1"])),
                        cert=rel(t["cert"]) if t.get("cert") else data_dir / "tls" / "cert.pem",
                        key=rel(t["key"]) if t.get("key") else data_dir / "tls" / "key.pem")
    elif not tls.plain:
        raise ConfigError("server.tls.plain is false but there is no server.tls.port: nothing would be reachable")
    try:
        agents = parse_agents(data, rel, brains, {n: d.agent for n, d in devices.items() if d.agent},
                              (env if env is not None else os.environ).get("VOICE_DEVICE_AGENTS", ""))
    except AgentError as e:
        raise ConfigError(str(e)) from None
    for name, dev in devices.items():
        dev.agent = agents.devices.get(name)
    from .bugreport.report import BugReportsConfig, BugReportsError
    try:
        bug_reports = BugReportsConfig.parse(data.get("bug_reports"))
    except BugReportsError as e:
        raise ConfigError(str(e)) from None

    return Config(
        path=path,
        ha_url=(ha.get("url") or "").rstrip("/"),
        ha_token_env=ha.get("token_env", "HA_TOKEN"),
        entities_path=rel(ha.get("entities", "entities.yaml")),
        sounds_path=rel(data.get("sounds", "sounds.yaml")),
        brain=brain,
        fallback_brain=fallback,
        brains=brains,
        prompt_path=rel(data.get("prompt", "prompts/base.md")),
        devices=devices,
        screens=screens,
        turns=turns,
        night=night,
        timezone=data.get("timezone") or "UTC",
        data_dir=data_dir,
        listen_host=server.get("host") or "0.0.0.0",
        listen_port=int(server.get("port") or 8765),
        public_url=public_url,
        features=_people_checked(Features.parse(data)),
        tls=tls,
        agents=agents,
        raw=data,
        screen_areas={str(k): str(v) for k, v in (data.get("_display_areas") or {}).items()},
        device_keys=({str(k) for k in data["_device_keys"]} if isinstance(data.get("_device_keys"), list) else None),
        voice_owners={str(k): str(v) for k, v in (data.get("_voice_owners") or {}).items()},
        screen_owners={str(k): str(v) for k, v in (data.get("_screen_owners") or {}).items()},
        bug_reports=bug_reports,
    )
