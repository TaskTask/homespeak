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


@pytest.mark.skipif(not wakecheck.WakeCheck.available()[0], reason="the wake check model or sherpa-onnx isn't installed")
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
        assert v["passed"] is False and v["ms"] < 2000 and v["score"] == 0.0


def test_device_arbitration_settings():
    import yaml
    from pathlib import Path
    path = Path(__file__).parent / "data" / "voice.yaml"
    raw = yaml.safe_load(path.read_text())
    raw["devices"]["voice-left"].update(wake_bias_db=-6, earshot="upstairs", wake_priority=1)
    d = load_config(path, raw=raw).devices["voice-left"]
    assert (d.wake_bias_db, d.earshot, d.wake_priority) == (-6.0, "upstairs", 1)
    assert load_config(path, raw=yaml.safe_load(path.read_text())).devices["voice-left"].wake_bias_db == 0.0
    for bad in (30, "loud", True):
        raw["devices"]["voice-left"]["wake_bias_db"] = bad
        with pytest.raises(ConfigError, match="wake_bias_db"):
            load_config(path, raw=raw)


def test_a_miss_on_a_short_preroll_is_no_verdict():
    """D152: a pre-roll under MIN_PRE_MS can't hold the wake word, so a miss there never blocks a wake."""
    miss = {"engine": "e", "passed": False, "ms": 1.0, "score": 0.0, "threshold": wakecheck.THRESHOLD}
    v = wakecheck.settle(miss, 416)
    assert v == {**miss, "passed": None, "reason": "short_preroll", "pre_ms": 416}
    assert wakecheck.settle(miss, wakecheck.MIN_PRE_MS) == miss            # long enough: a reject stays a reject
    assert wakecheck.settle(miss, 1500) == miss
    assert wakecheck.settle(miss, None) == miss
    hit = {**miss, "passed": True, "score": 0.3}
    assert wakecheck.settle(hit, 400) == hit                               # found anyway: a pass
    late = {"passed": None, "reason": "late"}
    assert wakecheck.settle(late, 400) == late


@pytest.mark.parametrize("best, verdict, score", [
    (0.45, True, 0.4), (0.95, True, 0.9), (0.05, True, 0.05), (0.03, False, 0.02), (0.001, False, 0.0),
    (0.002, False, 0.002), (0.0, False, 0.0)])
def test_score_is_the_highest_step_the_word_is_found_at(monkeypatch, best, verdict, score):
    """The spotter gives no score: the check searches SCORE_STEPS for the highest threshold that still finds the
    word. `best` stands for the keyword's real score (found at any threshold up to it)."""
    c = wakecheck.WakeCheck()
    passes = []

    def finds(x, word, threshold):
        passes.append(threshold)
        return threshold <= best
    monkeypatch.setattr(c, "_finds", finds)
    v = c.check(b"\0" * 640, "hey_jarvis")
    assert (v["passed"], v["score"], v["threshold"]) == (verdict, score, wakecheck.THRESHOLD)
    assert passes[0] == wakecheck.THRESHOLD                                 # the verdict's own pass comes first
    assert len(passes) <= 5                                                 # a binary search, not every step


def test_score_steps_hold_the_threshold_in_order():
    assert wakecheck.THRESHOLD in wakecheck.SCORE_STEPS
    assert list(wakecheck.SCORE_STEPS) == sorted(set(wakecheck.SCORE_STEPS))


@pytest.mark.skipif(not wakecheck.WakeCheck.available()[0], reason="the wake check model or sherpa-onnx isn't installed")
def test_real_model_scores_a_clip_and_loses_a_cut_start():
    """The Piper "hey jarvis" (tests/data/hey_jarvis.wav, synthetic) is found with a score above the threshold;
    with its first 0.3 s gone, as on a short pre-roll, it isn't (why a short pre-roll is no verdict, D152)."""
    import wave
    from pathlib import Path
    with wave.open(str(Path(__file__).parent / "data" / "hey_jarvis.wav")) as w:
        pcm = w.readframes(w.getnframes())
    lead = b"\0" * 16000                                                    # 0.5 s before the word
    c = wakecheck.WakeCheck()
    v = c.check(lead + pcm, "hey_jarvis")
    assert v["passed"] is True and v["score"] >= wakecheck.THRESHOLD and v["threshold"] == wakecheck.THRESHOLD
    cut = c.check(pcm[int(0.3 * 16000) * 2:], "hey_jarvis")
    assert cut["passed"] is False and cut["score"] < wakecheck.THRESHOLD
    assert wakecheck.settle(cut, 700)["passed"] is None
