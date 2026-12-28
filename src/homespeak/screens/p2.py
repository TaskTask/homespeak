# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Protocol 2 to a custom-firmware screen: the encoding, and a translator from the 1.0 frames `render()` builds.

Ported from homespeak-hardware `tools/protocol2/p2enc.py` (MIT, same owner), which is the reference and the source
of the firmware's golden fixtures: keep the two byte-identical (tests/test_screens_p2.py checks vendored fixtures).
The wire format is homespeak-hardware `docs/protocol-2.md`, section 6. `render()` stays the one source of truth: a
screen on protocol 2 gets the same frame, translated, so 1.0 and 2 show the same thing.

`Screen` keeps what a server keeps per screen: the layouts it holds (by FNV-1a hash), the page shown, its seq, the
last value sent per (slot, field), and per slot the 1.0 entity a tap or an open on it means.
"""
from __future__ import annotations

import struct

# ---------------------------------------------------------------- CBOR subset


def _head(major, n):
    if n < 0:
        raise ValueError(n)
    if n < 24:
        return bytes([major << 5 | n])
    if n < 0x100:
        return bytes([major << 5 | 24, n])
    if n < 0x10000:
        return bytes([major << 5 | 25]) + struct.pack(">H", n)
    if n < 0x100000000:
        return bytes([major << 5 | 26]) + struct.pack(">I", n)
    return bytes([major << 5 | 27]) + struct.pack(">Q", n)


def cbor(v):
    """The subset only: a bool, None, float or dict is a bug in the caller, not something to encode."""
    if isinstance(v, bool) or v is None:
        raise TypeError(f"not in the protocol 2 subset: {v!r}")
    if isinstance(v, int):
        return _head(0, v) if v >= 0 else _head(1, -1 - v)
    if isinstance(v, str):
        b = v.encode("utf-8")
        return _head(3, len(b)) + b
    if isinstance(v, (bytes, bytearray)):
        return _head(2, len(v)) + bytes(v)
    if isinstance(v, (list, tuple)):
        return _head(4, len(v)) + b"".join(cbor(x) for x in v)
    raise TypeError(f"not in the protocol 2 subset: {type(v).__name__}")


def decode(b, i=0):
    """Decodes one item (for dump and tests). Returns (value, next index)."""
    ib = b[i]
    major, ai = ib >> 5, ib & 31
    i += 1
    if ai < 24:
        n = ai
    elif ai <= 27:
        k = 1 << (ai - 24)
        n = int.from_bytes(b[i:i + k], "big")
        i += k
    else:
        raise ValueError("indefinite or reserved")
    if major == 0:
        return n, i
    if major == 1:
        return -1 - n, i
    if major in (2, 3):
        v = bytes(b[i:i + n])
        return (v if major == 2 else v.decode("utf-8")), i + n
    if major == 4:
        out = []
        for _ in range(n):
            x, i = decode(b, i)
            out.append(x)
        return out, i
    raise ValueError(f"major type {major} is not in the subset")


def fnv1a(b):
    h = 2166136261
    for c in b:
        h = ((h ^ c) * 16777619) & 0xFFFFFFFF
    return h


# ---------------------------------------------------------------- messages

LAYOUT, SHOW, STATE, DELTA, SCREEN, POPUP, FRAME, RELEASE = 1, 2, 3, 4, 5, 6, 7, 8
HELLO, NEED, ACK, RESYNC, TAP, OPEN, SLEEP, FRAME_ACK = 32, 33, 34, 35, 36, 37, 38, 39
GRID, GRID2, ENTITIES, THERMO, DATA, SCREENSAVER, DOORBELL, PHOTO = 1, 2, 3, 4, 5, 6, 7, 8
# The SD card cache (homespeak-hardware docs/protocol-2.md and docs/plans/2026-12-18-sd-cache.md): only to a screen
# whose hello caps say `cache`.
CACHE_PLAN, CACHE_PUT, FRAME_FROM_CACHE, CACHE_KEY = 9, 10, 11, 12
CACHE_STATE, CACHE_ACK, CACHE_MISS = 41, 42, 43
SET_PHOTOS = 1
CARD_READY, CARD_NONE, CARD_UNSUPPORTED, CARD_FAILED = 0, 1, 2, 3
CACHE_CHUNK = 4096
F_VALUE, F_SUB, F_LEVEL, F_ICON, F_COLOR, F_STATE, F_DETAIL, F_PERMILLE, F_SUMMARY, F_POINTS, F_LO, F_HI, \
    F_ACTIVE, F_ROWS = range(14)
K_DIM, K_TIMEOUT, K_DATE, K_CLOCK12H = 1, 2, 3, 4
# From the screen's file, not from a 1.0 payload; only to firmware whose hello caps say `layout`.
K_DENSITY, K_HOME_LAYOUT = 5, 6
P_LIGHT, P_SHUTTER, P_NOTIFY = 1, 2, 3


def layout_body(ptype, title, nav, body):
    """The hashed part of a layout: type, title, nav, body."""
    return cbor(ptype) + cbor(title) + cbor(nav) + cbor(body)


def msg_layout(page, body_bytes):
    """[1, page, hash, type, title, nav, body]: the array head says 7, then the body's four items."""
    return _head(4, 7) + cbor(LAYOUT) + cbor(page) + cbor(fnv1a(body_bytes)) + body_bytes


def msg_show(page, hsh, seq):
    return cbor([SHOW, page, hsh, seq])


def msg_changes(kind, page, seq, changes):
    return cbor([kind, page, seq, [list(c) for c in changes]])


def msg_screen(key, value):
    return cbor([SCREEN, key, value])


def msg_popup(kind, slot, fields):
    return cbor([POPUP, kind, slot, list(fields)])


def msg_release():
    """The server stops driving the screen on protocol 2: it goes back to 1.0 at once."""
    return cbor([RELEASE])


def msg_cache_plan(items, set_=SET_PHOTOS):
    """[9, set, [[id, size], ...]]: the items the screen should hold; it deletes the rest of that set."""
    return cbor([CACHE_PLAN, set_, [[bytes(i), int(n)] for i, n in items]])


def msg_cache_put(item_id, offset, data):
    return cbor([CACHE_PUT, bytes(item_id), offset, bytes(data)])


def msg_frame_from_cache(seq, item_id):
    return cbor([FRAME_FROM_CACHE, seq, bytes(item_id)])


def msg_cache_key(key):
    return cbor([CACHE_KEY, bytes(key)])


def msg_frame(seq, jpeg, chunk=8192):
    n = max(1, (len(jpeg) + chunk - 1) // chunk)
    return [cbor([FRAME, seq, i, n, jpeg[i * chunk:(i + 1) * chunk]]) for i in range(n)]


# ---------------------------------------------------------------- 1.0 fields to protocol 2 values

KINDS = {"delete": 0, "light": 1, "switch": 2, "shutter": 3, "button": 4, "text": 5, "input_sel": 6, "number": 7,
         "fan": 8, "media_pl": 9, "timer": 10}
SECTIONS = {"stats": 1, "status": 2, "trend": 3, "gauge": 4, "alerts": 5}
STATUS = {"up": 0, "warn": 1, "down": 2, "unknown": 3}
ALERTS = {"note": 0, "warning": 1, "serious": 2, "critical": 3}


def icon(field):
    """An NSPanel private-use glyph -> MDI index (the firmware's icon_to_mdi: cp + 0xF0001 - 0xE000, minus
    0xF0000); text in the icon's place stays text; empty is 0."""
    f = field.split("¬", 1)[0]  # "¬<n>": a grid font id, not part of the icon
    if len(f) == 1 and 0xE000 <= ord(f) <= 0xFDCF:
        return ord(f) - 0xE000 + 1
    return f if f else 0


def icon_only(field):
    """Where 1.0 takes only a glyph (nav, modes, status icons): text means none."""
    v = icon(field)
    return v if isinstance(v, int) else 0


def color(field, default=0xFFFF):
    try:
        v = int(field)
    except ValueError:
        return default
    return v if 0 <= v <= 0xFFFF else default


def num(field, default):
    try:
        return int(field)
    except ValueError:
        return default


def nl(s):
    return s.replace("\r\n", "\n").replace("\r", "\n")


def code(table, s):
    return table.get(s, s)


# ---------------------------------------------------------------- 1.0 pages -> (key, layout, state)
# A page is (key, ptype, title, nav, body, state, defaults, ents): `key` is what makes two layouts the same page (no
# values in it), `state` is {(slot, fid): value}, and `ents` is {slot: (1.0 entity, kind)}, what a tap or an open on
# that slot means. Icons and colours in a layout are the first ones seen for that key, and the state carries them
# again only when they differ.


class Slots:
    def __init__(self):
        self.n = 0

    def __call__(self):
        self.n += 1
        if self.n > 255:
            raise ValueError("more than 255 slots on a page")
        return self.n


def _nav(f, at, slots, state, defaults, ents):
    if f[at] == "delete" or not f[at + 1]:
        return []
    s = slots()
    ents[s] = (f[at + 1], "nav")
    ic, co = icon_only(f[at + 2]), color(f[at + 3])
    defaults[(s, F_ICON)], defaults[(s, F_COLOR)] = ic, co
    state[(s, F_ICON)], state[(s, F_COLOR)] = ic, co
    return [s, ic, co]


def list_page(card, f):
    """cardGrid / cardGrid2 / cardEntities entityUpd fields."""
    ptype = {"cardGrid": GRID, "cardGrid2": GRID2, "cardEntities": ENTITIES}[card]
    slots, state, defaults, ents = Slots(), {}, {}, {}
    nav = [_nav(f, 1, slots, state, defaults, ents), _nav(f, 7, slots, state, defaults, ents)]
    items, key_items = [], []
    for i in range(13, len(f) - 5, 6):
        typ, ent, ic, co, name, val = f[i:i + 6]
        s = slots()
        ents[s] = (ent, typ)
        ic, co = icon(ic), color(co)
        items.append([s, code(KINDS, typ), ic, co, nl(name)])
        key_items.append((typ, ent, nl(name)))
        defaults[(s, F_ICON)], defaults[(s, F_COLOR)], defaults[(s, F_VALUE)] = ic, co, ""
        state[(s, F_ICON)], state[(s, F_COLOR)], state[(s, F_VALUE)] = ic, co, nl(val)
    key = (card, f[0], f[2], f[8], tuple(key_items))
    return key, ptype, f[0], nav, items, state, defaults, ents


def thermo_page(f):
    slots, state, defaults, ents = Slots(), {}, {}, {}
    nav = [_nav(f, 1, slots, state, defaults, ents), _nav(f, 7, slots, state, defaults, ents)]
    i = 13
    ent, cur, target, st, mn, mx, step = f[i:i + 7]
    i += 7
    main = slots()
    ents[main] = (ent, "thermo")
    modes = []
    mode_state = []
    for _ in range(8):
        ic, co, active, mode = f[i:i + 4]
        i += 4
        if not mode:
            continue
        s = slots()
        ents[s] = (ent, "mode")
        modes.append([s, icon_only(ic), mode])
        mode_state.append((s, color(co), 1 if active == "1" else 0))
    lbl_cur, lbl_state, lbl_action, unit, target2, detail = f[i:i + 6]
    step_v = num(step, 5)
    body = [main, icon_only(unit), num(mn, 0), num(mx, 0), step_v if step_v > 0 else 5, 1 if detail == "0" else 0,
            lbl_cur, lbl_state, nl(lbl_action), modes]
    state[(main, F_VALUE)] = cur
    state[(main, F_STATE)] = nl(st)
    state[(main, F_HI)] = num(target, 0)
    state[(main, F_LO)] = num(target2, -1)
    defaults[(main, F_VALUE)], defaults[(main, F_STATE)], defaults[(main, F_HI)], defaults[(main, F_LO)] = "", "", 0, -1
    for s, co, active in mode_state:
        state[(s, F_COLOR)], state[(s, F_ACTIVE)] = co, active
        defaults[(s, F_COLOR)], defaults[(s, F_ACTIVE)] = 0, 0
    key = ("cardThermo", f[0], ent, tuple(m[2] for m in modes), tuple(body[1:9]), bool(nav[0]), bool(nav[1]))
    return key, THERMO, f[0], nav, body, state, defaults, ents


SECTION_FIELDS = {"stats": 8, "status": 4, "gauge": 7, "alerts": 4, "trend": 8}


class DataPage:
    """cardData arrives in pieces: the header (entityUpd), then each section (sectionUpd), then sparklines
    (trendUpd). The page's layout needs every section's items, so it is ready once each section has come once."""

    def __init__(self, f):
        self.f = f
        n = num(f[19], 0)
        self.types = f[20:20 + n][:4]
        self.sections = [None] * len(self.types)  # sectionUpd fields
        self.trends = {}  # (section, item) -> (lo, hi, points)

    def ready(self):
        return all(s is not None for s in self.sections)

    def build(self):
        f = self.f
        slots, state, defaults, ents = Slots(), {}, {}, {}
        nav = [_nav(f, 1, slots, state, defaults, ents), _nav(f, 7, slots, state, defaults, ents)]
        head = slots()
        ents[head] = (f[18], "header")
        state[(head, F_VALUE)] = num(f[16], 0)
        state[(head, F_LEVEL)] = num(f[17], 0)
        defaults[(head, F_VALUE)], defaults[(head, F_LEVEL)] = 0, 0
        sections, key_secs = [], []
        self.item_slot = {}
        for si, sf in enumerate(self.sections):
            typ, title, summary, cols, n = sf[1], sf[2], sf[3], num(sf[4], 0), num(sf[5], 0)
            ss = slots()
            state[(ss, F_SUMMARY)] = summary
            defaults[(ss, F_SUMMARY)] = ""
            items, key_items = [], []
            k = SECTION_FIELDS.get(typ, 0)
            rows = [sf[6 + k * j:6 + k * (j + 1)] for j in range(n)] if k else []
            if typ == "alerts":
                state[(ss, F_ROWS)] = [[code(ALERTS, r[1]), r[2], r[3]] for r in rows]
                defaults[(ss, F_ROWS)] = []
                rows = []
            for j, it in enumerate(rows):
                s = slots()
                ents[s] = (it[0], typ)
                self.item_slot[(si, j)] = s
                if typ in ("stats", "trend"):
                    lay = [s, icon_only(it[1]), it[2], it[4], 1 if typ == "stats" and it[7] == "1" else 0]
                    st = {F_VALUE: it[3], F_SUB: it[5]}
                    if typ == "stats":
                        st[F_LEVEL] = num(it[6], -1)
                    else:
                        st[F_DETAIL] = it[6]
                        st[F_LEVEL] = num(it[7], -1)
                elif typ == "status":
                    lay = [s, 0, it[2], ""]
                    st = {F_STATE: code(STATUS, it[1]), F_SUB: it[3]}
                else:  # gauge
                    lay = [s, 0, it[1], it[3]]
                    st = {F_VALUE: it[2], F_SUB: it[4], F_PERMILLE: num(it[5], -1), F_LEVEL: num(it[6], -1)}
                for fid, v in st.items():
                    state[(s, fid)] = v
                    defaults[(s, fid)] = {F_LEVEL: -1, F_PERMILLE: -1}.get(fid, "")
                items.append(lay)
                key_items.append(tuple(lay[1:]))
            sections.append([ss, code(SECTIONS, typ), title, cols, items])
            key_secs.append((typ, title, cols, tuple(key_items)))
        for (si, j), (lo, hi, pts) in self.trends.items():
            s = self.item_slot.get((si, j))
            if s is None:
                continue
            state[(s, F_LO)], state[(s, F_HI)], state[(s, F_POINTS)] = lo, hi, pts
        body = [f[13], num(f[14], -1), num(f[15], 0), head, sections]
        key = ("cardData", f[0], tuple(body[:3]), tuple(key_secs), bool(nav[0]), bool(nav[1]))
        return key, DATA, f[0], nav, body, state, defaults, ents


def points(csv):
    out = bytearray()
    for p in csv.split(",") if csv else []:
        v = num(p, -1)
        out.append(255 if v < 0 else min(v, 254))
    return bytes(out[:240])


def screensaver_page(weather, status):
    slots, state, defaults, ents = Slots(), {}, {}, {}
    wslots = []
    for i in range(0, len(weather) - 5, 6):
        _typ, ent, ic, co, name, val = weather[i:i + 6]
        s = slots()
        ents[s] = (ent, "weather")
        wslots.append(s)
        state[(s, F_VALUE)], state[(s, F_SUB)], state[(s, F_ICON)], state[(s, F_COLOR)] = val, name, icon(ic), color(co)
        defaults[(s, F_VALUE)], defaults[(s, F_SUB)], defaults[(s, F_ICON)], defaults[(s, F_COLOR)] = "", "", 0, 0xFFFF
    sslots = []
    for k in range(2):
        s = slots()
        sslots.append(s)
        at = k * 2
        state[(s, F_ICON)] = icon_only(status[at]) if at < len(status) else 0
        state[(s, F_COLOR)] = color(status[at + 1]) if at + 1 < len(status) else 0xFFFF
        defaults[(s, F_ICON)], defaults[(s, F_COLOR)] = 0, 0xFFFF
    key = ("screensaver", len(wslots))
    return key, SCREENSAVER, "", [], [wslots, sslots], state, defaults, ents


# The photo page (type 8): body [transition, show, weather slot, photo date slot, place slot]. `show` is bits for the
# overlay the screen draws itself: 1 the time, 2 the date (its own clock, as on the screensaver). The weather slot
# takes F_VALUE (temperature), F_ICON and F_COLOR; the other two F_VALUE text. Frames are the `frame` message.
PHOTO_TRANSITIONS = {"cut": 0, "dip": 1, "fade": 2}
SHOW_TIME, SHOW_DATE = 1, 2


def photo_page(transition, show, weather_icon, weather_color, weather_value, taken, place):
    slots, state, defaults, ents = Slots(), {}, {}, {}
    w, d, p = slots(), slots(), slots()
    ents[w] = ("", "weather")
    state[(w, F_VALUE)], state[(w, F_ICON)], state[(w, F_COLOR)] = weather_value, weather_icon, weather_color
    state[(d, F_VALUE)], state[(p, F_VALUE)] = taken, place
    defaults.update({(w, F_VALUE): "", (w, F_ICON): 0, (w, F_COLOR): 0xFFFF, (d, F_VALUE): "", (p, F_VALUE): ""})
    t = PHOTO_TRANSITIONS.get(transition, 1)
    key = ("photo", t, show)
    return key, PHOTO, "", [], [t, show, w, d, p], state, defaults, ents


# ---------------------------------------------------------------- the translator


class Screen:
    """What a protocol 2 server keeps for one screen. feed() takes one 1.0 payload and returns the protocol 2
    messages to send for it (often none)."""

    def __init__(self, cached=()):
        self.cached = set(cached)  # layout hashes the screen holds
        self.pages = {}           # page key -> (page id, layout bytes, hash)
        self.card = None           # 1.0 pageType
        self.shown = None          # page key shown
        self.seq = 0
        self.sent = {}             # (slot, fid) -> value, for the shown page
        self.data = None
        self.weather, self.status = None, ["", "", "", ""]
        self.settings = {}
        self.popup = None
        self.slot_of = {}          # 1.0 entity -> slot, on the shown page (for popups)
        self.ents = {}             # slot -> (1.0 entity, kind), on the shown page (for taps and opens)
        self.page_id = None        # the shown page's ID
        self._defer = False        # feed_frame: show once, at the end of the frame
        self._pending = None

    def _page(self, key, ptype, title, nav, body, defaults):
        """The page's layout as first seen: its icons and colours are the defaults its state is sent against."""
        if key in self.pages:
            return self.pages[key]
        lb = layout_body(ptype, title, nav, body)
        entry = (len(self.pages) % 256, lb, fnv1a(lb), defaults)
        self.pages[key] = entry
        return entry

    def _show(self, page):
        if self._defer:
            self._pending = page
            return []
        key, ptype, title, nav, body, state, defaults, ents = page
        pid, lb, h, defaults = self._page(key, ptype, title, nav, body, defaults)
        self.ents, self.page_id = ents, pid
        out = []
        if key != self.shown:
            if h not in self.cached:
                out.append(msg_layout(pid, lb))  # the answer to `need` (or pushed ahead)
                self.cached.add(h)
            out.append(msg_show(pid, h, self.seq + 1))
            self.seq += 1
            full = sorted((k, v) for k, v in state.items() if defaults.get(k) != v)
            out.append(msg_changes(STATE, pid, self.seq, [[s, fid, v] for (s, fid), v in full]))
            self.shown, self.sent = key, dict(state)
            return out
        changes = [[s, fid, v] for (s, fid), v in sorted(state.items()) if self.sent.get((s, fid)) != v]
        if not changes:
            return out  # nothing changed: nothing sent
        self.seq += 1
        out.append(msg_changes(DELTA, pid, self.seq, changes))
        self.sent.update(state)
        return out

    def show_page(self, page):
        """A page built here rather than translated from 1.0 (the photo page): show it, or send what changed."""
        self.card = None
        return self._show(page)

    def _setting(self, key, value):
        if self.settings.get(key) == value:
            return []
        self.settings[key] = value
        return [msg_screen(key, value)]

    def layout(self, density, home_layout):
        """Screen keys 5 and 6 from the screen's file (`density`, `home_layout`): sent when they differ from what
        the screen was last sent, so once after each hello and again when the file changes them."""
        return (self._setting(K_DENSITY, 1 if density == "compact" else 0)
                + self._setting(K_HOME_LAYOUT, 1 if home_layout == "split" else 0))

    def feed(self, payload):
        kw, *f = payload.split("~")
        if kw == "pageType" and f:
            self.card = f[0]
            self.popup = f[0] if f[0].startswith("popup") else None
            if f[0] == "cardData":
                self.data = None
            return []
        if kw == "entityUpd" and len(f) >= 13:
            if self.card in ("cardGrid", "cardGrid2", "cardEntities"):
                page = list_page(self.card, f)
                self.slot_of = {f[i + 1]: page[4][(i - 13) // 6][0] for i in range(13, len(f) - 5, 6)}
                return self._show(page)
            if self.card == "cardThermo" and len(f) >= 58:
                page = thermo_page(f)
                self.slot_of = {f[13]: page[4][0]}
                return self._show(page)
            if self.card == "cardData" and len(f) >= 21:
                old = self.data
                self.data = DataPage(f)
                if old is not None and old.types == self.data.types:
                    self.data.sections, self.data.trends = old.sections, old.trends
                return self._show(self.data.build()) if self.data.ready() else []
            if self.card == "cardDoorbell":
                page = (("cardDoorbell", f[0], f[13] if len(f) > 13 else "30"), DOORBELL, f[0], [],
                        [num(f[13], 30) if len(f) > 13 else 30], {}, {}, {})
                return self._show(page)
            return []
        if kw == "sectionUpd" and self.data is not None and len(f) >= 6:
            i = num(f[0], -1)
            if 0 <= i < len(self.data.sections) and f[1] == self.data.types[i]:
                self.data.sections[i] = f
                return self._show(self.data.build()) if self.data.ready() else []
            return []
        if kw == "trendUpd" and self.data is not None and len(f) >= 5:
            self.data.trends[(num(f[0], -1), num(f[1], -1))] = (f[2], f[3], points(f[4]))
            return self._show(self.data.build()) if self.data.ready() else []
        if kw == "weatherUpdate":
            self.weather = f
            return self._show(screensaver_page(f, self.status)) if self.card == "screensaver" else []
        if kw == "statusUpdate":
            self.status = (f + ["", "", "", ""])[:4]
            if self.card == "screensaver" and self.weather is not None:
                return self._show(screensaver_page(self.weather, self.status))
            return []
        if kw == "time":
            if f and f[0][-2:].upper() in ("AM", "PM"):
                return self._setting(K_CLOCK12H, 1)
            return self._setting(K_CLOCK12H, 0) if f else []
        if kw == "date" and f:
            return self._setting(K_DATE, f[0])
        if kw == "dimmode" and len(f) >= 2:
            v = [num(f[0], 10), num(f[1], 100)] + ([color(f[2], 6371)] if len(f) > 2 and f[2] else [])
            return self._setting(K_DIM, v)
        if kw == "timeout" and f:
            return self._setting(K_TIMEOUT, num(f[0], 20))
        if kw == "entityUpdateDetail" and f:
            if self.popup == "popupNotify":
                return [msg_popup(P_NOTIFY, 0, f)]
            kind = {"popupLight": P_LIGHT, "popupShutter": P_SHUTTER}.get(self.popup or "")
            if kind and f[0] in self.slot_of:
                return [msg_popup(kind, self.slot_of[f[0]], f[1:])]
            return []
        return []

    def open_popup(self, page):
        """The screen opened a popup itself (1.0 has no pageType for it)."""
        self.popup = page

    def feed_frame(self, payloads):
        """A whole rendered frame (every 1.0 message for the page on screen): one show or one delta for the page,
        however many sectionUpd and trendUpd it holds. A screensaver frame without weather is the clock alone."""
        self._defer, self._pending = True, None
        out = []
        try:
            for p in payloads:
                out += self.feed(p)
        finally:
            self._defer = False
        page = self._pending
        if page is None and self.card == "screensaver":
            page = screensaver_page(self.weather or [], self.status)
        if page is not None:
            out += self._show(page)
        return out

    def resync(self):
        """The shown page's whole state again (the screen asked: a gap, or a message it refused)."""
        if self.shown is None:
            return []
        pid, _, _, defaults = self.pages[self.shown]
        self.seq += 1
        full = sorted((k, v) for k, v in self.sent.items() if defaults.get(k) != v)
        return [msg_changes(STATE, pid, self.seq, [[s, fid, v] for (s, fid), v in full])]

    def need(self, hsh):
        """The screen lacks a layout: send it, then (if it is the shown page) its state."""
        for key, (pid, lb, h, _) in self.pages.items():
            if h == hsh:
                self.cached.add(h)
                return [msg_layout(pid, lb)] + (self.resync() if key == self.shown else [])
        return []

    def hello(self, hashes):
        """The screen (re)connected holding these layouts: the next frame shows its page again."""
        self.cached = set(hashes)
        self.shown, self.sent, self.ents, self.page_id = None, {}, {}, None
        self.settings = {}


# ---------------------------------------------------------------- fixtures

FIXTURES = ["grid_bedroom", "grid_bathroom", "entities_shades", "thermo_ac", "thermo_floor", "screensaver"]


# ---------------------------------------------------------------- from the screen

SENSOR = 40
# `sensor` kinds ([40, kind, value]): lux in hundredths (the subset has no floats; only a screen with a light sensor
# sends it), backlight 0-100 % as applied, Wi-Fi RSSI in dBm (live), uptime in seconds (reserved, not sent yet).
SENSOR_LUX, SENSOR_BACKLIGHT, SENSOR_RSSI, SENSOR_UPTIME = 1, 2, 3, 4


def sensor_reading(msg):
    """`[40, kind, value]` as (our key, value), or None for a kind this server doesn't know or a value out of range
    (ignored, so firmware can add kinds)."""
    if len(msg) < 3 or any(not isinstance(x, int) or isinstance(x, bool) for x in msg[1:3]):
        return None
    kind, v = msg[1], msg[2]
    if kind == SENSOR_LUX and 0 <= v <= 20_000_000:          # the VEML7700 reads up to about 120 klx
        return "lux", round(v / 100, 2)
    if kind == SENSOR_BACKLIGHT and 0 <= v <= 100:
        return "backlight", v
    if kind == SENSOR_RSSI and -127 <= v < 0:
        return "rssi", v
    if kind == SENSOR_UPTIME and v >= 0:
        return "uptime", v
    return None


class P2Error(ValueError):
    pass


def parse(b):
    """One message from the screen: a list whose first item is its kind. Raises P2Error on anything else."""
    try:
        v, end = decode(bytes(b))
    except (IndexError, ValueError, RecursionError, struct.error) as e:
        raise P2Error(f"bad CBOR: {e}") from None
    if end != len(b) or not isinstance(v, list) or not v or not isinstance(v[0], int):
        raise P2Error("not a protocol 2 message")
    return v


def kind_of(b):
    """The kind of an encoded message without decoding it all (0 when it is not an array of a uint)."""
    if len(b) < 2 or not 0x80 <= b[0] <= 0x97:
        return 0
    if b[1] < 24:
        return b[1]
    return b[2] if b[1] == 0x18 and len(b) > 2 else 0


def read_p2(data):
    """Messages back to back, each after its length as 2 bytes big-endian (the fixtures' .p2 files)."""
    out, i = [], 0
    while i < len(data):
        n = struct.unpack(">H", data[i:i + 2])[0]
        out.append(data[i + 2:i + 2 + n])
        i += 2 + n
    return out
