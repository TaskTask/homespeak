# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The real speaker model (CAM++ through sherpa-onnx) on the synthetic voices in evals/speakers: nobody is taken for
someone else, a stranger is never named, most phrases are named, and a voice can't take over another's voiceprint.

Skipped when the model or sherpa-onnx isn't installed here; CI fetches the model and sets
HOMESPEAK_REQUIRE_SPEAKER_MODEL=1, so there it must run."""
import os
from pathlib import Path

import pytest

from homespeak.voice.speakers.model import available

EVALS = Path(__file__).parents[1] / "evals" / "speakers"
ok, why = available()
if not ok and os.environ.get("HOMESPEAK_REQUIRE_SPEAKER_MODEL") == "1":
    raise RuntimeError(f"HOMESPEAK_REQUIRE_SPEAKER_MODEL=1 but {why}")
pytestmark = pytest.mark.skipif(not ok, reason=why)


def test_the_speaker_eval_passes():
    pytest.importorskip("soundfile")
    from homespeak.voice.speakers.evaluate import format_report, run
    r = run(EVALS)
    print(format_report(r))
    assert r["passed"], format_report(r)
    assert r["wrong"] == 0 and r["stranger_named"] == 0
    assert r["takeover_by_voice"] == "not_the_same" and r["second_name"] == "sounds_like"
    assert r["ms_per_audio_second"] < 100           # a CPU core embeds far faster than real time
