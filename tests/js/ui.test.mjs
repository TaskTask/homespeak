// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Small checks on the web page's stylesheet (src/homespeak/core/ui/style.css). Run: node --test tests/js/
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const css = readFileSync(new URL("../../src/homespeak/core/ui/style.css", import.meta.url), "utf8");

// A class that sets display (.pill is inline-flex) beats the browser's own [hidden] rule, so a hidden element
// still showed: the device editor's "Unsaved changes" pill was on screen from the first load.
test("the hidden attribute always hides", () => {
  assert.match(css, /\[hidden\]\s*\{\s*display:\s*none\s*!important;?\s*\}/);
});
