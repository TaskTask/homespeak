# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Agent editor overhaul: friendly mode/model options, cached TTS voice catalog (live + offline fallback),
optional static lines, legacy map_screen stripping, combo voice+display devices, and UI ES module syntax."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from aiohttp import web

from homespeak.core.auth import Sessions
from homespeak.core.secretstore import Secrets
from homespeak.core.store import Store, clean_agent
from homespeak.core.voices import TTSVoiceCatalog, friendly_model_name
from homespeak.core.web import Core
from homespeak.voice.agents import Agent, Agents
from homespeak.voice.brains.chain import ChainBrain
from homespeak.voice.brains.llm import ScriptedLLM
from homespeak.voice.config import load_home
from homespeak.voice.devices.hub import Hub
from homespeak.voice.reminders.store import ReminderStore
from homespeak.voice.speech.fake import FakeSTT, FakeTTS
from homespeak.voice.turnlog.store import TurnLog

from test_homespeak import ENV, H, T, cfgdir, signin, web_client  # noqa: F401 (fixtures)

ROOT = Path(__file__).parent.parent
UI_DIR = ROOT / "src" / "homespeak" / "core" / "ui"


def test_friendly_model_names():
    assert friendly_model_name("anthropic/claude-haiku-5.5") == "Claude Haiku 5.5 (Anthropic)"
    assert friendly_model_name("anthropic/claude-sonnet-5.5") == "Claude Sonnet 5.5 (Anthropic)"
    assert friendly_model_name("google/gemini-3.8-flash") == "Gemini 3.8 Flash (Google)"
    assert friendly_model_name("google/gemini-3.8-live") == "Gemini 3.8 Live (Google)"
    assert friendly_model_name("openai/gpt-live-1") == "GPT Live 1 (OpenAI)"
    assert friendly_model_name("elevenlabs/realtime-v1-mini") == "Realtime v1 Mini (ElevenLabs)"
    assert friendly_model_name("", "chain-haiku") == "Chain Haiku"


def test_voice_options_exposes_clean_modes_models_and_line_events(cfgdir):
    opts = Store(cfgdir).voice_options()
    assert opts["default_mode"] == "standard"
    assert opts["default_brain_label"] == "Claude Haiku 5.5 (Anthropic)"
    modes = {m["id"]: m for m in opts["modes"]}
    assert set(modes) == {"standard", "realtime"}
    assert "Standard" in modes["standard"]["label"] and "Realtime" in modes["realtime"]["label"]
    std_labels = [m["label"] for m in modes["standard"]["models"]]
    rt_labels = [m["label"] for m in modes["realtime"]["models"]]
    assert "Claude Haiku 5.5 (Anthropic)" in std_labels
    assert "Claude Sonnet 5.5 (Anthropic)" in std_labels
    assert "Gemini 3.8 Live (Google)" in rt_labels
    assert [e["key"] for e in opts["line_events"]] == ["alert", "reminder"]
    assert opts["line_events"][0]["label"] == "Timer / Alarm alert"


def test_combo_voice_display_device_resolves_its_own_screen(cfgdir):
    d = yaml.safe_load((cfgdir / "devices.yaml").read_text())
    d["devices"]["kitchen-hub"] = {"capabilities": ["voice", "display"], "room": "kitchen"}
    (cfgdir / "devices.yaml").write_text(yaml.safe_dump(d))
    c = load_home(cfgdir, env=ENV)
    assert c.devices["kitchen-hub"].screen == "kitchen-hub"
    assert c.screens["kitchen-hub"] == "kitchen-hub"
    assert c.devices["voice-jordan"].screen == "voice_dev"
    assert c.devices["voice-mac"].screen is None


async def test_tts_voice_catalog_fetches_caches_and_resolves_providers(aiohttp_server):
    hits = {"el": 0, "fish": 0, "fish_id": 0}

    async def el_voices(req):
        assert req.headers.get("xi-api-key") == "el-secret-key"
        hits["el"] += 1
        return web.json_response({
            "voices": [
                {"voice_id": "21m00Tcm4TlvDq8ikWAM", "name": "Rachel", "labels": {"accent": "American", "description": "calm"}},
                {"voice_id": "v_custom_1", "name": "Bela", "labels": {"description": "bright"}},
            ]
        })

    async def fish_list(req):
        assert req.headers.get("Authorization") == "Bearer fish-secret-key"
        hits["fish"] += 1
        return web.json_response({
            "items": [{"_id": "fish_pop_1", "title": "Storyteller", "languages": ["en"]}]
        })

    async def fish_one(req):
        assert req.headers.get("Authorization") == "Bearer fish-secret-key"
        hits["fish_id"] += 1
        vid = req.match_info["vid"]
        return web.json_response({"_id": vid, "title": "Rocky Eridian", "languages": ["en"]})

    app = web.Application()
    app.router.add_get("/v1/voices", el_voices)
    app.router.add_get("/model", fish_list)
    app.router.add_get("/model/{vid}", fish_one)
    srv = await aiohttp_server(app)
    base = str(srv.make_url("")).rstrip("/")

    now_box = {"t": 100.0}
    secrets = Secrets(Path("/nonexistent/secrets.yaml"),
                      env={"ELEVENLABS_API_KEY": "el-secret-key", "FISH_AUDIO_API_KEY": "fish-secret-key"})
    cat = TTSVoiceCatalog(secrets, elevenlabs_url=base, fish_url=base, ttl_s=300.0, now=lambda: now_box["t"])
    configured = {"fish": {"6dd07916890445e59c5f019ad0fc7879": "rocky"}}

    # First call hits both providers
    res = await cat.options(configured)
    assert hits["el"] == 1 and hits["fish"] == 2 and hits["fish_id"] == 1
    assert res["vendors"]["elevenlabs"]["source"] == "api"
    assert res["vendors"]["fish"]["source"] == "api"
    el_ids = {v["id"]: v["label"] for v in res["vendors"]["elevenlabs"]["voices"]}
    fish_ids = {v["id"]: v["label"] for v in res["vendors"]["fish"]["voices"]}
    assert "Bela" in el_ids["v_custom_1"]
    assert "Rocky Eridian" in fish_ids["6dd07916890445e59c5f019ad0fc7879"]
    assert "Storyteller" in fish_ids["fish_pop_1"]
    assert "el-secret-key" not in str(res) and "fish-secret-key" not in str(res)

    # Second call within TTL uses cache (zero new HTTP hits)
    await cat.options(configured)
    assert hits["el"] == 1 and hits["fish"] == 2 and hits["fish_id"] == 1

    # Explicit refresh re-fetches
    await cat.options(configured, refresh=True)
    assert hits["el"] == 2


async def test_tts_voice_catalog_degrades_gracefully_offline_or_without_keys(aiohttp_server):
    # 1. Missing API keys -> instant fallback with readable Rocky + Rachel names (no raw hex ID as name)
    no_keys = Secrets(Path("/nonexistent/secrets.yaml"), env={})
    cat = TTSVoiceCatalog(no_keys)
    res = await cat.options({"fish": {"6dd07916890445e59c5f019ad0fc7879": "rocky"},
                             "elevenlabs": {"21m00Tcm4TlvDq8ikWAM": "default"}})
    assert res["vendors"]["elevenlabs"]["source"] == "fallback"
    assert res["vendors"]["fish"]["source"] == "fallback"
    rocky_v = next(v for v in res["vendors"]["fish"]["voices"] if v["id"] == "6dd07916890445e59c5f019ad0fc7879")
    assert "Rocky" in rocky_v["label"] and "6dd07916890445e59c5f019ad0fc7879" not in rocky_v["label"]
    rachel_v = next(v for v in res["vendors"]["elevenlabs"]["voices"] if v["id"] == "21m00Tcm4TlvDq8ikWAM")
    assert "Rachel" in rachel_v["label"]

    # 2. Provider returns 500 error -> falls back cleanly without raising
    async def boom(req):
        return web.Response(status=500, text="down")

    app = web.Application()
    app.router.add_get("/v1/voices", boom)
    app.router.add_get("/model", boom)
    app.router.add_get("/model/{vid}", boom)
    srv = await aiohttp_server(app)
    base = str(srv.make_url("")).rstrip("/")
    keys = Secrets(Path("/nonexistent/secrets.yaml"), env={"ELEVENLABS_API_KEY": "k", "FISH_AUDIO_API_KEY": "k"})
    cat2 = TTSVoiceCatalog(keys, elevenlabs_url=base, fish_url=base, timeout_s=1.0)
    res2 = await cat2.options({"fish": {"6dd07916890445e59c5f019ad0fc7879": "rocky"}})
    assert res2["vendors"]["elevenlabs"]["source"] == "fallback"
    assert res2["vendors"]["fish"]["source"] == "fallback"
    assert any(v["id"] == "6dd07916890445e59c5f019ad0fc7879" and "Rocky" in v["label"]
               for v in res2["vendors"]["fish"]["voices"])


async def test_web_api_agent_options_tts_voices_and_legacy_map_screen_strip(web_client, cfgdir):
    c = web_client
    # Unauthenticated -> 401
    assert (await c.get("/api/settings/tts-voices")).status == 401
    assert (await c.get("/api/tts-voices")).status == 401
    # API token -> /api/settings/tts-voices is 403, /api/tts-voices is 200
    assert (await c.get("/api/settings/tts-voices", headers=T)).status == 403
    r_tok = await c.get("/api/tts-voices", headers=T)
    assert r_tok.status == 200
    tok_body = await r_tok.json()
    assert "elevenlabs" in tok_body["vendors"] and "fish" in tok_body["vendors"]

    # Signed-in browser -> both /api/agents and /api/settings/tts-voices return 200
    hdrs = await signin(c)
    ag = await (await c.get("/api/agents")).json()
    assert "modes" in ag["options"] and "tts" in ag["options"] and "line_events" in ag["options"]
    r_ui = await c.get("/api/settings/tts-voices")
    assert r_ui.status == 200

    # Legacy map_screen in rocky.yaml loads fine and is stripped cleanly on save
    rocky_yaml = cfgdir / "agents" / "rocky.yaml"
    raw = yaml.safe_load(rocky_yaml.read_text())
    raw["map_screen"] = "voice_dev"
    rocky_yaml.write_text(yaml.safe_dump(raw))
    assert load_home(cfgdir, env=ENV).agent("rocky").name == "rocky"

    rocky = next(a for a in (await (await c.get("/api/agents")).json())["agents"] if a["name"] == "rocky")
    r_save = await c.put("/api/agents/rocky",
                         json={"settings": {**rocky["settings"], "lines": {}}, "persona": rocky["persona"]},
                         headers=hdrs)
    assert r_save.status == 200
    saved_yaml = yaml.safe_load(rocky_yaml.read_text()) or {}
    assert "map_screen" not in saved_yaml
    assert "lines" not in saved_yaml


async def test_optional_static_lines_fall_back_to_default_alert_and_reminder(cfg, services, toolset, clock):
    """When an agent omits static lines (empty lines: {}), alerts and reminders use their default server behavior."""
    from test_chain_and_hub import FakeLink, connect
    from test_timers import until

    assert clean_agent({"lines": {"alert": "  ", "reminder": ""}}) == {}
    cfg.agents = Agents("default", {"default": Agent(name="default", human_name="Jordan", lines={})})
    tts = FakeTTS()
    brain = ChainBrain("test", "S", ScriptedLLM([]), FakeSTT("stop"), tts)
    services.reminders = ReminderStore(now=clock)
    hub = Hub(cfg, services, toolset, lambda n: brain, TurnLog(None))
    sat, link = await connect(hub)
    scr = FakeLink()
    await hub.screen_connected("nightstand-left", scr)

    # 1. Reminder with no static line -> plays chime and speaks default "Reminder: ..."
    await services.reminders.add("voice-left", "stretch", clock.t - 1, "7 PM")
    await services.reminders.fire_due()
    assert tts.spoken == ["Reminder: stretch."]

    # 2. Timer alert with no static line -> opens alert turn (device rings) and speaks default announcement
    await services.timers.add("voice-left", 15, "tea")
    clock.t += 15
    await services.timers.fire_due()
    await until(lambda: "alert" in link.types())
    assert tts.spoken[-1] == "The tea timer is done."
    await hub.cancel_turn(sat)


def test_ui_agent_editor_copy_and_es_module_syntax():
    js = (UI_DIR / "app.js").read_text(encoding="utf-8")
    # map_screen removed, "brain" replaced with "Server default", friendly dropdowns + optional static lines table
    assert "map_screen" not in js
    assert "Screen for route maps" not in js
    assert "The brain's own voice" not in js
    assert '"Server default"' in js
    assert "Custom voice ID…" in js
    assert "Static lines" in js
    assert "Timer / Alarm alert" in js
    assert "Reminder" in js

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    js_files = sorted(UI_DIR.glob("*.js"))
    assert js_files
    for f in js_files:
        proc = subprocess.run([node, "--check", "--input-type=module"], input=f.read_text(encoding="utf-8"),
                              text=True, capture_output=True)
        assert proc.returncode == 0, f"{f.name} syntax error:\n{proc.stderr}"


async def test_tts_voice_catalog_names_the_voice_library_voices_without_a_key():
    """Shared Voice Library voices aren't in the account's /v1/voices until added, so the built-in list names them."""
    cat = TTSVoiceCatalog(Secrets(Path("/nonexistent/secrets.yaml"), env={}))
    res = await cat.options({})
    by_id = {v["id"]: v for v in res["vendors"]["elevenlabs"]["voices"]}
    for vid, name in {"1FmDfZG0Nx2dCk793S1a": "Megan", "UgBBYS2sOqTuMpoF3BR0": "Mark",
                      "xGUHhh2nTjMT9ipYdJSa": "Hope", "emSmWzY0c0xtx5IFMCVv": "Sarah (youthful)",
                      "HgBYFjTEiFvl1rnxVvgz": "River (library)", "cBTYF7NiJbR8Bvmdeuse": "Mike",
                      "FGr8QGkaG37Ub1YI8tEG": "Mike Mills"}.items():
        assert by_id[vid]["name"] == name and vid not in by_id[vid]["label"]
    # a saved agent voice keeps its place at the top, named
    res2 = await cat.options({"elevenlabs": {"HgBYFjTEiFvl1rnxVvgz": "default"}})
    assert res2["vendors"]["elevenlabs"]["voices"][0]["name"] == "River (library)"
