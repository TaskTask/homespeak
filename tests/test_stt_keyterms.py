# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Speech-to-text is biased toward the sleep sounds' names ("play ocean noise" once came out "Flair Russian Noyes")."""
from pathlib import Path

from homespeak.voice.brains.factory import MAX_KEYTERM_CHARS, MAX_KEYTERMS, BrainCache, make_stt, merge_keyterms
from homespeak.voice.config import load_config
from homespeak.voice.sounds.catalog import Catalog

ROOT = Path(__file__).parent.parent
ENV = {"HA_URL": "http://x:8123"}


def test_catalog_keyterms_are_the_spoken_phrases():
    t = Catalog.load(ROOT / "sounds.yaml").stt_keyterms()
    assert "ocean noise" in t and "white noise" in t and "Ocean" in t and "rain sounds" in t
    low = [k.lower() for k in t]
    assert len(low) == len(set(low))                               # each once
    for one_word in ("sea", "static", "waves", "rainfall"):         # would bias ordinary words on every turn
        assert one_word not in low
    assert not any(k.startswith("the ") for k in low)
    assert len(t) <= MAX_KEYTERMS and sum(map(len, t)) <= MAX_KEYTERM_CHARS


def test_merge_keeps_configured_first_and_respects_limits():
    assert merge_keyterms(["Homespeak", "ocean noise"], ["Ocean Noise", "rain sounds", ""]) == \
        ["Homespeak", "ocean noise", "rain sounds"]
    many = [f"term {i}" for i in range(80)]
    assert len(merge_keyterms(many, ["ocean noise"])) == MAX_KEYTERMS
    long = ["x" * 600, "y" * 600, "ocean noise"]
    got = merge_keyterms(long, None)
    assert got == ["x" * 600, "ocean noise"] and sum(map(len, got)) <= MAX_KEYTERM_CHARS


def test_make_stt_adds_sound_names_unless_turned_off():
    cfg = {"vendor": "elevenlabs", "model": "scribe_v3_live", "keyterms": ["Homespeak"]}
    assert make_stt(cfg, ["ocean noise"]).keyterms == ["Homespeak", "ocean noise"]
    assert make_stt({**cfg, "sound_keyterms": False}, ["ocean noise"]).keyterms == ["Homespeak"]
    assert make_stt({"vendor": "elevenlabs"}).keyterms == []


def test_brains_get_the_catalog_keyterms():
    c = load_config(ROOT / "evals/house/voice.yaml", env=ENV)
    terms = Catalog.load(ROOT / "sounds.yaml").stt_keyterms()
    assert "ocean noise" in BrainCache(c, terms)("chain-haiku").stt.keyterms
