// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// The Screen Designer's live preview (src/homespeak/core/ui/preview/): the firmware's own UI built for the browser
// (homespeak-hardware tools/web). It must be a build with the firmware's Homespeak theme (homespeak-hardware b6f7bce,
// src/ui/theme.cpp): surfaces tinted teal from the add-on's background, off-white text, and the wordmark font.
// An older build draws neutral grey tiles and pure white text. Run: node --test tests/js/
import assert from "node:assert/strict";
import { readFileSync, existsSync } from "node:fs";
import { test } from "node:test";
import { createScreen } from "../../src/homespeak/core/ui/preview/nightstand-ui.js";

const PREVIEW = new URL("../../src/homespeak/core/ui/preview/", import.meta.url);

// A grid page as the server's preview sends it (POST api/screens/<name>/preview, background ha-dark).
const GRID = [
  "dimmode~10~100~6371",
  "pageType~cardGrid",
  "entityUpd~Home~button~navigate.climate~~65535~~~button~navigate.climate~~65535~~~"
    + "light~light.left_lamp~~33840~Left Lamp~—~light~light.right_lamp~~33840~Right Lamp~—~"
    + "light~light.room~~33840~Room Light~—~switch~switch.tree~~33840~Tree~—",
];

function rgb(screen, x, y) {
  const px = screen.pixels();
  const i = (y * screen.width + x) * 4;
  return [px[i], px[i + 1], px[i + 2]];
}

test("the preview draws the firmware's Homespeak theme", async () => {
  const screen = await createScreen("sunton-4.3");
  screen.reset().feed(GRID).advance(50);
  // the title bar's back button: a surface, the background mixed with the theme's teal tint (#A8D0DA)
  const [r, g, b] = rgb(screen, 90, 47);
  assert.ok(g - r >= 8 && b - r >= 5, `surface ${[r, g, b]} is not teal-tinted (an older, unthemed build?)`);
  // the page title: the theme's text colour #EEF3F4, not the old pure white
  assert.notDeepEqual(rgb(screen, 400, 47), [255, 255, 255]);
});

test("the preview ships the wordmark font and records its build", () => {
  assert.ok(existsSync(new URL("fonts/brand_wordmark.ttf", PREVIEW)));
  assert.ok(existsSync(new URL("fonts/LICENSE-nunito.txt", PREVIEW)));
  const info = JSON.parse(readFileSync(new URL("build-info.json", PREVIEW), "utf8"));
  // TaskTask/homespeak-hardware was rgregg/nightstand-screen until 2026-12-20; a build from before says that name
  assert.ok(["TaskTask/homespeak-hardware", "rgregg/nightstand-screen"].includes(info.repository), info.repository);
  assert.equal(info.dirty, false);
});
