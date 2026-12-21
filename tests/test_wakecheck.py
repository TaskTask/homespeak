# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The wake check (#81). The real-model test runs where the model is installed (HOMESPEAK_WAKE_CHECK_MODEL or the
app's models/wake: `homespeak wake fetch-model`), and is skipped elsewhere."""
import numpy as np
import pytest

from homespeak.voice import wakecheck
from homespeak.voice.config import ConfigError, load_config


def test_wake_verify_setting():
    import yaml
    from pathlib import Path
    path = Path(__file__).parent / "data" / "voice.yaml"
    raw = yaml.safe_load(path.read_text())
    assert load_config(path, raw=raw).turns.wake_verify == "log"          # the default
    for value, want in (("enforce", "enforce"), (False, "off"), ("off", "off"), ("Log", "log")):
        raw["turns"]["wake_verify"] = value                                # `off` unquoted in YAML is False
        assert load_config(path, raw=raw).turns.wake_verify == want
    raw["turns"]["wake_verify"] = "strict"
    with pytest.raises(ConfigError, match="wake_verify"):
        load_config(path, raw=raw)


def test_check_without_a_keyword_or_audio_passes_nothing():
    c = wakecheck.WakeCheck()
    assert c.check(b"\0" * 640, "alexa")["passed"] is None
    assert c.check(b"", "hey_jarvis")["passed"] is None


@pytest.mark.skipif(not wakecheck.installed(), reason="the wake check model isn't installed")
def test_real_model_rejects_silence_and_noise_and_its_tokens_exist():
    tokens = {line.split()[0] for line in (wakecheck.model_dir() / "tokens.txt").read_text().splitlines() if line}
    for spellings in wakecheck.KEYWORDS.values():
        for s in spellings:
            assert set(s.split()) <= tokens, s
    c = wakecheck.WakeCheck()
    rng = np.random.default_rng(1)
    noise = (rng.normal(size=24000) * 2000).astype("<i2").tobytes()
    for clip in (b"\0" * 48000, noise):
        v = c.check(clip, "hey_jarvis")
        assert v["passed"] is False and v["ms"] < 2000
