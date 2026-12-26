# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""People (design/people.md, D55): one record per person in people.yaml, added and changed on the web page (signed
in) or with a whole-API token (D137), never a scoped token, never by voice; it replaces voice.yaml's `phones: people:` once the page saves a
person, and the voice engine picks it up on reload."""
import asyncio

import pytest
import yaml

from homespeak.core.store import Store, StoreError
from homespeak.voice.config import ConfigError, load_home, people_file
from test_homespeak import ENV, S, T, _server, cfgdir, signin, web_client  # noqa: F401 (fixtures)

PHONES = """
phones:
  people:
    alex: {notify: mobile_app_alex_phone, platform: ios, say: Alex, logins: [alex]}
  devices:
    voice-mac: alex
"""


def with_phones(cfgdir, extra=""):
    p = cfgdir / "voice" / "voice.yaml"
    p.write_text(p.read_text() + PHONES + extra)


def test_people_file_becomes_phones_people_and_wins(cfgdir):
    with_phones(cfgdir)
    assert load_home(cfgdir, env=ENV).features.phones["people"]["alex"]["notify"] == "mobile_app_alex_phone"
    (cfgdir / "people.yaml").write_text(yaml.safe_dump({"people": {
        "alex": {"say": "Alex", "role": "adult", "phone": {"notify": "mobile_app_new", "platform": "android"},
                 "logins": ["alex@example.com"]},
        "sam": {"say": "Sam", "role": "kid", "aliases": ["sammy"]}}}))
    phones = load_home(cfgdir, env=ENV).features.phones
    assert phones["people"]["alex"] == {"notify": "mobile_app_new", "platform": "android", "say": "Alex",
                                        "role": "adult", "aliases": [], "logins": ["alex@example.com"]}
    assert phones["people"]["sam"]["notify"] == "" and phones["people"]["sam"]["role"] == "kid"
    assert phones["devices"] == {"voice-mac": "alex"}                    # voice.yaml's devices stay


def test_people_file_is_checked():
    for bad, why in (({"folks": {}}, "only people"), ({"people": {"a": {"phone": "x"}}}, "phone"),
                     ({"people": {"a": {"email": "x"}}}, "unknown keys"), ({"people": {"A B": {}}}, "key")):
        with pytest.raises(ConfigError, match=why):
            people_file(bad)


def test_a_calendar_owner_must_be_one_of_the_people(cfgdir):
    with_phones(cfgdir)
    p = cfgdir / "voice" / "voice.yaml"
    p.write_text(p.read_text().replace("- {name: Calendar, say: your calendar}",
                                       "- {name: Calendar, say: your calendar, owner: sam}"))
    with pytest.raises(ConfigError, match="owner 'sam' is not one of the people"):
        load_home(cfgdir, env=ENV)


def test_store_people_migrates_from_voice_yaml_on_the_first_save(cfgdir):
    with_phones(cfgdir)
    s = Store(cfgdir)
    d = s.people()
    assert d["source"] == "voice/voice.yaml" and [p["key"] for p in d["people"]] == ["alex"]
    assert d["people"][0]["phone"] == {"notify": "mobile_app_alex_phone", "platform": "ios"}
    assert d["people"][0]["logins"] == ["alex"] and d["roles"] == ["adult", "kid", "guest"]
    s.save_person("sam", {"say": "Sam", "role": "kid", "aliases": "sammy, kiddo", "logins": ""}, "admin")
    d = s.people()
    assert d["source"] == "people.yaml" and [p["key"] for p in d["people"]] == ["alex", "sam"]   # alex came too
    sam = d["people"][1]
    assert sam["aliases"] == ["sammy", "kiddo"] and sam["role"] == "kid" and sam["phone"]["notify"] == ""
    people = load_home(cfgdir, env=ENV).features.phones["people"]
    assert people["alex"]["logins"] == ["alex"] and "sam" in people
    s.save_person("alex", {"say": "Alex", "logins": ["Alex@Example.com"],
                           "phone": {"notify": "notify.mobile_app_alex_phone", "platform": "ios"}}, "admin")
    assert load_home(cfgdir, env=ENV).features.phones["people"]["alex"]["logins"] == ["alex@example.com"]
    for key, rec, why in (("Bad Key", {"say": "x"}, "key"), ("x", {"say": ""}, "name"),
                          ("x", {"say": "X", "role": "boss"}, "role"),
                          ("x", {"say": "X", "phone": {"notify": "bad one"}}, "notify"),
                          ("x", {"say": "X", "logins": ["api:bot"]}, "API token"),
                          ("x", {"say": "X", "logins": ["alex@example.com"]}, "listed for both")):
        with pytest.raises(StoreError, match=why):
            s.save_person(key, rec, "admin")


def test_a_person_who_owns_a_calendar_cant_be_removed(cfgdir):
    with_phones(cfgdir)
    p = cfgdir / "voice" / "voice.yaml"
    p.write_text(p.read_text().replace("- {name: Calendar, say: your calendar}",
                                       "- {name: Calendar, say: your calendar, owner: alex}"))
    s = Store(cfgdir)
    s.save_person("sam", {"say": "Sam"}, "admin")
    assert s.people()["people"][0]["calendars"] == ["your calendar"]
    with pytest.raises(StoreError, match="owns your calendar"):
        s.delete_person("alex", "admin")
    s.delete_person("sam", "admin")
    assert [p["key"] for p in s.people()["people"]] == ["alex"]


async def test_reload_takes_the_people(cfgdir):
    with_phones(cfgdir)
    cfg = load_home(cfgdir, env=ENV)
    srv, hub, _ = _server(cfg)
    Store(cfgdir).save_person("sam", {"say": "Sam", "phone": {"notify": "mobile_app_sam"}}, "admin")
    r = await asyncio.wait_for(srv.reload(load_home(cfgdir, env=ENV), idle_poll_s=0.01), 1)
    assert r["ok"] and set(cfg.features.phones["people"]) == {"alex", "sam"}


async def test_web_people_signed_in_only(web_client, cfgdir):
    with_phones(cfgdir)
    c = web_client
    assert (await c.get("/api/settings/people", headers=S)).status == 403            # never a scoped token
    assert (await c.put("/api/settings/people/sam", json={"say": "Sam"}, headers=S)).status == 403
    H = await signin(c)
    d = await (await c.get("/api/settings/people")).json()
    assert [p["say"] for p in d["people"]] == ["Alex"]
    r = await c.put("/api/settings/people/sam", json={"say": "Sam", "role": "guest", "logins": ["sam"]}, headers=H)
    body = await r.json()
    assert r.status == 200 and body["saved"]["files"] == ["people.yaml"] and body["reload"]["ok"]
    r = await c.put("/api/settings/people/sam", json={"say": "Sam", "role": "boss"}, headers=H)
    assert r.status == 422 and "role" in (await r.json())["error"]
    hist = (await (await c.get("/api/history?path=people.yaml")).json())["history"]
    assert len(hist) == 1
    r = await c.post(f"/api/history/{hist[0]['id']}/restore", headers=S)              # a scoped token can't put it back
    assert r.status in (403, 422)
    r = await c.delete("/api/settings/people/sam", headers=H)
    assert r.status == 200 and [p["key"] for p in (await (await c.get("/api/settings/people")).json())["people"]] \
        == ["alex"]
    # a whole-API token does what the page does (D137): people, and putting people.yaml back
    assert [p["key"] for p in (await (await c.get("/api/settings/people", headers=T)).json())["people"]] == ["alex"]
    r = await c.put("/api/settings/people/sam", json={"say": "Sam", "role": "guest"}, headers=T)
    assert r.status == 200
    hist = (await (await c.get("/api/history?path=people.yaml", headers=T)).json())["history"]
    assert hist[0]["who"] == "api:bot"
    r = await c.post(f"/api/history/{hist[1]['id']}/restore", headers=T)
    assert r.status == 200 and [p["key"] for p in (await (await c.get("/api/settings/people")).json())["people"]] \
        == ["alex"]
