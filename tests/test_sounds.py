# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
from pathlib import Path

import numpy as np
import pytest

from homespeak.voice.sounds import adpcm, nsnd
from homespeak.voice.sounds.build import compress, finish, loudness, make_loop, pick_start, speaker_filter
from homespeak.voice.sounds.catalog import Catalog, CatalogError
from homespeak.voice.sounds.generate import recipe

ROOT = Path(__file__).parent.parent


def test_adpcm_roundtrip_quality():
    rng = np.random.default_rng(0)
    t = np.arange(24000) / 24000
    x = (np.sin(2 * np.pi * 300 * t) * 10000 + rng.standard_normal(24000) * 1500).astype(np.int16)
    enc = adpcm.encode(x)
    assert len(enc) == adpcm.BLOCK_BYTES * int(np.ceil(len(x) / adpcm.BLOCK_SAMPLES))
    y = adpcm.decode(enc, len(x))
    snr = 10 * np.log10(np.mean(x.astype(float) ** 2) / np.mean((y.astype(float) - x) ** 2))
    assert snr > 20
    assert y[0] == x[0] and y[adpcm.BLOCK_SAMPLES] == x[adpcm.BLOCK_SAMPLES]   # each block restarts exactly


def test_adpcm_golden_vector():
    """Fixed vector shared with the firmware's decoder test (keep in sync with homespeak-hardware)."""
    x = np.array([0, 100, 300, 700, 1500, 1000, -200, -3000, -32768, 32767, 5, 5], dtype=np.int16)
    enc = adpcm.encode(x)
    assert enc[:12].hex() == "000000007777f7ff97800008"
    assert adpcm.decode(enc, len(x)).tolist() == [0, 11, 41, 104, 240, 533, -98, -1455, -4365, 1871, -803, 7]


def test_nsnd_roundtrip_and_crc(tmp_path):
    x = (np.random.default_rng(1).standard_normal(5000) * 3000).astype(np.int16)
    p = tmp_path / "a.nsnd"
    blob = nsnd.write(p, "rain", x, 24000)
    h, y = nsnd.read(p)
    assert (h.id, h.rate, h.samples, h.flags) == ("rain", 24000, 5000, 1)
    assert len(y) == 5000 and blob[:4] == b"NSND"
    bad = bytearray(blob)
    bad[100] ^= 0xFF
    p.write_bytes(bytes(bad))
    with pytest.raises(nsnd.NsndError):
        nsnd.read(p)
    with pytest.raises(nsnd.NsndError):
        nsnd.read_header(b"XXXX" + bytes(60))


def test_loop_is_seamless():
    rate = 8000
    x = recipe({"noise": "pink"}, 20, rate, seed=3)
    loop = make_loop(x, rate, 10, start=1.0)
    assert len(loop) == 10 * rate
    seam = abs(loop[-1] - loop[0])
    assert seam < 4 * np.percentile(np.abs(np.diff(loop)), 99)
    with pytest.raises(ValueError):
        make_loop(x, rate, 30)


def test_pick_start_avoids_a_click():
    rate = 8000
    x = recipe({"noise": "pink"}, 30, rate, seed=4) * 0.1
    x[int(5 * rate):int(5 * rate) + 40] = 0.9          # a click at 5 s
    s = pick_start(x, rate, 10)
    assert not (s <= 5 <= s + 10)


def test_filter_loudness_and_compress():
    rate = 24000
    x = recipe({"noise": "white"}, 10, rate)
    y = speaker_filter(x, rate)
    spec = np.abs(np.fft.rfft(y))
    f = np.fft.rfftfreq(len(y), 1 / rate)
    assert spec[(f > 20) & (f < 60)].mean() < 0.2 * spec[(f > 1000) & (f < 2000)].mean()
    z = finish(y, rate)
    assert abs(loudness(z, rate) - (-18)) < 0.3 and np.max(np.abs(z)) <= 0.98
    burst = x.copy()
    burst[rate:rate * 2] *= 8
    c = compress(burst, rate)
    assert np.max(np.abs(c[rate:2 * rate])) < np.max(np.abs(burst[rate:2 * rate])) * 0.6


def test_generated_recipes():
    for r in ({"noise": "white"}, {"noise": "pink"}, {"noise": "brown", "lowpass_hz": 1800}, {"noise": "surf"}):
        x = recipe(r, 2, 8000)
        assert len(x) == 16000 and 0.4 < np.max(np.abs(x)) <= 0.5 + 1e-9


def test_repo_catalog_and_built_ocean_fits():
    cat = Catalog.load(ROOT / "sounds.yaml")
    assert cat.default == "ocean" and cat.sounds["ocean"].pinned and cat.sounds["ocean"].fallback == "surf"
    assert cat.match("white noise") == "ocean"
    p = cat.nsnd_path("ocean")
    if p.exists():
        assert p.stat().st_size <= 1_450_000


def test_catalog_errors(tmp_path):
    for text in ("default: x\nsounds: {a: {kind: loop, source: a.flac}}",
                 "default: a\nsounds: {a: {kind: generated, recipe: {noise: purple}}}",
                 "default: a\nsounds: {a: {kind: loop}}",
                 "default: a\nsounds: {a: {kind: loop, source: x, names: [n]}, b: {kind: loop, source: y, names: [n]}}"):
        with pytest.raises(CatalogError):
            Catalog.parse(text, tmp_path)


def test_local_override_and_seamless_build(tmp_path):
    import soundfile as sf

    from homespeak.voice.sounds.build import build_sound
    rate = 24000
    t = np.arange(rate * 6) / rate
    rng = np.random.default_rng(3)
    x = (rng.normal(size=len(t)) * (0.6 + 0.4 * np.sin(2 * np.pi * t / 3)) * 0.2).astype(np.float32)
    # make it a perfect loop: periodic envelope and a crossfaded seam
    n = rate // 2
    x[:n] = x[:n] * np.linspace(0, 1, n) + x[-n:] * np.linspace(1, 0, n)
    x = x[:-n]
    src = tmp_path / "loop.wav"
    sf.write(src, x, rate)
    (tmp_path / "sounds.yaml").write_text(
        "default: ocean\nsounds:\n  ocean:\n    kind: loop\n    source: missing.flac\n    loop_seconds: 100\n")
    (tmp_path / "sounds.local.yaml").write_text(
        f"sounds:\n  ocean:\n    source: {src}\n    seamless: true\n    loop_seconds: null\n")
    cat = Catalog.load(tmp_path / "sounds.yaml")
    s = cat.sounds["ocean"]
    assert s.local and s.seamless and s.source == str(src)
    r = build_sound(cat, s)
    assert abs(r.seconds - len(x) / rate) < 0.05
    assert r.path.parent.name == "sounds-local"          # never overwrites the committed build
    h, y = nsnd.read(r.path)
    y = y.astype(np.float32) / 32768
    jumps = np.abs(np.diff(np.concatenate([y, y[:10]])))
    assert jumps[len(y) - 1] < np.percentile(jumps, 99.9)      # the seam is no worse than the loop itself
    # without the override file the committed definition is used
    (tmp_path / "sounds.local.yaml").unlink()
    assert not Catalog.load(tmp_path / "sounds.yaml").sounds["ocean"].local


def test_local_override_unknown_sound(tmp_path):
    (tmp_path / "sounds.yaml").write_text("default: a\nsounds:\n  a: {kind: generated, recipe: {noise: pink}}\n")
    (tmp_path / "o.yaml").write_text("sounds:\n  b: {source: x}\n")
    with pytest.raises(CatalogError):
        Catalog.load(tmp_path / "sounds.yaml", local=tmp_path / "o.yaml")
    (tmp_path / "o.yaml").write_text("sounds:\n  b: {kind: loop, source: x.wav, seamless: true, names: [bee]}\n")
    cat = Catalog.load(tmp_path / "sounds.yaml", local=tmp_path / "o.yaml")
    assert cat.sounds["b"].local and cat.match("bee") == "b" and not cat.sounds["a"].local
