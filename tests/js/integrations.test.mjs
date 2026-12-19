// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Settings > Integrations (src/homespeak/core/ui/integrations.js): what the calendar table saves, and what a save says.
import assert from "node:assert/strict";
import { test } from "node:test";
import { calendarRows, calendarsBody, restartNote } from "../../src/homespeak/core/ui/integrations.js";

test("a calendar table lists what the account offers, then saved ones it no longer has", () => {
  const rows = calendarRows([{ name: "Home" }, { name: "calendar.family", label: "Family" }],
    [{ name: "Home", say: "home", owner: "", access: "anyone" }, { name: "Old", say: "Old", owner: "alex", access: "owner" }]);
  assert.deepEqual(rows.map((r) => [r.name, r.label, r.read, r.say, r.gone]),
    [["Home", "Home", true, "home", false], ["calendar.family", "Family", false, "", false], ["Old", "Old", true, "", true]]);
});

test("only the calendars turned on are saved, with only what differs from the defaults", () => {
  assert.deepEqual(calendarsBody([
    { name: "Home", read: true, say: " home ", owner: "", access: "anyone" },
    { name: "Work", read: true, say: "Work", owner: "alex", access: "owner" },
    { name: "School", read: true, say: "", owner: "", access: "known" },
    { name: "Birthdays", read: false, say: "", owner: "", access: "anyone" },
  ]), [{ name: "Home", say: "home" }, { name: "Work", owner: "alex" }, { name: "School", access: "known" }]);
});

test("a save says which engines restart to use the new key", () => {
  assert.equal(restartNote({}), "Saved.");
  assert.match(restartNote({ restarted: ["voice"] }), /voice engine restarts/);
  assert.match(restartNote({ restarted: ["voice", "screens"] }), /voice and screen engines restart/);
  assert.match(restartNote({ restarted: ["screens"] }), /screen engine restarts/);
});
