// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Settings > Photos (src/homespeak/core/ui/photos.js): what Save sends.
import assert from "node:assert/strict";
import { test } from "node:test";
import { photosBody } from "../../src/homespeak/core/ui/photos.js";

test("the key goes only when typed, and only albums still on the server", () => {
  assert.deepEqual(photosBody(" https://photos.example.lan ", "  ", new Set(["a1"])),
    { url: "https://photos.example.lan", albums: ["a1"] });
  assert.deepEqual(photosBody("https://p.lan", " k ", new Set(["a1", "gone"]), [{ id: "a1", name: "x", count: 1 }]),
    { url: "https://p.lan", albums: ["a1"], key: "k" });
});

test("the same-time-of-year window goes as a number, and only when set", () => {
  assert.deepEqual(photosBody("https://p.lan", "", new Set(), null, "42"), { url: "https://p.lan", albums: [], season_days: 42 });
  assert.deepEqual(photosBody("https://p.lan", "", new Set(), null, "0").season_days, 0);
  assert.equal("season_days" in photosBody("https://p.lan", "", new Set()), false);
});
