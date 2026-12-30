// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Run evals on the agent page (src/homespeak/core/ui/agentevals.js, #2): how a run reads, and which save it is.
import assert from "node:assert/strict";
import { test } from "node:test";
import { runText, runsBySave } from "../../src/homespeak/core/ui/agentevals.js";

test("a run in a line: passed, must-pass failures, skipped, cost", () => {
  assert.equal(runText({ passed: 360, ran: 366, must_pass_failed: [], skipped: 0, cost_usd: 0.1314 }), "360/366 passed, $0.13");
  assert.equal(runText({ passed: 3, ran: 5, must_pass_failed: ["a", "b"], skipped: 1, cost_usd: 0 }),
    "3/5 passed, 2 must-pass failed, 1 skipped, $0.00");
  assert.equal(runText({}), "0/0 passed");
});

test("runs by the save they ran against, newest first as given; runs with no save are left out", () => {
  const m = runsBySave([{ run: "b", history: "h2" }, { run: "a", history: "h1" }, { run: "c", history: "h2" }, { run: "d" }]);
  assert.deepEqual([...m.keys()], ["h2", "h1"]);
  assert.deepEqual(m.get("h2").map((r) => r.run), ["b", "c"]);
});
