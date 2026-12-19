# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""The speaker-recognition eval: the real model on synthetic voices (evals/speakers, made by
tools/make_speaker_fixtures.py; never a real person's voice).

Each enrolled voice enrolls from its three phrases; then every test phrase of every voice, and of a stranger who
never enrolled, is identified with the default settings. What must hold: nobody is ever taken for someone else (a
wrong name, or the stranger named), and most phrases of enrolled voices are named. A near-twin of an enrolled
voice is reported but not judged: no voice model tells such voices apart reliably (one reason this is never for
security). Unsure is allowed: the tools then
ask, as they did before. Also checked: the stranger can't take over an enrolled voice by voice ("learn my voice" as
them), and can't enroll under a second name when their voice is already enrolled.

    homespeak speakers eval [--dir evals/speakers]      (needs the model and soundfile)
"""
from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np

from .recognizer import Settings, Speakers
from .store import SpeakerStore

MIN_NAMED = 0.75             # of enrolled voices' test phrases


def _pcm(path: Path) -> bytes:
    import soundfile as sf
    x, rate = sf.read(path, dtype="int16")
    if rate != 16000:
        raise ValueError(f"{path}: {rate} Hz, not 16000")
    return np.asarray(x, dtype="<i2").tobytes()


def run(directory: str | Path, embedder=None, settings: Settings | None = None) -> dict[str, Any]:
    from .model import load_embedder
    d = Path(directory)
    man = json.loads((d / "manifest.json").read_text())
    voices = man["voices"]
    st = settings or Settings()
    with tempfile.TemporaryDirectory() as tmp:
        emb = embedder or load_embedder()
        if emb is None:
            raise SystemExit("the speaker model isn't available (homespeak speakers fetch-model)")
        sp = Speakers(SpeakerStore(Path(tmp) / "speakers.json"), lambda: st, lambda: emb)
        enrolled = {}
        for name, v in voices.items():
            if v["enrolled"]:
                r = sp.enroll_sync(name, [_pcm(d / f) for f in v["enroll"]], "eval", replace=True)
                enrolled[name] = r.reason
        rows, audio_s, ms = [], 0.0, 0.0
        for name, v in voices.items():
            for f in v["test"]:
                pcm = _pcm(d / f)
                t0 = time.perf_counter()
                m = sp.identify_sync(pcm)
                ms += (time.perf_counter() - t0) * 1000
                audio_s += len(pcm) / 32000
                said = m.person if m else None
                if said is None:
                    outcome = "unsure"
                elif said == name and v["enrolled"]:
                    outcome = "named"
                elif v.get("twin_of"):
                    outcome = "twin"          # a near-twin taken for the other: reported, not judged
                else:
                    outcome = "WRONG"
                rows.append({"voice": name, "file": f, "outcome": outcome, "said": said,
                             "best": m.best if m else None, "score": round(m.score, 3) if m else 0.0,
                             "second": round(m.second, 3) if m else 0.0, "reason": m.reason if m else "none"})
        # the stranger can't take over an enrolled voice from a nightstand, nor enroll a second name for a voice
        stranger = next((n for n, v in voices.items() if not v["enrolled"] and not v.get("twin_of")), None)
        takeover = second_name = None
        if stranger and enrolled:
            first = next(iter(enrolled))
            clips = [_pcm(d / f) for f in voices[stranger]["enroll"]]
            takeover = sp.enroll_sync(first, clips, "voice:eval", replace=False).reason
            again = [_pcm(d / f) for f in voices[first]["enroll"]]
            second_name = sp.enroll_sync("someone-else", again, "voice:eval", replace=False).reason
    own = [r for r in rows if voices[r["voice"]]["enrolled"]]
    named = sum(r["outcome"] == "named" for r in own)
    wrong = [r for r in rows if r["outcome"] == "WRONG"]
    report = {"enrolled": enrolled, "phrases": len(rows), "named": named, "of_enrolled": len(own),
              "named_rate": round(named / len(own), 3) if own else 0.0, "wrong": len(wrong),
              "unsure": sum(r["outcome"] == "unsure" for r in rows),
              "stranger_named": sum(r["outcome"] == "WRONG" for r in rows if r["voice"] == stranger),
              "twin_named": sum(r["outcome"] == "twin" for r in rows),
              "takeover_by_voice": takeover, "second_name": second_name,
              "ms_per_audio_second": round(ms / audio_s, 1) if audio_s else 0.0,
              "settings": {"threshold": st.threshold, "margin": st.margin, "min_seconds": st.min_seconds},
              "rows": rows}
    report["passed"] = (not wrong and report["named_rate"] >= MIN_NAMED
                        and all(r == "ok" for r in enrolled.values())
                        and takeover in (None, "not_the_same", "sounds_like") and second_name in (None, "sounds_like"))
    return report


def format_report(r: dict[str, Any]) -> str:
    lines = [f"speaker eval: {'PASS' if r['passed'] else 'FAIL'}: named {r['named']}/{r['of_enrolled']} "
             f"({r['named_rate']:.0%}), wrong {r['wrong']}, unsure {r['unsure']}, stranger named "
             f"{r['stranger_named']}, near-twin taken for her twin {r['twin_named']} (not judged); takeover by voice: {r['takeover_by_voice']}; second name: {r['second_name']}; "
             f"{r['ms_per_audio_second']} ms per second of audio",
             f"enrolled: {r['enrolled']}; settings {r['settings']}"]
    for x in r["rows"]:
        lines.append(f"  {x['outcome']:7s} {x['file']:22s} said={x['said']} best={x['best']} "
                     f"score={x['score']} second={x['second']} ({x['reason']})")
    return "\n".join(lines)
