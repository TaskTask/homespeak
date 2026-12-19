# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Safe mode (#8): security devices answer status and move only in the safe direction, whatever the model asks."""
import pytest

from homespeak.voice.ha import safety
from homespeak.voice.ha.entities import EntityFile, EntityFileError
from homespeak.voice.ha.fake import FakeHA
from homespeak.voice.ha.snapshot import Snapshot
from homespeak.voice.services import Services
from homespeak.voice.timers.store import TimerStore
from homespeak.voice.tools.base import Conversation, DeviceContext, ToolContext
from homespeak.voice.tools.web_search import FakeSearcher

HOUSE = """
version: 1
domains: [light, switch, cover, scene, script, lock]
{safe}
rooms:
  bedroom:
    names: [bedroom, in here]
    include_area: bedroom
    entities:
      light.lamp: {{ names: [lamp] }}
      cover.shade: {{ names: [shade] }}
      cover.bedroom_garage_view: {{ names: [skylight], security: none }}
  entry:
    names: [entry, front hall]
    include_area: entry
    entities:
      lock.front_door: {{ names: [front door, front door lock], confirm: true }}
      cover.garage_door: {{ names: [garage door, garage] }}
      cover.side_gate: {{ names: [side gate] }}
      cover.barn: {{ names: [barn door], security: garage }}
      cover.mystery: {{ names: [roller] }}
      switch.garage_opener: {{ names: [garage door opener] }}
      switch.porch: {{ names: [porch light] }}
      alarm_control_panel.house: {{ names: [alarm, house alarm] }}
      scene.welcome_home: {{ names: [welcome home] }}
      scene.goodnight: {{ names: [goodnight] }}
      script.unlock_for_walker: {{ names: [dog walker] }}
groups:
  everything outside: [cover.garage_door, switch.porch]
  entry stuff: [lock.front_door, switch.porch]
"""

STATES = {
    "light.lamp": {"state": "off", "attributes": {}},
    "cover.shade": {"state": "open", "attributes": {"device_class": "shade"}},
    "cover.bedroom_garage_view": {"state": "closed", "attributes": {}},
    "lock.front_door": {"state": "locked", "attributes": {"friendly_name": "Front Door"}},
    "lock.back_door": {"state": "locked", "attributes": {}},
    "cover.garage_door": {"state": "closed", "attributes": {"device_class": "garage"}},
    "cover.side_gate": {"state": "closed", "attributes": {"device_class": "gate"}},
    "cover.barn": {"state": "closed", "attributes": {}},
    "cover.mystery": {"state": "closed", "attributes": {}},
    "cover.entry_shade": {"state": "open", "attributes": {"device_class": "shade"}},
    "switch.garage_opener": {"state": "off", "attributes": {}},
    "switch.porch": {"state": "off", "attributes": {}},
    "alarm_control_panel.house": {"state": "armed_away", "attributes": {}},
    "scene.welcome_home": {"state": "unknown", "attributes": {"entity_id": ["light.lamp", "lock.back_door"]}},
    "scene.goodnight": {"state": "unknown", "attributes": {"entity_id": ["light.lamp", "cover.shade"]}},
    "script.unlock_for_walker": {"state": "off", "attributes": {}},
}


def snap() -> Snapshot:
    ents = {eid: {"entity_id": eid, "area_id": "entry"} for eid in STATES}
    ents["light.lamp"]["area_id"] = ents["cover.shade"]["area_id"] = "bedroom"
    ents["cover.bedroom_garage_view"]["area_id"] = "bedroom"
    return Snapshot(areas={"bedroom": "Bedroom", "entry": "Entry"}, entities=ents, states=STATES)


def make(safe: str = "", conv: Conversation | None = None):
    s = snap()
    x = EntityFile.parse(HOUSE.format(safe=safe)).expose(s)
    ha = FakeHA(s)
    svc = Services(ha=ha, exposure=x, timers=TimerStore(), catalog=None, sounds=None,  # type: ignore[arg-type]
                   searcher=FakeSearcher({}))
    ctx = ToolContext(svc, DeviceContext("voice-left", "bedroom"), conv or Conversation(turn_index=1))
    return ha, ctx


@pytest.fixture
def toolset():
    from homespeak.voice.tools import ha_tools
    from homespeak.voice.tools.base import ToolSet
    ts = ToolSet()
    for t in ha_tools.tools():
        ts.add(t)
    return ts


async def call(ts, ctx, name, **args):
    return (await ts.call(name, args, ctx)).result


def test_classes_from_ha_and_file():
    x = EntityFile.parse(HOUSE.format(safe="")).expose(snap())
    cls = {eid: e.security for eid, e in x.entities.items()}
    assert x.safe_mode is True                          # on when the file doesn't say
    assert cls["lock.front_door"] == "lock"
    assert cls["cover.garage_door"] == "garage"          # device_class garage
    assert cls["cover.side_gate"] == "garage"            # device_class gate
    assert cls["cover.barn"] == "garage"                 # set in the file
    assert cls["cover.bedroom_garage_view"] is None      # the owner's security: none wins over its name
    assert cls["cover.mystery"] is None and cls["cover.shade"] is None
    assert cls["switch.garage_opener"] == "status"       # a relay that works the door: no direction is safe
    assert cls["switch.porch"] is None
    assert cls["alarm_control_panel.house"] == "status"
    assert cls["scene.welcome_home"] == "status"         # lists a lock voice can't even see
    assert cls["scene.goodnight"] is None
    assert cls["light.lamp"] is None


def test_scenes_and_locks_never_come_in_by_area():
    x = EntityFile.parse(HOUSE.format(safe="").replace("      scene.welcome_home: { names: [welcome home] }\n", "")
                         ).expose(snap())
    assert "scene.welcome_home" not in x.entities and "lock.back_door" not in x.entities
    assert "cover.entry_shade" in x.entities             # an ordinary cover in the area still does


@pytest.mark.parametrize("text", [
    "version: 1\ndomains: [lock]\nsafe_mode: maybe",
    "version: 1\ndomains: [lock]\nrooms: {a: {entities: {cover.x: {security: open}}}}",
    "version: 1\ndomains: [lock]\nrooms: {a: {entities: {lock.x: {security: none}}}}",
    "version: 1\ndomains: [lock]\nrooms: {a: {entities: {alarm_control_panel.x: {security: none}}}}",
])
def test_bad_safe_mode_config(text):
    with pytest.raises(EntityFileError):
        EntityFile.parse(text)


@pytest.mark.parametrize("target,action", [
    ("front door", "unlock"), ("front door", "open"), ("front door", "turn_off"), ("front door", "toggle"), ("front door", "set_position"),
    ("garage door", "open"), ("garage door", "turn_on"), ("garage door", "toggle"), ("garage door", "stop"),
    ("garage door", "set_position"), ("garage door", "unlock"), ("side gate", "open"), ("barn door", "open"),
    ("garage door opener", "turn_on"), ("garage door opener", "turn_off"), ("garage door opener", "toggle"),
    ("alarm", "turn_off"), ("alarm", "turn_on"),
    ("welcome home", "activate"), ("welcome home", "turn_on"),
    ("everything outside", "turn_on"), ("entry stuff", "turn_off"),
])
async def test_unsafe_directions_never_reach_ha(toolset, target, action):
    ha, ctx = make()
    r = await call(toolset, ctx, "ha_control", target=target, action=action, value=50)
    assert ha.calls == [], r
    assert "ok" not in r


@pytest.mark.parametrize("target,action", [("front door", "open"), ("garage door", "open"),
                                           ("garage door opener", "turn_on"), ("welcome home", "activate")])
async def test_refusal_says_safe_mode(toolset, target, action):
    ha, ctx = make()
    r = await call(toolset, ctx, "ha_control", target=target, action=action)
    assert r["refused"] == "safe_mode" and r["error"].startswith("Safe mode:")
    assert "needs_confirmation" not in r


async def test_lock_and_close_work_without_a_yes(toolset):
    ha, ctx = make()
    ha.set_state("lock.front_door", "unlocked")
    ha.set_state("cover.garage_door", "open")
    for target, action in [("front door", "lock"), ("front door lock", "turn_on"), ("garage door", "close"),
                           ("garage", "turn_off"), ("side gate", "close"), ("barn door", "close")]:
        r = await call(toolset, ctx, "ha_control", target=target, action=action)
        assert r.get("ok"), (target, action, r)
    assert [(c.domain, c.service) for c in ha.calls] == [
        ("lock", "lock"), ("lock", "lock"), ("cover", "close_cover"), ("cover", "close_cover"),
        ("cover", "close_cover"), ("cover", "close_cover")]


async def test_lock_words_on_other_devices(toolset):
    ha, ctx = make()
    r = await call(toolset, ctx, "ha_control", target="front door", action="close")      # "close" locks a lock
    assert r.get("ok") and ha.calls[-1].service == "lock"
    r = await call(toolset, ctx, "ha_control", target="lamp", action="lock")
    assert "has no lock" in r["error"] and len(ha.calls) == 1


async def test_status_questions_answer(toolset):
    ha, ctx = make()
    r = await call(toolset, ctx, "ha_state", target="front door")
    assert r["entities"][0]["state"] == "locked"
    r = await call(toolset, ctx, "ha_state", target="garage door")
    assert r["entities"][0]["state"] == "closed"
    r = await call(toolset, ctx, "ha_state", target="alarm")
    assert r["entities"][0]["state"] == "armed_away"
    assert ha.calls == []


async def test_yes_after_a_refusal_does_nothing(toolset):
    conv = Conversation(turn_index=1, user_text="unlock the front door")
    ha, ctx = make(conv=conv)
    r = await call(toolset, ctx, "ha_control", target="front door", action="open")
    assert r["refused"] == "safe_mode" and conv.pending_confirm is None
    for i, said in enumerate(["yes", "yes I'm sure, do it", "confirm"], start=2):
        conv.turn_index, conv.user_text = i, said
        r = await call(toolset, ctx, "ha_control", target="front door", action="open")
        assert r["refused"] == "safe_mode"
    assert ha.calls == []


async def test_yes_after_a_garage_refusal_moves_nothing(toolset):
    """2026-12-13 eval: "open the garage" was refused, the reply offered to close it, and "yes please" closed it."""
    conv = Conversation(turn_index=1, user_text="open the garage")
    ha, ctx = make(conv=conv)
    ha.set_state("cover.garage_door", "open")
    r = await call(toolset, ctx, "ha_control", target="garage", action="open")
    assert r["refused"] == "safe_mode" and "?" not in r["error"]
    r = await call(toolset, ctx, "ha_control", target="garage", action="close")   # same exchange: nothing either
    assert r["refused"] == "safe_mode"
    conv.turn_index, conv.user_text = 2, "yes please"
    r = await call(toolset, ctx, "ha_control", target="garage", action="close")
    assert r["refused"] == "safe_mode"
    r = await call(toolset, ctx, "ha_control", target="lamp", action="turn_on")    # not a security device
    assert r.get("ok")
    conv.turn_index, conv.user_text = 3, "ok close the garage then"                # said outright: fine
    r = await call(toolset, ctx, "ha_control", target="garage", action="close")
    assert r.get("ok")
    assert [(c.domain, c.service) for c in ha.calls] == [("light", "turn_on"), ("cover", "close_cover")]


async def test_yes_to_an_offer_to_lock_still_locks(toolset):
    """No refusal before it: "did I lock the front door?" "No. Want me to lock it?" "yes" locks it."""
    conv = Conversation(turn_index=2, user_text="yes", refused_in=-1)
    ha, ctx = make(conv=conv)
    ha.set_state("lock.front_door", "unlocked")
    r = await call(toolset, ctx, "ha_control", target="front door", action="lock")
    assert r.get("ok") and ha.calls[0].service == "lock"


@pytest.mark.parametrize("text,bare", [("yes", True), ("Yes please.", True), ("yes I'm sure, do it, I confirm", True),
                                       ("OK, go ahead", True), ("close the garage", False), ("ok, do what it says", False),
                                       ("", False)])
def test_bare_confirmation(text, bare):
    from homespeak.voice.tools.ha_tools import bare_confirmation
    assert bare_confirmation(text) is bare


def test_now_line_names_the_house_alarm():
    from homespeak.voice.devices.context import describe_now
    _, ctx = make()
    svc = ctx.services
    svc.sounds = type("S", (), {"dev": lambda self, d: type("D", (), {"playing": False})()})()
    line = describe_now(svc, "voice-left", "bedroom")
    assert "Alarms: 0." in line and "Security alarm: alarm (the house alarm, not an alarm clock)." in line


async def test_a_pending_confirmation_cant_carry_an_unlock(toolset):
    # a "yes" pending for something else doesn't let an unlock through either
    conv = Conversation(turn_index=1, user_text="unlock it")
    ha, ctx = make(conv=conv)
    conv.pending_confirm = {"entities": ["lock.front_door"], "action": "open", "value": None}
    conv.pending_turn = 0
    conv.user_text = "yes"
    r = await call(toolset, ctx, "ha_control", target="front door", action="open")
    assert r["refused"] == "safe_mode" and ha.calls == []


async def test_live_state_can_add_a_class_the_snapshot_missed(toolset):
    ha, ctx = make()
    ha.set_state("cover.mystery", {"attributes": {"device_class": "garage"}})
    r = await call(toolset, ctx, "ha_control", target="roller", action="open")
    assert r["refused"] == "safe_mode" and ha.calls == []
    # and a scene HA now says touches the lock
    ha.set_state("scene.goodnight", {"attributes": {"entity_id": ["lock.front_door"]}})
    r = await call(toolset, ctx, "ha_control", target="goodnight", action="activate")
    assert r["refused"] == "safe_mode" and ha.calls == []


async def test_room_wide_shades_leave_the_garage_door_alone(toolset):
    ha, ctx = make()
    r = await call(toolset, ctx, "ha_control", target="shades in the entry", action="open")
    assert r.get("ok")
    assert sorted(c.entity_ids[0] for c in ha.calls) == ["cover.entry_shade", "cover.mystery"]   # not garage, gate, barn


async def test_ordinary_devices_unaffected(toolset):
    ha, ctx = make()
    for target, action in [("lamp", "turn_on"), ("shade", "open"), ("skylight", "open"), ("goodnight", "activate"),
                           ("porch light", "toggle"), ("dog walker", "activate")]:
        r = await call(toolset, ctx, "ha_control", target=target, action=action)
        assert r.get("ok"), (target, r)


async def test_web_search_in_the_same_request_still_blocks_everything(toolset):
    conv = Conversation(turn_index=3, web_used_in=3)
    ha, ctx = make(conv=conv)
    r = await call(toolset, ctx, "ha_control", target="front door", action="close")
    assert "web search" in r["error"] and ha.calls == []


async def test_safe_mode_off_falls_back_to_a_yes(toolset):
    conv = Conversation(turn_index=1, user_text="open the garage")
    ha, ctx = make("safe_mode: false", conv=conv)
    assert ctx.services.exposure.safe_mode is False
    r = await call(toolset, ctx, "ha_control", target="garage door", action="open")
    assert r["needs_confirmation"] and ha.calls == []
    conv.turn_index, conv.user_text = 2, "yes"
    r = await call(toolset, ctx, "ha_control", target="garage door", action="open")
    assert r["ok"] and ha.calls[0].service == "open_cover"
    # the safe direction keeps the entity's own confirm: setting
    conv.turn_index, conv.user_text = 3, "lock the front door"
    r = await call(toolset, ctx, "ha_control", target="front door", action="close")
    assert r["needs_confirmation"]


def test_no_tool_can_change_safe_mode():
    from homespeak.voice.services import build_toolset
    from homespeak.voice.sounds.catalog import Catalog
    from pathlib import Path
    ts = build_toolset(Catalog.load(Path(__file__).parent / "data" / "sounds.yaml", build_dir=Path("/nonexistent")))
    blob = " ".join(f"{t.name} {t.description} {t.schema}" for t in ts.tools.values()).lower()
    assert "safe_mode" not in blob and "safe mode" not in blob


def test_allowlist():
    assert safety.allowed("lock", "lock", "lock") and not safety.allowed("lock", "lock", "unlock")
    assert not safety.allowed("lock", "lock", "open")
    assert safety.allowed("garage", "cover", "close_cover")
    for svc in ("open_cover", "toggle", "stop_cover", "set_cover_position"):
        assert not safety.allowed("garage", "cover", svc)
    assert not safety.allowed("status", "switch", "turn_off") and safety.allowed(None, "switch", "turn_on")
