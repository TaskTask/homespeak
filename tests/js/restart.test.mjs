// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Restart the voice engine (src/homespeak/core/ui/restart.js): what the page says it waits for.
import assert from "node:assert/strict";
import { test } from "node:test";
import { restartText } from "../../src/homespeak/core/ui/restart.js";

test("Restart says what it waits for", () => {
  assert.match(restartText({ busy: [] }), /^Restarting the voice engine/);
  assert.match(restartText({}), /^Restarting the voice engine/);
  assert.match(restartText({ busy: ["voice-jordan"] }), /once voice-jordan is done \(a conversation or a ringing timer or alarm\)/);
  assert.match(restartText({ busy: ["a", "b"] }), /once a, b are done/);
});
