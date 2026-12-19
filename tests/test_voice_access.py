# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Voice access (D69): the page's view of entities.yaml against HA, and its toggles written back into the file."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from aiohttp import web

from homespeak.core.auth import Sessions
from homespeak.core.secretstore import Secrets
from homespeak.core.store import Store, StoreError
from homespeak.core.voice_access import apply_changes, assist_import, clean_names, view, VoiceAccessError
from homespeak.core.web import Core
from homespeak.voice.ha import safety
from homespeak.voice.ha.entities import EntityFile
from homespeak.voice.ha.snapshot import Snapshot

HOUSE = Path(__file__).parent.parent / "evals" / "house"
FILE = """\
# A made-up house for the tests. Comments stay where they are.
version: 1
domains: [light, switch, cover, sensor, media_player, lock]
safe_mode: true            # locks: status and lock only

rooms:
  bedroom:
    names: [bedroom, in here]
    include_area: primary_bedroom
    exclude:
      - "sensor.*"                 # sensors only by name
      - "switch.*_led_indicator"
    entities:
      light.bed_lamp: { names: [left lamp], mine: voice-left }   # "my lamp" at voice-left
      sensor.bed_temp:
        names: [temperature]
        read_only: true

  # The kitchen held only its speaker.
  kitchen:
    names: [kitchen, the kitchen]
    entities:
      media_player.kitchen_display:
        names: [kitchen speaker]

groups:
  lamps: [light.bed_lamp, light.bed_main]
"""


def snap() -> Snapshot:
    def ent(eid, area=None, device=None, **kw):
        return {"entity_id": eid, "area_id": area, "device_id": device, **kw}
    entities = [
        ent("light.bed_main", device="d_bed"), ent("light.bed_lamp", device="d_lamp"),
        ent("switch.bed_led_indicator", device="d_bed"), ent("sensor.bed_temp", device="d_bed"),
        ent("light.kitchen_main", area="kitchen", aliases=["ceiling lights", "kitchen lights"]),
        ent("light.kitchen_island", area="kitchen"),
        ent("switch.kitchen_fan_config", area="kitchen", entity_category="config"),
        ent("light.kitchen_old", area="kitchen", disabled_by="user"),
        ent("media_player.kitchen_display", area="kitchen"),
        ent("lock.front_door", area="porch"), ent("light.porch", area="porch"),
        ent("cover.garage_door", area="garage"), ent("script.night_mode"),
        ent("cover.laundry_blind", area="laundry_room"),
    ]
    states = {e["entity_id"]: {"state": "off", "attributes": {"friendly_name": e["entity_id"].split(".")[1]
                                                                 .replace("_", " ").title()}}
              for e in entities}
    states["cover.garage_door"]["attributes"]["device_class"] = "garage"
    return Snapshot(areas={"primary_bedroom": "Primary Bedroom", "kitchen": "Kitchen", "porch": "Porch",
                           "garage": "Garage", "laundry_room": "Laundry Room"},
                    device_area={"d_bed": "primary_bedroom", "d_lamp": "primary_bedroom"},
                    devices={"d_bed": "Bedroom ceiling", "d_lamp": "Left lamp"},
                    entities={e["entity_id"]: e for e in entities}, states=states)


def on(eid, **kw):
    return {"entity_id": eid, "on": True, **kw}


def off(eid):
    return {"entity_id": eid, "on": False}


def exposed(text):
    return EntityFile.parse(text).expose(snap())


# ---------------------------------------------------------------------------------------------------- the view
def test_view_shows_exactly_what_voice_sees():
    v = view(FILE, snap())
    j = v.to_json()
    rows = {r["entity_id"]: r for r in j["entities"]}
    assert set(r for r in rows if rows[r]["on"]) == set(exposed(FILE).entities)
    assert rows["light.bed_main"]["on"] and rows["light.bed_main"]["via"] == "area"
    assert rows["light.bed_lamp"]["via"] == "listed" and rows["light.bed_lamp"]["names"] == ["left lamp"]
    assert not rows["switch.bed_led_indicator"]["on"]          # excluded by the room's pattern
    assert rows["lock.front_door"]["security"] == "lock" and rows["cover.garage_door"]["security"] == "garage"
    assert rows["light.kitchen_main"]["room"] == "kitchen"      # the room named like its area
    assert rows["light.kitchen_main"]["aliases"] == ["ceiling lights", "kitchen lights"]
    assert rows["cover.laundry_blind"]["room"] == "laundry room"   # a new room, named after the area
    assert rows["script.night_mode"]["room"] == "house"
    assert {d["id"]: d["name"] for d in j["devices"]}["d_bed"] == "Bedroom ceiling"
    assert j["safe_mode"] is True and j["voice_count"] == len(exposed(FILE).entities)


def test_missing_hint_finds_the_kitchen_lights():
    """Lights, switches and covers in an area voice already uses, not turned on: the gap the kitchen had. Not
    the porch (voice uses nothing there), not a config switch, a disabled light or a pattern-excluded switch."""
    assert view(FILE, snap()).missing() == ["light.kitchen_island", "light.kitchen_main"]


# ---------------------------------------------------------------------------------------------------- changes
def test_a_change_that_changes_nothing_leaves_the_file_byte_for_byte():
    text, what = apply_changes(FILE, snap(), [on("light.bed_main"), off("light.porch")])
    assert text == FILE and what == "voice access: no change"


def test_turning_on_lists_it_in_its_room_and_keeps_comments():
    text, what = apply_changes(FILE, snap(), [on("light.kitchen_main", names=["kitchen lights", "ceiling lights"]),
                                              on("light.kitchen_island")])
    assert what == "voice access: 2 on"
    assert "# The kitchen held only its speaker." in text and '# "my lamp" at voice-left' in text
    assert "light.bed_lamp: { names: [left lamp], mine: voice-left }" in text
    kitchen = yaml.safe_load(text)["rooms"]["kitchen"]["entities"]
    assert kitchen["light.kitchen_main"] == {"names": ["kitchen lights", "ceiling lights"]}
    assert kitchen["light.kitchen_island"] == {}
    assert "names: [kitchen lights, ceiling lights]" in text           # flow style, like the rest of the file
    x = exposed(text)
    assert x.entities["light.kitchen_main"].room == "kitchen" and x.entities["light.kitchen_island"].names == [
        "Kitchen Island"]


def test_turning_on_in_an_area_with_no_room_makes_one():
    text, _ = apply_changes(FILE, snap(), [on("cover.laundry_blind")])
    room = yaml.safe_load(text)["rooms"]["laundry room"]
    assert room == {"names": ["laundry room"], "entities": {"cover.laundry_blind": {}}}
    assert exposed(text).room_of_name("the laundry room") == "laundry room"


def test_turning_off_an_area_included_entity_excludes_it():
    text, what = apply_changes(FILE, snap(), [off("light.bed_main")])
    assert what == "voice access: 1 off"
    d = yaml.safe_load(text)
    assert d["rooms"]["bedroom"]["exclude"][-1] == "light.bed_main"
    assert d["groups"]["lamps"] == ["light.bed_lamp"]                  # out of its group too
    assert "light.bed_main" not in exposed(text).entities
    text2, _ = apply_changes(text, snap(), [on("light.bed_main")])     # and back: listed, no longer excluded
    assert "light.bed_main" not in yaml.safe_load(text2)["rooms"]["bedroom"]["exclude"]
    assert "light.bed_main" in exposed(text2).entities


def test_turning_off_a_listed_entity_unlists_it_and_empties_groups():
    text, _ = apply_changes(FILE, snap(), [off("light.bed_lamp"), off("light.bed_main")])
    d = yaml.safe_load(text)
    assert "light.bed_lamp" not in d["rooms"]["bedroom"]["entities"]
    assert "groups" not in d
    assert not {"light.bed_lamp", "light.bed_main"} & set(exposed(text).entities)


def test_spoken_names_set_and_cleared_keep_other_keys():
    text, what = apply_changes(FILE, snap(), [on("light.bed_lamp", names=["left lamp", "reading lamp"])])
    assert what == "voice access: 1 renamed"
    assert yaml.safe_load(text)["rooms"]["bedroom"]["entities"]["light.bed_lamp"] == {
        "names": ["left lamp", "reading lamp"], "mine": "voice-left"}
    assert '# "my lamp" at voice-left' in text and "sensors only by name" in text
    text, _ = apply_changes(text, snap(), [on("light.bed_lamp", names=[])])
    e = yaml.safe_load(text)["rooms"]["bedroom"]["entities"]["light.bed_lamp"]
    assert e == {"mine": "voice-left"}


def test_bad_changes_are_refused():
    for bad, msg in (([], "no changes"), ([{"entity_id": "nope", "on": True}], "not an entity id"),
                     ([{"entity_id": "light.x", "on": "yes"}], "true or false"),
                     ([on("light.not_in_ha")], "not in Home Assistant"),
                     ([on("light.bed_lamp", names=["a" * 80])], "at most"),
                     ([on("light.bed_lamp", names=["a: [b]"])], "plain words")):
        with pytest.raises(VoiceAccessError, match=msg):
            apply_changes(FILE, snap(), bad)
    assert clean_names("a, b,  a ,") == ["a", "b"]


def test_an_api_token_cant_turn_on_a_script():
    with pytest.raises(VoiceAccessError, match="by a person"):
        apply_changes(FILE, snap(), [on("script.night_mode")], person=False)
    text, _ = apply_changes(FILE, snap(), [on("script.night_mode")])
    assert yaml.safe_load(text)["rooms"]["house"]["entities"] == {"script.night_mode": {}}


def test_security_devices_keep_safe_mode_whatever_the_toggle():
    """Turning a lock or garage door on for voice never loosens safe mode: they still only lock or close, and
    nothing here writes security: or safe_mode:."""
    text, _ = apply_changes(FILE, snap(), [on("lock.front_door", names=["front door"]),
                                           on("cover.garage_door", names=["garage door"])])
    assert "security" not in text and "safe_mode: true" in text
    x = exposed(text)
    lock, garage = x.entities["lock.front_door"], x.entities["cover.garage_door"]
    assert lock.security == "lock" and garage.security == "garage" and x.safe_mode
    assert not safety.allowed(lock.security, "lock", "unlock") and safety.allowed(lock.security, "lock", "lock")
    assert not safety.allowed(garage.security, "cover", "open_cover")


def test_a_room_can_be_chosen():
    text, _ = apply_changes(FILE, snap(), [on("script.night_mode", room="bedroom")])
    assert "script.night_mode" in yaml.safe_load(text)["rooms"]["bedroom"]["entities"]


def test_import_from_assist_is_only_a_proposal():
    v = view(FILE, snap())
    imp = assist_import(v, {"light.kitchen_main", "light.bed_main", "light.gone"})
    assert [a["entity_id"] for a in imp["add"]] == ["light.kitchen_main"]
    assert imp["add"][0]["names"] == ["ceiling lights", "kitchen lights"] and imp["add"][0]["room"] == "kitchen"
    assert imp["already"] == ["light.bed_main"] and "light.bed_lamp" in imp["only_here"]


# ---------------------------------------------------------------------------------------------------- the store
@pytest.fixture
def cfgdir(tmp_path, monkeypatch):
    from homespeak.importer import import_voice
    monkeypatch.setenv("HOMESPEAK_DATA", str(tmp_path / "data"))
    out = tmp_path / "config"
    import_voice(HOUSE, out, env={"HA_URL": "http://x:8123", "VOICE_SCREEN": "voice_dev"})
    (out / "voice" / "entities.yaml").write_text(FILE)
    return out


def test_store_saves_through_commit_with_history(cfgdir):
    st = Store(cfgdir)
    assert st.entities_rel() == "voice/entities.yaml"
    entry = st.save_voice_access([on("light.kitchen_main")], snap(), "admin")
    assert entry["files"] == ["voice/entities.yaml"] and entry["what"] == "voice access: 1 on"
    h = st.history("voice/entities.yaml")[0]
    assert h["who"] == "admin" and "+      light.kitchen_main: {}" in h["diff"]["voice/entities.yaml"]
    dry = st.save_voice_access([on("light.kitchen_island")], snap(), "admin", dry_run=True)
    assert dry["dry_run"] and "light.kitchen_island" not in st.entities_text()
    with pytest.raises(StoreError, match="not in Home Assistant"):
        st.save_voice_access([on("light.nope")], snap(), "admin")


# ---------------------------------------------------------------------------------------------------- the web API
@pytest.fixture
async def client(cfgdir, tmp_path, aiohttp_client, monkeypatch):
    calls = []

    async def catalog(req):
        calls.append("catalog")
        return web.json_response({"ok": True, "source": "ha", "snapshot": snap().to_json()})

    async def assist(req):
        return web.json_response({"ok": True, "exposed": ["light.kitchen_main", "light.bed_main"]})

    async def status(req):
        return web.json_response({"ok": True, "connected": True, "version": "2026.12.1", "url": "http://ha:8123",
                                  "ha_entities": 14, "voice_entities": 4, "entity_error": ""})

    async def test(req):
        return web.json_response({"ok": True, "version": "2026.12.1", "entities": 14})

    async def reload(req):
        calls.append("reload")
        return web.json_response({"ok": True, "entities": {"ok": True, "changed": True}})

    ctl = web.Application()
    ctl.router.add_get("/ha/catalog", catalog)
    ctl.router.add_get("/ha/assist", assist)
    ctl.router.add_get("/ha/status", status)
    ctl.router.add_post("/ha/test", test)
    ctl.router.add_post("/reload", reload)
    ctl_client = await aiohttp_client(ctl)
    monkeypatch.setattr("homespeak.core.web.read_token", lambda: "tok")
    from homespeak.voice.auth import hash_token
    secrets = Secrets(tmp_path / "data" / "secrets.yaml",
                      env={"ADMIN_PASSWORD": "pw", "HA_TOKEN": "secret-ha-token",
                           "API_TOKENS": f"bot={hash_token('agent-token-0123456789abcdef')}:agents"})
    core = Core(Store(cfgdir), secrets, Sessions(tmp_path / "data" / "key", lambda: secrets.get("ADMIN_PASSWORD")),
                control_url=str(ctl_client.make_url("")).rstrip("/"))
    c = await aiohttp_client(core.app())
    c.calls = calls
    return c


H = {"X-Homespeak": "1"}
T = {"Authorization": "Bearer agent-token-0123456789abcdef"}


async def signin(c):
    r = await c.post("/api/login", json={"password": "pw"}, headers=H)
    return {**H, "X-CSRF-Token": (await r.json())["csrf"]}


async def test_web_voice_access_read_change_and_reload(client, cfgdir):
    h = await signin(client)
    j = await (await client.get("/api/voice-access")).json()
    assert j["ok"] and j["source"] == "ha" and j["missing"] == ["light.kitchen_island", "light.kitchen_main"]
    r = await client.put("/api/voice-access", json={"changes": [on("light.kitchen_main")]}, headers=h)
    body = await r.json()
    assert r.status == 200 and body["saved"]["what"] == "voice access: 1 on" and "reload" in body
    assert client.calls[-1] == "reload"
    assert "light.kitchen_main" in (cfgdir / "voice" / "entities.yaml").read_text()
    r = await client.put("/api/voice-access", json={"changes": [on("light.zzz")]}, headers=h)
    assert r.status == 422 and "not in Home Assistant" in (await r.json())["error"]


async def test_web_import_settings_and_test(client):
    await signin(client)
    imp = await (await client.get("/api/voice-access/import")).json()
    assert [a["entity_id"] for a in imp["add"]] == ["light.kitchen_main"] and imp["already"] == ["light.bed_main"]
    s = await (await client.get("/api/settings/home-assistant")).json()
    assert s["connected"] and s["version"] == "2026.12.1" and s["token"] == "environment"
    assert "secret-ha-token" not in json.dumps(s)
    h = await signin(client)
    t = await (await client.post("/api/settings/home-assistant/test", headers=h)).json()
    assert t == {"ok": True, "version": "2026.12.1", "entities": 14}


async def test_agent_token_changes_voice_access_but_not_scripts_or_settings(client, cfgdir):
    assert (await client.get("/api/voice-access", headers=T)).status == 200
    r = await client.put("/api/voice-access", json={"changes": [on("light.kitchen_island")]}, headers=T)
    assert r.status == 200 and (await r.json())["saved"]["who"] == "api:bot"
    r = await client.put("/api/voice-access", json={"changes": [on("script.night_mode")]}, headers=T)
    assert r.status == 422 and "by a person" in (await r.json())["error"]
    assert (await client.get("/api/settings/home-assistant", headers=T)).status == 403


async def test_catalog_falls_back_to_the_saved_snapshot(cfgdir, tmp_path, aiohttp_client, monkeypatch):
    monkeypatch.setattr("homespeak.core.web.read_token", lambda: "tok")
    (tmp_path / "data" / "voice").mkdir(parents=True, exist_ok=True)
    snap().save(tmp_path / "data" / "voice" / "ha_snapshot.json")
    secrets = Secrets(tmp_path / "data" / "secrets.yaml", env={"ADMIN_PASSWORD": "pw"})
    core = Core(Store(cfgdir), secrets, Sessions(tmp_path / "data" / "key", lambda: "pw"),
                control_url="http://127.0.0.1:9")
    c = await aiohttp_client(core.app())
    await signin(c)
    j = await (await c.get("/api/voice-access")).json()
    assert j["source"] == "saved" and j["missing"] == ["light.kitchen_island", "light.kitchen_main"]
    s = await (await c.get("/api/settings/home-assistant")).json()
    assert s["engine"] is False and s["connected"] is False and s["token"] == "missing"


# ---------------------------------------------------------------------------------------------------- the engine
async def test_voice_engine_reloads_entities_without_a_restart(cfgdir, tmp_path):
    """The page's save reaches voice between turns: the engine reads entities.yaml again and watches the new
    entities' states (no restart, the old behaviour)."""
    from homespeak.voice.app import Server
    from homespeak.voice.config import load_home
    from homespeak.voice.services import Services
    cfg = load_home(cfgdir, env={"HA_URL": "http://x"})
    cfg.data_dir = tmp_path / "vdata"
    cfg.data_dir.mkdir()
    tracked = []

    class HA:
        connected = True
        version = "2026.12.1"

        async def snapshot(self):
            return snap()

        async def track(self, ids):
            tracked.append(set(ids))

    ha = HA()
    services = Services(ha=ha, exposure=EntityFile.parse(FILE).expose(snap()), timers=None, catalog=None,
                        sounds=None, searcher=None)
    hub = SimpleNamespace(satellites={}, screens={}, brain_factory=SimpleNamespace(clear=lambda: None))
    srv = Server(cfg, services, hub, None, None, ha_client=ha)
    r = await srv.reload(load_home(cfgdir, env={"HA_URL": "http://x"}))
    assert r["entities"]["changed"] is False
    Store(cfgdir).save_voice_access([on("light.kitchen_main", names=["kitchen lights"])], snap(), "admin")
    r = await srv.reload(load_home(cfgdir, env={"HA_URL": "http://x"}))
    assert r["entities"]["changed"] and "light.kitchen_main" in services.exposure.entities
    assert services.resolver.x is services.exposure and "light.kitchen_main" in tracked[-1]
    assert (cfg.data_dir / "ha_snapshot.json").exists()
    (cfgdir / "voice" / "entities.yaml").write_text("version: 2\n")          # broken: the last good one stays
    r = await srv.reload(load_home(cfgdir, env={"HA_URL": "http://x"}))
    assert r["entities"]["ok"] is False and "version must be 1" in srv.entity_error
    assert "light.kitchen_main" in services.exposure.entities
