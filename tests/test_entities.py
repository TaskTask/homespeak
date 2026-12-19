# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
import pytest

from homespeak.voice.ha.entities import EntityFile, EntityFileError, normalize
from homespeak.voice.ha.resolver import Resolver


def ids(r):
    return sorted(e.entity_id for e in (r.entities or r.candidates))


def test_area_include_and_exclude(exposure):
    bed = {e.entity_id for e in exposure.in_room("bedroom")}
    assert "light.bedroom_main" in bed                 # from the area include
    assert "sensor.lamp_battery" not in bed            # excluded by glob
    assert "switch.bedroom_plug_2" not in bed          # excluded by id
    assert "lock.bedroom_door" not in bed              # locks never come in by area
    assert "media_player.tv" not in bed                # not an allowed domain
    assert "light.unlisted" not in exposure.entities   # not listed, not in an included area


def test_device_area_inherited(exposure):
    assert exposure.entities["light.vanity"].room == "bathroom"   # area from its device
    assert exposure.entities["switch.towel"].names == ["Towel Warmer"]   # friendly name when unnamed


def test_flags(exposure):
    assert exposure.entities["lock.front"].read_only
    assert exposure.entities["cover.garage"].confirm
    assert exposure.problems == []


def test_problems(snapshot):
    ef = EntityFile.parse("""
version: 1
domains: [light]
rooms:
  a: { include_area: nowhere, entities: { light.ghost: {names: [x]}, light.lamp_left: {names: [x]} } }
groups: { g: [light.missing] }
""")
    p = " | ".join(ef.expose(snapshot).problems)
    assert "nowhere" in p and "light.ghost" in p and "light.missing" in p and "used by" in p


@pytest.mark.parametrize("text", ["version: 2\ndomains: [light]", "version: 1\ndomains: []",
                                  "version: 1\ndomains: [light]\nrooms: {a: {entities: {nodot: {}}}}",
                                  "version: 1\ndomains: [light]\nrooms: {a: {entities: {light.x: {bogus: 1}}}}"])
def test_invalid_files(text):
    with pytest.raises(EntityFileError):
        EntityFile.parse(text)


def test_normalize():
    assert normalize("The  Left-Lamp!") == "left lamp"
    assert normalize("the a lamp") == "lamp"


@pytest.mark.parametrize("target,room,device,status,expect", [
    ("my lamp", "bedroom", "voice-left", "ok", ["light.lamp_left"]),
    ("my lamp", "bedroom", "voice-right", "ok", ["light.lamp_right"]),
    ("my lamp", "bedroom", "voice-mac", "ambiguous", ["light.lamp_left", "light.lamp_right"]),  # not its lamp
    ("the lamp", "bedroom", "voice-left", "ambiguous", ["light.lamp_left", "light.lamp_right"]),
    ("Jordan's lamp", "bedroom", "voice-right", "ok", ["light.lamp_left"]),
    ("the blinds", "bedroom", None, "ok", ["cover.shade"]),
    ("all bedroom lights", "bedroom", None, "ok", ["light.bedroom_main", "light.lamp_left", "light.lamp_right"]),
    ("bathroom lights", "bedroom", None, "ok", ["light.bath_main", "light.vanity"]),
    ("the lights in the bathroom", "bedroom", None, "ok", ["light.bath_main", "light.vanity"]),
    ("the lights", "bedroom", None, "ok", ["light.bedroom_main", "light.lamp_left", "light.lamp_right"]),
    ("lights in here", "bathroom", None, "ok", ["light.bath_main", "light.vanity"]),
    ("everything in the bathroom", "bedroom", None, "ok", ["light.bath_main", "light.vanity"]),   # = its lights
    ("everything", "bedroom", None, "whole_house", []),              # no room named: never the whole house
    ("all the lights", "bedroom", None, "whole_house", []),          # one room at a time (the owner, Dec 18)
    ("every light", None, None, "whole_house", []),
    ("all of the lights in the house", "bedroom", None, "whole_house", []),
    ("all lights", "bathroom", None, "whole_house", []),
    ("all the lights in the bathroom", "bedroom", None, "ok", ["light.bath_main", "light.vanity"]),
    ("all the lights in here", "bathroom", None, "ok", ["light.bath_main", "light.vanity"]),
    ("vanity", "bedroom", None, "ok", ["light.vanity"]),
    ("vanety", "bedroom", None, "ok", ["light.vanity"]),           # fuzzy
    ("garage door", "bedroom", None, "ok", ["cover.garage"]),
    ("hall light", "bedroom", None, "none", []),                     # exists in HA but not exposed
    ("the tv", "bedroom", None, "none", []),
    ("", "bedroom", None, "none", []),
])
def test_resolve(exposure, target, room, device, status, expect):
    r = Resolver(exposure).resolve(target, room, device)
    assert r.status == status, r
    assert ids(r) == expect


def test_repo_entities_yaml_against_snapshot():
    from pathlib import Path
    from homespeak.voice.ha.snapshot import Snapshot
    root = Path(__file__).parent.parent
    x = EntityFile.load(root / "evals/house/entities.yaml").expose(Snapshot.load(root / "evals/ha/snapshot.json"))
    assert x.problems == []
    r = Resolver(x).resolve("my lamp", "bedroom", "voice-jordan")
    assert ids(r) == ["light.bedside_lamp_north"]


KITCHEN_LIGHTS = ["light.kitchen_cabinet_lights", "light.kitchen_island_light", "light.kitchen_overhead_lights",
                  "light.kitchen_sink_lamp"]


@pytest.mark.parametrize("target,room", [
    ("the kitchen lights", None),            # the Talk page: no room of its own
    ("the kitchen lights", "bedroom"),
    ("kitchen lights", "bedroom"),
    ("the lights in the kitchen", None),
    ("the kitchen", "bedroom"),              # a bare room means its lights
])
def test_repo_kitchen_lights_are_its_lights_not_its_speaker(target, room):
    """"Turn on the kitchen lights" said anywhere: every kitchen light, never the kitchen speaker (Dec 18: the
    kitchen held only the speaker, so voice said it had no kitchen lights)."""
    from pathlib import Path
    from homespeak.voice.ha.snapshot import Snapshot
    root = Path(__file__).parent.parent
    x = EntityFile.load(root / "evals/house/entities.yaml").expose(Snapshot.load(root / "evals/ha/snapshot.json"))
    r = Resolver(x).resolve(target, room, "web")
    assert r.status == "ok", r
    assert ids(r) == KITCHEN_LIGHTS


def test_repo_sink_lights_in_the_bathroom_stay_the_vanity():
    from pathlib import Path
    from homespeak.voice.ha.snapshot import Snapshot
    root = Path(__file__).parent.parent
    x = EntityFile.load(root / "evals/house/entities.yaml").expose(Snapshot.load(root / "evals/ha/snapshot.json"))
    for t in ("sink light", "sink lights"):
        assert ids(Resolver(x).resolve(t, "bathroom", "voice-jordan")) == ["light.bathroom_vanity_lights"]
    assert ids(Resolver(x).resolve("kitchen sink", "bedroom", "voice-jordan")) == ["light.kitchen_sink_lamp"]


def test_repo_house_has_no_all_the_lights_group():
    """The owner, Dec 18: "I don't want to have an option for 'all the lights'"."""
    from pathlib import Path
    root = Path(__file__).parent.parent
    ef = EntityFile.load(root / "evals/house/entities.yaml")
    assert not any("all" in g.split() or "every" in g.split() for g in ef.groups)
